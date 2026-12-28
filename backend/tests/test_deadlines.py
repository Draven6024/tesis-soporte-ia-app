"""El programa de plazos y las operaciones simultáneas al resolver y cerrar."""

from datetime import timedelta
from time import monotonic
from uuid import uuid4

import pytest
from api_tools import MOVIL, acting_as, everything, in_progress, update
from incident_tools import add_person, give, reported, row, rows
from integrity_tools import at_the_same_time, email
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from test_resolution_api import HOURS, let_pass

from app.api import security
from app.models import Incidencia, Rol
from app.services import attention, cases, changes, resolution, users
from app.services.cases import ClosedIncident
from app.services.deadlines import process_deadlines
from app.services.permissions import AccessDenied
from app.services.reservations import AccountBusy
from scripts import procesar_plazos

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol

REFUSALS = (
    AccessDenied,
    ClosedIncident,
    attention.NoLongerPending,
    attention.NotAvailable,
    resolution.CannotReopen,
    resolution.NotResolved,
)


def refused(action):
    """Devuelve el tipo del rechazo, en vez de lanzarlo."""

    def run(session):
        try:
            return action(session)
        except REFUSALS as error:
            return type(error)

    return run


def answering(function, actor, incident_id, *args):
    """Responde a la solución que hay en ese momento, como la aplicación."""

    def run(session):
        query = text("SELECT fecha_resolucion FROM incidencia WHERE id = :id")
        seen = session.scalar(query, {"id": incident_id})
        session.rollback()
        return function(session, actor, incident_id, *args, fecha_resolucion=seen)

    return run


def reopening(actor, incident_id):
    """Reabre el cierre que hay en ese momento, como la aplicación."""

    def run(session):
        process_deadlines(session)
        query = text("SELECT fecha_cierre FROM incidencia WHERE id = :id")
        seen = session.scalar(query, {"id": incident_id})
        session.rollback()
        return resolution.reopen_incident(session, actor, incident_id, fecha_cierre=seen)

    return run


@pytest.fixture
def actors(migrated_engine, org, patient):
    return {rol: acting_as(migrated_engine, org[rol]) for rol in Rol}


@pytest.fixture
def do(migrated_engine, actors):
    """Hace una operación y la confirma."""

    def _do(function, rol, *args):
        with Session(migrated_engine) as session:
            return function(session, actors[rol], *args)

    return _do


@pytest.fixture
def resolved(db, do, org, connect):
    id = reported(connect(MOVIL, email(TRABAJADOR)), org["ruc"])
    give(db, id, org[TECNICO])
    do(resolution.resolve_incident, TECNICO, id, uuid4())
    return id


@pytest.fixture
def reopened(db, actors, migrated_engine, resolved):
    let_pass(db, 48 * HOURS)
    with Session(migrated_engine) as session:
        reopening(actors[TRABAJADOR], resolved)(session)
    return resolved


def process(engine):
    with Session(engine) as session:
        return process_deadlines(session)


# --- El programa ---


def test_the_program_can_be_repeated(migrated_engine, db, resolved, capsys):
    assert procesar_plazos.process(migrated_engine) == 0
    assert "Plazos aplicados: 0." in capsys.readouterr().out
    assert row(db, "incidencia", resolved).estado == "RESUELTA"
    let_pass(db, 48 * HOURS)
    assert procesar_plazos.process(migrated_engine) == 0
    assert "Plazos aplicados: 1." in capsys.readouterr().out
    assert row(db, "incidencia", resolved).estado == "CERRADA"
    before = everything(db)
    for _ in range(2):
        assert procesar_plazos.process(migrated_engine) == 0
    assert everything(db) == before
    assert "Plazos aplicados: 1." not in capsys.readouterr().out


def test_the_program_returns_what_was_not_answered(migrated_engine, db, reopened):
    let_pass(db, 2 * HOURS)
    assert process(migrated_engine) == (1, 0)
    before = everything(db)
    assert row(db, "incidencia", reopened).estado == "ABIERTA"
    assert process(migrated_engine) == (0, 0)
    assert everything(db) == before


def test_one_busy_incident_does_not_stop_the_others(
    migrated_engine, db, do, org, resolved, connect, monkeypatch, capsys
):
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.5)
    other = reported(connect(MOVIL, email(TRABAJADOR)), org["ruc"])
    give(db, other, org[TECNICO])
    do(resolution.resolve_incident, TECNICO, other, uuid4())
    let_pass(db, 48 * HOURS)
    with Session(migrated_engine) as holder:
        holder.execute(
            text("SELECT 1 FROM incidencia WHERE id = :id FOR UPDATE"), {"id": resolved}
        )
        assert procesar_plazos.process(migrated_engine) == 1
    assert "En uso, para la próxima vez: 1." in capsys.readouterr().out
    assert row(db, "incidencia", resolved).estado == "RESUELTA"
    assert row(db, "incidencia", other).estado == "CERRADA"
    assert procesar_plazos.process(migrated_engine) == 0
    assert row(db, "incidencia", resolved).estado == "CERRADA"


@pytest.mark.parametrize("what", ["ruc", "cliente_empresarial", "suspendida"])
def test_nothing_expires_while_it_is_suspended(migrated_engine, db, resolved, what):
    let_pass(db, 48 * HOURS)
    if what == "suspendida":
        update(
            db,
            "UPDATE incidencia SET fecha_suspension = now(),"
            " fecha_limite_confirmacion = NULL",
        )
    else:
        update(db, f"UPDATE {what} SET estado = false")
    before = everything(db)
    assert process(migrated_engine) == (0, 0)
    assert everything(db) == before


def test_the_program_does_not_show_data_when_it_fails(monkeypatch, capsys):
    def fail(_):
        raise OperationalError("SELECT secreto", {}, Exception("secreto"))

    monkeypatch.setattr(procesar_plazos, "process_deadlines", fail)
    assert procesar_plazos.process(create_engine("postgresql+psycopg://")) == 1
    assert "secreto" not in capsys.readouterr().out


def test_the_program_does_not_accept_arguments(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["procesar_plazos", "soporte"])
    assert procesar_plazos.main() == 2
    assert "soporte" not in capsys.readouterr().out


# --- A la vez ---


def test_two_programs_at_once_close_it_only_once(migrated_engine, db, resolved, patient):
    let_pass(db, 48 * HOURS)
    (second,) = at_the_same_time(
        migrated_engine,
        lambda s: in_progress(s, process_deadlines),
        process_deadlines,
    )
    assert second == (0, 0)
    closed = [e for e in rows(db, "evento_incidencia") if e.tipo.startswith("CERRADA")]
    assert len(closed) == 1


def test_two_confirmations_at_once_leave_one_rating(
    migrated_engine, db, org, actors, resolved
):
    """El trabajador y su jefe confirman a la vez: vale la primera."""

    def confirm(rol, stars):
        return answering(resolution.confirm_incident, actors[rol], resolved, stars)

    (second,) = at_the_same_time(
        migrated_engine,
        lambda s: in_progress(s, confirm(JEFE, 2)),
        refused(confirm(TRABAJADOR, 5)),
    )
    assert second is ClosedIncident
    (rating,) = rows(db, "evaluacion_incidencia")
    assert (rating.usuario_id, rating.calificacion) == (org[JEFE], 2)


@pytest.mark.parametrize("first", ["confirmar", "continuar"])
def test_confirming_and_continuing_at_once(migrated_engine, db, actors, resolved, first):
    confirm = answering(resolution.confirm_incident, actors[JEFE], resolved, 3)
    go_on = answering(resolution.continue_incident, actors[TRABAJADOR], resolved)

    actions = (confirm, go_on) if first == "confirmar" else (go_on, confirm)
    (second,) = at_the_same_time(
        migrated_engine, lambda s: in_progress(s, actions[0]), refused(actions[1])
    )
    if first == "confirmar":
        assert second is ClosedIncident
        assert row(db, "incidencia", resolved).motivo_cierre == "CONFIRMADA"
    else:
        assert second is resolution.NotResolved
        assert row(db, "incidencia", resolved).estado == "EN_ATENCION"
        assert not rows(db, "evaluacion_incidencia")


def test_reopening_twice_at_once(migrated_engine, db, actors, resolved):
    let_pass(db, 48 * HOURS)
    process(migrated_engine)

    def reopen(rol):
        return reopening(actors[rol], resolved)

    (second,) = at_the_same_time(
        migrated_engine,
        lambda s: in_progress(s, reopen(JEFE)),
        refused(reopen(TRABAJADOR)),
    )
    assert second is resolution.CannotReopen
    assert row(db, "incidencia", resolved).estado == "EN_ATENCION"
    current = [a for a in rows(db, "asignacion_incidencia") if a.estado == "VIGENTE"]
    assert len(current) == 1


def test_accepting_at_once_what_just_returned(migrated_engine, db, org, actors, reopened):
    """El plazo vence y la aceptan a la vez dos personas: solo hay un responsable."""
    let_pass(db, 2 * HOURS)

    def accept(rol):
        return lambda s: attention.accept_incident(s, actors[rol], reopened)

    (second,) = at_the_same_time(
        migrated_engine,
        lambda s: in_progress(s, accept(ADMIN)),
        refused(accept(TECNICO)),
    )
    assert second is attention.NotAvailable
    saved = row(db, "incidencia", reopened)
    assert saved.tecnico_responsable_id == org[ADMIN]
    current = [a for a in rows(db, "asignacion_incidencia") if a.estado == "VIGENTE"]
    assert [a.tecnico_usuario_id for a in current] == [org[ADMIN]]


def test_the_deadline_wins_if_it_expires_while_waiting(
    migrated_engine, db, actors, resolved
):
    """Pidió confirmar a tiempo, pero al llegar su turno ya habían pasado las 48 horas."""
    let_pass(db, 48 * HOURS - timedelta(seconds=30))

    def hold(session):
        session.execute(
            text("SELECT 1 FROM incidencia WHERE id = :id FOR UPDATE"), {"id": resolved}
        )
        # La hora límite pasa mientras el otro espera.
        session.execute(
            text(
                "UPDATE incidencia SET fecha_creacion = fecha_creacion - :t,"
                " fecha_resolucion = fecha_resolucion - :t,"
                " fecha_limite_confirmacion = fecha_limite_confirmacion - :t"
            ),
            {"t": timedelta(minutes=1)},
        )

    (result,) = at_the_same_time(
        migrated_engine,
        hold,
        refused(answering(resolution.confirm_incident, actors[JEFE], resolved, 5)),
    )
    assert result is ClosedIncident
    assert not rows(db, "evaluacion_incidencia")
    # El cierre se guardó, aunque la confirmación se rechazó.
    assert row(db, "incidencia", resolved).motivo_cierre == "FALTA_DE_CONFIRMACION"


@pytest.mark.parametrize("step", ["continuar", "reabrir"])
def test_the_technician_is_deactivated_at_the_same_time(
    migrated_engine, db, org, actors, resolved, step
):
    """No conserva la incidencia: va a la bandeja (6.10 y 7.2)."""
    action = answering(resolution.continue_incident, actors[TRABAJADOR], resolved)
    if step == "reabrir":
        let_pass(db, 48 * HOURS)
        process(migrated_engine)
        action = reopening(actors[TRABAJADOR], resolved)

    def deactivate(session):
        users.deactivate_user(session, actors[ADMIN], org[TECNICO])

    at_the_same_time(migrated_engine, lambda s: in_progress(s, deactivate), action)
    saved = row(db, "incidencia", resolved)
    assert (saved.estado, saved.tecnico_responsable_id) == ("ABIERTA", None)
    assert rows(db, "solicitud_atencion")[-1].estado == "PENDIENTE"


@pytest.mark.parametrize("answer", ["confirmar", "aceptar la derivación"])
@pytest.mark.parametrize("on_time", [True, False])
def test_one_time_decides_if_it_is_on_time(
    migrated_engine, db, do, org, connect, actors, resolved, monkeypatch, answer, on_time
):
    """El plazo vence justo después de comprobarlo, o justo en ese instante."""
    if answer == "confirmar":
        let_pass(db, 48 * HOURS)
        column = "fecha_limite_confirmacion"
        action = answering(resolution.confirm_incident, actors[JEFE], resolved, 5)
    else:
        second = add_person(
            db, TECNICO, mail="tecnico2@a.example", empresa_proveedora_id=org["id"]
        )
        let_pass(db, 48 * HOURS)
        with Session(migrated_engine) as session:
            reopening(actors[TRABAJADOR], resolved)(session)
        options = {"tecnico_id": second, "motivo": "Red"}
        with Session(migrated_engine) as session:
            attention.request_transfer(session, actors[TECNICO], resolved, **options)
        later = reported(connect(MOVIL, email(TRABAJADOR)), org["ruc"])
        give(db, later, org[TECNICO])
        let_pass(db, 2 * HOURS)
        column = "fecha_limite_respuesta"
        offered = rows(db, "derivacion_incidencia")[0].id
        other = acting_as(migrated_engine, second)

        def action(session):
            return attention.accept_transfer(session, other, resolved, offered)

    limit = getattr(row(db, "incidencia", resolved), column)
    now = limit - timedelta(microseconds=1) if on_time else limit
    monkeypatch.setattr(cases, "current_time", lambda _: now)
    with Session(migrated_engine) as session:
        result = refused(action)(session)
    saved = row(db, "incidencia", resolved)
    if answer == "confirmar":
        expected = (now, "CONFIRMADA") if on_time else (limit, "FALTA_DE_CONFIRMACION")
        assert (saved.fecha_cierre, saved.motivo_cierre) == expected
        assert len(rows(db, "evaluacion_incidencia")) == on_time
        return
    if not on_time:
        assert result is attention.NoLongerPending
        assert saved.estado == "ABIERTA"
        return
    assert saved.tecnico_responsable_id == second
    # Un instante después vence. El programa la devuelve y sigue con las demás.
    monkeypatch.undo()
    do(resolution.resolve_incident, TECNICO, later, uuid4())
    update(
        db,
        "UPDATE incidencia SET fecha_creacion = fecha_creacion - :t,"
        " fecha_resolucion = fecha_resolucion - :t,"
        " fecha_limite_confirmacion = fecha_limite_confirmacion - :t WHERE id = :id",
        t=48 * HOURS,
        id=later,
    )
    assert process(migrated_engine) == (2, 0)
    assert row(db, "incidencia", resolved).estado == "ABIERTA"
    assert row(db, "incidencia", later).estado == "CERRADA"


def test_what_expired_is_saved_even_if_another_takes_the_turn(
    migrated_engine, db, actors, resolved, monkeypatch
):
    """Se guarda el cierre, y otra operación ocupa la incidencia antes de seguir."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 1)
    let_pass(db, 48 * HOURS)
    confirm = answering(resolution.confirm_incident, actors[JEFE], resolved, 5)
    reserve, calls = cases._reserve, []
    with Session(migrated_engine) as holder, Session(migrated_engine) as session:

        def busy_the_second_time(*args):
            calls.append(args)
            if len(calls) == 2:
                query = text("SELECT 1 FROM incidencia WHERE id = :id FOR UPDATE")
                holder.execute(query, {"id": resolved})
            return reserve(*args)

        monkeypatch.setattr(cases, "_reserve", busy_the_second_time)
        with pytest.raises(AccountBusy):
            confirm(session)
    assert len(calls) == 2
    assert row(db, "incidencia", resolved).motivo_cierre == "FALTA_DE_CONFIRMACION"
    assert rows(db, "asignacion_incidencia")[-1].motivo_fin == "CIERRE"
    kinds = [n.tipo for n in rows(db, "notificacion")]
    assert "INCIDENCIA_CERRADA_SIN_CONFIRMAR" in kinds
    assert not rows(db, "evaluacion_incidencia")


@pytest.fixture
def crowd(migrated_engine):
    """Ocupa todas las conexiones libres, salvo las que se indiquen."""
    held = []

    def _crowd(free=0):
        pool = migrated_engine.pool
        most = pool.size() + pool._max_overflow
        while pool.checkedout() < most - free:
            held.append(migrated_engine.connect())

    yield _crowd
    for connection in held:
        connection.close()


def test_a_query_does_not_wait_long_for_a_connection(
    migrated_engine, actors, resolved, crowd, monkeypatch
):
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.5)
    crowd()
    start = monotonic()
    with Session(migrated_engine) as session, pytest.raises(AccountBusy):
        security.open_on_time(session, actors[JEFE], Incidencia.id == resolved)
    assert monotonic() - start < 2


def test_reserving_again_does_not_wait_long_for_a_connection(
    migrated_engine, db, actors, resolved, crowd, monkeypatch
):
    """Al guardar el vencimiento se suelta la conexión, y otros la ocupan."""
    let_pass(db, 48 * HOURS)
    confirm = answering(resolution.confirm_incident, actors[JEFE], resolved, 5)
    db.rollback()
    monkeypatch.setattr(changes, "CHANGE_WAIT", 1)
    with Session(migrated_engine) as session:
        commit = session.commit

        def commit_and_crowd():
            commit()
            crowd()

        monkeypatch.setattr(session, "commit", commit_and_crowd)
        crowd(free=1)
        start = monotonic()
        with pytest.raises(AccountBusy):
            confirm(session)
        assert monotonic() - start < 2.5
