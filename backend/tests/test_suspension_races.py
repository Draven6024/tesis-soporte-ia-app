"""Suspender, recuperar o desactivar mientras otra persona trabaja: bloqueos reales."""

import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import uuid4

import pytest
from access_effects import check_closed, check_noted, check_switched, saved
from api_tools import (
    MOVIL,
    acting_as,
    add_link,
    code,
    everything,
    in_progress,
)
from incident_tools import add_person, check_consistent, fill, give, reported, row, rows
from integrity_tools import at_the_same_time, email, wait_until_blocked
from sqlalchemy import event, text
from sqlalchemy.orm import Session
from test_deadlines import REFUSALS, answering, reopening
from test_deadlines_load import released_after
from test_resolution_api import HOURS, let_pass

from app.models import Rol
from app.services import attention, changes, organizations, resolution, users
from app.services.cases import SuspendedIncident, TechnicianNotAvailable
from app.services.deadlines import process_deadlines
from app.services.reservations import AccountBusy

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol

both_orders = pytest.mark.parametrize("first", [True, False], ids=["antes", "después"])


@pytest.fixture(autouse=True)
def consistent(db, org):
    """Sea cual sea el orden, nada queda a medias."""
    yield
    check_consistent(db)


@pytest.fixture
def actors(migrated_engine, org, patient):
    return {rol: acting_as(migrated_engine, org[rol]) for rol in Rol}


@pytest.fixture
def do(migrated_engine):
    """Hace una operación y la confirma."""

    def _do(action):
        with Session(migrated_engine) as session:
            return action(session)

    return _do


@pytest.fixture
def waiting(org, connect):
    return reported(connect(MOVIL, email(TRABAJADOR)), org["ruc"])


@pytest.fixture
def attended(db, org, waiting):
    give(db, waiting, org[TECNICO])
    return waiting


@pytest.fixture
def resolved(do, actors, attended):
    do(lambda s: resolution.resolve_incident(s, actors[TECNICO], attended, uuid4()))
    return attended


@pytest.fixture
def second(db, org):
    return add_person(
        db, TECNICO, mail="tecnico2@a.example", empresa_proveedora_id=org["id"]
    )


@pytest.fixture
def leave(actors, org):
    """Se desactiva la cuenta del técnico."""
    return lambda s: users.deactivate_user(s, actors[ADMIN], org[TECNICO])


@pytest.fixture
def switch(actors, org):
    """Desactiva o reactiva el RUC o la empresa entera."""

    def _switch(what, on):
        if what == "ruc":
            return lambda s: organizations.change_ruc_state(
                s, actors[ADMIN], org["ruc"], activo=on, confirma_ultimo_ruc=True
            )
        return lambda s: organizations.change_client_state(
            s, actors[ADMIN], org["client"], activo=on
        )

    return _switch


def refused(action):
    """Devuelve el tipo del rechazo, en vez de lanzarlo."""
    known = (
        *REFUSALS,
        AccountBusy,
        SuspendedIncident,
        TechnicianNotAvailable,
        changes.InactiveRecord,
    )

    def run(session):
        try:
            return action(session)
        except known as error:
            return type(error)

    return run


@pytest.fixture
def together(migrated_engine):
    """Las dos a la vez: change empieza primero, o espera a other. Devuelve la segunda."""

    def _together(change, other, first):
        actions = (change, other) if first else (other, change)
        (result,) = at_the_same_time(
            migrated_engine, lambda s: in_progress(s, actions[0]), refused(actions[1])
        )
        return result

    return _together


# --- Desactivar a un técnico ---


@both_orders
@pytest.mark.parametrize("step", ["continue", "reopen"])
def test_the_technician_leaves_while_the_client_answers(
    db, do, actors, resolved, leave, together, step, first
):
    """Nunca se devuelve a quien ya no está."""
    if step == "reopen":
        let_pass(db, 48 * HOURS)
        do(process_deadlines)
        action = reopening(actors[TRABAJADOR], resolved)
    else:
        action = answering(resolution.continue_incident, actors[TRABAJADOR], resolved)
    together(leave, action, first)
    assert row(db, "incidencia", resolved).estado == "ABIERTA"


@both_orders
def test_the_technician_leaves_while_accepting(
    db, actors, waiting, leave, together, first
):
    def accept(session):
        return attention.accept_incident(session, actors[TECNICO], waiting)

    together(leave, accept, first)
    assert row(db, "incidencia", waiting).estado == "ABIERTA"


@both_orders
@pytest.mark.parametrize("step", ["asignar", "derivar"])
def test_the_technician_leaves_while_something_is_offered_to_them(
    db, do, org, actors, waiting, second, leave, together, step, first
):
    """O no se le puede ofrecer, o se cancela al desactivar su cuenta."""
    admin, table = actors[ADMIN], "asignacion_incidencia"

    def offer_it(session):
        if step == "asignar":
            return attention.reserve_for(session, admin, waiting, org[TECNICO])
        return attention.request_transfer(
            session, admin, waiting, tecnico_id=org[TECNICO], motivo="Red"
        )

    if step == "derivar":
        give(db, waiting, second)
        table = "derivacion_incidencia"
    result = together(leave, offer_it, first)
    if first:
        assert result is TechnicianNotAvailable
    found = [offer.estado for offer in rows(db, table) if offer.estado != "VIGENTE"]
    assert found == ([] if first else ["CANCELADA"])
    expected = second if step == "derivar" else None
    assert row(db, "incidencia", waiting).tecnico_responsable_id == expected


@both_orders
def test_the_technician_leaves_while_the_other_accepts_the_transfer(
    migrated_engine, db, do, org, actors, attended, second, leave, together, first
):
    other = acting_as(migrated_engine, second)
    do(
        lambda s: attention.request_transfer(
            s, actors[TECNICO], attended, tecnico_id=second, motivo="Red"
        )
    )
    (offered,) = rows(db, "derivacion_incidencia")
    result = together(
        leave, lambda s: attention.accept_transfer(s, other, attended, offered.id), first
    )
    saved = row(db, "incidencia", attended)
    assert saved.tecnico_responsable_id == (None if first else second)
    if first:
        assert result is attention.NoLongerPending


def test_both_technicians_leave_at_once(
    db, do, org, actors, attended, second, leave, together
):
    """El de origen y el de destino de la misma derivación: se cancela una sola vez."""
    do(
        lambda s: attention.request_transfer(
            s, actors[TECNICO], attended, tecnico_id=second, motivo="Red"
        )
    )
    together(leave, lambda s: users.deactivate_user(s, actors[ADMIN], second), True)
    assert row(db, "incidencia", attended).estado == "ABIERTA"
    kinds = [e.tipo for e in rows(db, "evento_incidencia")]
    assert kinds.count("DERIVACION_CANCELADA") == kinds.count("DEVUELTA_A_BANDEJA") == 1


# --- Suspender y recuperar ---


@both_orders
@pytest.mark.parametrize("what", ["ruc", "cliente"])
def test_it_is_suspended_while_someone_works(
    db, actors, attended, switch, together, what, first
):
    """O llega a resolverse antes, o ya no se puede."""

    def solve(session):
        return resolution.resolve_incident(session, actors[TECNICO], attended, uuid4())

    result = together(switch(what, False), solve, first)
    saved = row(db, "incidencia", attended)
    assert saved.fecha_suspension is not None
    assert saved.estado == ("EN_ATENCION" if first else "RESUELTA")
    if first:
        refusal = {"ruc": SuspendedIncident, "cliente": changes.InactiveRecord}
        assert result is refusal[what]


@both_orders
@pytest.mark.parametrize("what", ["ruc", "cliente"])
def test_the_technician_leaves_while_it_returns(
    db, do, attended, leave, switch, together, what, first
):
    do(switch(what, False))
    together(leave, switch(what, True), first)
    saved = row(db, "incidencia", attended)
    assert (saved.estado, saved.fecha_suspension) == ("ABIERTA", None)
    # Una sola vez, sea cual sea la que la devolvió.
    kinds = [e.tipo for e in rows(db, "evento_incidencia")]
    assert kinds.count("DEVUELTA_A_BANDEJA") == 1


@both_orders
@pytest.mark.parametrize(
    ("change", "kind"),
    # Desactivar a un técnico no cambia lo que ya resolvió: ahí nadie espera a nadie.
    [("suspender", "RESUELTA"), ("suspender", "REABIERTA"), ("desactivar", "REABIERTA")],
)
def test_the_deadline_expires_meanwhile(
    db, org, actors, leave, switch, together, change, kind, first
):
    """Venció antes: se aplica una sola vez y con su hora, sea quien sea el primero."""
    fill(db, org, kind, 1, "interval '-1 hour'")
    (before,) = rows(db, "incidencia")
    limit = before.fecha_limite_confirmacion or before.fecha_limite_respuesta
    action = leave if change == "desactivar" else switch("ruc", False)
    together(action, process_deadlines, first)
    (assignment,) = rows(db, "asignacion_incidencia")
    assert assignment.fecha_fin == limit
    expected = "CIERRE" if kind == "RESUELTA" else "SIN_RESPUESTA"
    assert assignment.motivo_fin == expected
    kinds = [e.tipo for e in rows(db, "evento_incidencia")]
    assert kinds.count("CERRADA_SIN_CONFIRMAR") == (kind == "RESUELTA")
    assert kinds.count("DEVUELTA_A_BANDEJA") == (kind == "REABIERTA")


def test_two_clients_with_the_same_technician_return_at_once(
    migrated_engine, monkeypatch, db, do, org, attended, switch
):
    """Comprobar que el técnico sigue activo no hace esperar al otro cliente."""
    # Otra persona: la sesión de quien actúa sí queda reservada hasta el final.
    second_admin = acting_as(migrated_engine, org["second_admin"])
    worker = add_person(
        db, TRABAJADOR, mail="otro@a.example", cliente_empresarial_id=org["other_client"]
    )
    other = org | {
        "client": org["other_client"],
        "ruc": org["other_ruc"],
        TRABAJADOR: worker,
    }
    fill(db, other, "REABIERTA", 1, assigned=True)

    def change_other(on):
        return lambda s: organizations.change_client_state(
            s, second_admin, other["client"], activo=on
        )

    do(switch("cliente", False))
    do(change_other(False))
    with Session(migrated_engine) as one, Session(migrated_engine) as two:
        in_progress(one, switch("cliente", True))
        # Si tuviera que esperar, se rechazaría.
        monkeypatch.setattr(changes, "CHANGE_WAIT", 5)
        change_other(True)(two)
        one.commit()
    assert {i.tecnico_responsable_id for i in rows(db, "incidencia")} == {org[TECNICO]}


# --- Lo que se rechaza no deja nada, y se puede repetir ---


LEAVES, ENDS = "/users/{id}/deactivate", "/rucs/{id}/deactivate"
RETURNS = "/rucs/{id}/reactivate"


@pytest.fixture
def ask(org, connect):
    """Pide por HTTP que se desactive o se reactive algo."""
    ids = {"users": org[TECNICO], "rucs": org["ruc"], "clients": org["client"]}

    def _ask(path, device=None):
        device = device or connect(MOVIL, email(ADMIN))
        body = {"confirma_ultimo_ruc": True} if path == ENDS else None
        url = path.replace("{id}", str(ids[path.split("/")[1]]))
        return device.call("POST", url, body)

    return _ask


def check_done(db, org, path, before):
    """Está todo lo de esa operación, y nada más: se comparan las filas completas."""
    after = saved(db, apart=())
    technician, ruc, cause = org[TECNICO], org["ruc"], {"causa": "RUC"}

    def of_the_ruc(each, action):
        found = [(each, "incidencia", id, cause) for id in before["incidencia"]]
        return ruc, [*found, (action, "ruc", ruc, {})]

    target, entries = {
        LEAVES: (technician, [("CUENTA_DESACTIVADA", "usuario", technician, {})]),
        ENDS: of_the_ruc("INCIDENCIA_SUSPENDIDA", "RUC_DESACTIVADO"),
        RETURNS: of_the_ruc("INCIDENCIA_RECUPERADA", "RUC_REACTIVADO"),
    }[path]
    check_switched(path, target, org[ADMIN], org["id"], before, after)
    # Solo se cierran sesiones si se desactiva una cuenta.
    check_closed(before, after, technician if path == LEAVES else None)
    check_noted(before, after, org[ADMIN], org["id"], entries)
    return after


@pytest.mark.parametrize("paths", [(LEAVES, ENDS), (ENDS, LEAVES)], ids=["1", "2"])
def test_two_changes_that_cross_do_not_get_stuck(
    migrated_engine, db, org, patient, connect, ask, paths
):
    """Si cada uno espera al otro, PostgreSQL cancela uno. El otro termina completo."""
    worker = connect(MOVIL, email(TRABAJADOR))
    ids = [reported(worker, org["ruc"]) for _ in range(3)]
    for id in ids:
        give(db, id, org[TECNICO])
    connect(MOVIL, email(TECNICO))
    # Una sesión para cada una: dos operaciones de la misma sesión se esperan.
    devices = [connect(MOVIL, email(ADMIN)) for _ in paths]
    before = saved(db, apart=())
    query = text("SELECT FROM incidencia WHERE id = :id FOR UPDATE")
    db.rollback()
    with (
        Session(migrated_engine) as holder,
        Session(migrated_engine) as other,
        ThreadPoolExecutor(2) as executor,
    ):
        holder.execute(query, {"id": ids[1]})
        other.execute(query, {"id": ids[2]})
        # Tiene la primera y espera por la segunda; después querrá la tercera.
        first = executor.submit(ask, paths[0], devices[0])
        wait_until_blocked(migrated_engine, "", first)
        other.rollback()
        # Tiene la tercera y espera por la primera.
        second = executor.submit(ask, paths[1], devices[1])
        wait_until_blocked(migrated_engine, "", second, count=2)
        holder.rollback()
        answers = [first.result(60), second.result(60)]
    loser = [answer.status_code for answer in answers].index(503)
    assert code(answers[loser]) == (503, "CUENTA_OCUPADA")
    assert answers[1 - loser].status_code == 200
    # Antes de repetirla: así no se oculta algo que hubiera dejado a medias.
    before = check_done(db, org, paths[1 - loser], before)
    assert ask(paths[loser], devices[loser]).status_code == 200
    check_done(db, org, paths[loser], before)


@contextmanager
def occupied_when_saving(engine, holder, user_id):
    """Ocupa la sesión de quien actúa, lo último que se reserva, al empezar a escribir.

    Reúne las tablas en las que se escribe.
    """
    written = []

    def occupy(_connection, _cursor, statement, *_):
        found = re.match(r"(?:INSERT INTO|UPDATE) (\w+)", statement)
        # Al recibir la petición también se anota la hora en su sesión.
        if found and found[1] != "sesion_usuario":
            if not written:
                query = "SELECT FROM sesion_usuario WHERE usuario_id = :id FOR UPDATE"
                holder.execute(text(query), {"id": user_id})
            written.append(found[1])

    event.listen(engine, "before_cursor_execute", occupy)
    try:
        yield written
    finally:
        event.remove(engine, "before_cursor_execute", occupy)


@pytest.mark.parametrize(
    ("path", "earlier"),
    [
        (ENDS, []),
        ("/clients/{id}/deactivate", []),
        (RETURNS, [ENDS]),
        (RETURNS, [ENDS, LEAVES]),
        ("/clients/{id}/reactivate", ["/clients/{id}/deactivate", LEAVES]),
        (LEAVES, []),
    ],
)
def test_a_rejection_at_the_very_end_saves_nothing(
    migrated_engine, monkeypatch, db, org, connect, ask, path, earlier
):
    """Todo estaba enviado a PostgreSQL y solo faltaba confirmarlo."""
    for kind in ("RESUELTA", "REABIERTA"):
        fill(db, org, kind, 2, assigned=True)
        fill(db, org, kind, 2, "interval '-1 hour'")
    fill(db, org, "ABIERTA", 2)
    for rol in (JEFE, TECNICO):
        connect(MOVIL, email(rol))
        add_link(db, org[rol])
    for step in earlier:
        assert ask(step).status_code == 200
    device = connect(MOVIL, email(ADMIN))
    before = everything(db)
    db.rollback()
    monkeypatch.setattr(changes, "CHANGE_WAIT", 1)
    with (
        migrated_engine.connect() as holder,
        occupied_when_saving(migrated_engine, holder, org[ADMIN]) as written,
    ):
        answer = ask(path, device)
    assert code(answer) == (503, "CUENTA_OCUPADA")
    # Lo último que se escribe es la auditoría de la propia operación.
    assert {"incidencia", "evento_incidencia"} < set(written)
    assert written[-1] == "registro_actividad"
    assert everything(db) == before
    assert ask(path, device).status_code == 200
    assert everything(db) != before


@pytest.mark.parametrize(
    ("path", "earlier", "told"),
    [
        (ENDS, [], JEFE),
        (RETURNS, [ENDS], JEFE),
        (LEAVES, [], "second_admin"),
    ],
)
def test_the_waits_while_saving_and_at_the_end_do_not_add_up(
    migrated_engine, monkeypatch, db, org, patient, connect, ask, path, earlier, told
):
    """Cada una cabe en el límite, pero juntas lo superan: se rechaza y no guarda nada."""
    worker = connect(MOVIL, email(TRABAJADOR))
    for _ in range(2):
        give(db, reported(worker, org["ruc"]), org[TECNICO])
    connect(MOVIL, email(TECNICO))
    for step in earlier:
        assert ask(step).status_code == 200
    device = connect(MOVIL, email(ADMIN))
    before = saved(db, apart=())
    db.rollback()
    monkeypatch.setattr(changes, "CHANGE_WAIT", 1)
    with migrated_engine.connect() as person, migrated_engine.connect() as holder:
        # Alguien a quien se avisa: hasta que se libere no se puede guardar su aviso.
        query = text("SELECT FROM usuario WHERE id = :id FOR UPDATE")
        person.execute(query, {"id": org[told]})
        with (
            occupied_when_saving(migrated_engine, holder, org[ADMIN]),
            released_after(0.7, person),
            released_after(1.4, holder),
        ):
            answer = ask(path, device)
    assert code(answer) == (503, "CUENTA_OCUPADA")
    assert saved(db, apart=()) == before
    # Al repetirla se guarda todo una sola vez.
    assert ask(path, device).status_code == 200
    check_done(db, org, path, before)
