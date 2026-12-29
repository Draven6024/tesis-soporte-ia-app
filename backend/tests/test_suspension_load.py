"""Suspender, recuperar y devolver muchas incidencias: a tiempo y a su hora exacta."""

from collections import Counter
from contextlib import contextmanager
from datetime import timedelta
from functools import partial
from time import monotonic, process_time
from types import SimpleNamespace

import incident_tools
import pytest
from api_tools import acting_as, add_link, everything, update
from incident_tools import add_person, check_consistent, row, rows
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session
from test_deadlines_load import released_after, takes

from app.models import Incidencia, Rol
from app.services import changes, organizations, reservations, suspension, users
from app.services.batches import these
from app.services.deadlines import apply_deadlines, process_deadlines
from app.services.notifications import Aviso
from app.services.recovery import MotivoEnlace, close_access
from app.services.sessions import MotivoRevocacion

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
EXPIRED = "interval '-1 hour'"
# PostgreSQL admite 65 535 datos por consulta: cada lista debe ser uno solo. No existen.
MISSING = range(10**9, 10**9 + 70_000)


@pytest.fixture(autouse=True)
def consistent(db, org):
    yield
    check_consistent(db)


@pytest.fixture
def admin(migrated_engine, org):
    return acting_as(migrated_engine, org[ADMIN])


@pytest.fixture
def fill(db, org):
    return partial(incident_tools.fill, db, org, assigned=True)


@pytest.fixture
def switch(migrated_engine, admin, org):
    """Desactiva o reactiva el RUC, la empresa entera o la cuenta del técnico."""

    def _switch(what, on=False):
        with Session(migrated_engine) as session:
            if what == "ruc":
                return organizations.change_ruc_state(
                    session, admin, org["ruc"], activo=on, confirma_ultimo_ruc=True
                )
            if what == "cliente":
                return organizations.change_client_state(
                    session, admin, org["client"], activo=on
                )
            return users.deactivate_user(session, admin, org[TECNICO])

    return _switch


@pytest.fixture
def quickly(switch):
    """Lo mismo, sin trabajar de más: casi todo lo que tarde debe ser de PostgreSQL.

    Mide el procesador y no el reloj, que depende de lo ocupado que esté el equipo.
    """

    def _quickly(*step):
        start = process_time()
        switch(*step)
        assert process_time() - start < 0.8

    return _quickly


def reserve(db, org, count):
    """Muchas en la bandeja, reservadas para el técnico y sin responder."""
    incident_tools.fill(db, org, "ABIERTA", count)
    update(
        db,
        "INSERT INTO asignacion_incidencia (incidencia_id, empresa_proveedora_id,"
        " tecnico_usuario_id, asignada_por_usuario_id, origen, estado)"
        " SELECT id, empresa_proveedora_id, :technician, :admin, 'ADMINISTRADOR',"
        " 'PENDIENTE' FROM incidencia i WHERE estado = 'ABIERTA' AND NOT EXISTS"
        " (SELECT FROM asignacion_incidencia WHERE incidencia_id = i.id)",
        technician=org[TECNICO],
        admin=org[ADMIN],
    )


@contextmanager
def queries(engine):
    """Cuenta las que se envían a PostgreSQL."""
    found = []

    def count(*args):
        found.append(args[2])

    event.listen(engine, "before_cursor_execute", count)
    try:
        yield found
    finally:
        event.remove(engine, "before_cursor_execute", count)


# --- Muchas a la vez ---


@pytest.mark.parametrize("what", ["ruc", "cliente"])
def test_many_are_suspended_and_recovered_together(db, fill, quickly, what):
    """También las que ya habían vencido."""
    for kind in ("RESUELTA", "REABIERTA", "CERRADA"):
        fill(kind, 200)
    fill("RESUELTA", 200, EXPIRED)
    fill("REABIERTA", 200, EXPIRED)
    quickly(what)
    found = rows(db, "incidencia")
    assert [i.estado for i in found if i.fecha_suspension] == [
        *["RESUELTA"] * 200,
        *["EN_ATENCION"] * 200,
        *["ABIERTA"] * 200,
    ]
    assert [i.estado for i in found].count("CERRADA") == 400
    # La misma hora para todas.
    assert len({i.fecha_suspension for i in found} - {None}) == 1
    quickly(what, True)
    found = rows(db, "incidencia")
    assert not any(i.fecha_suspension for i in found)
    for name in ("fecha_limite_confirmacion", "fecha_limite_respuesta"):
        limits = [getattr(i, name) for i in found if getattr(i, name)]
        assert (len(limits), len(set(limits))) == (200, 1)


def test_many_return_without_their_technician(db, org, fill, quickly):
    """Las suspendidas cuyo técnico se fue mientras tanto."""
    fill("REABIERTA", 200)
    fill("RESUELTA", 200)
    quickly("ruc")
    quickly("técnico")
    assert {i.estado for i in rows(db, "incidencia")} == {"EN_ATENCION", "RESUELTA"}
    quickly("ruc", True)
    assert {i.estado for i in rows(db, "incidencia")} == {"ABIERTA"}
    assert len(rows(db, "solicitud_atencion", estado="PENDIENTE")) == 400


@pytest.mark.parametrize("what", ["ruc", "cliente"])
def test_thousands_return_without_their_technician(db, org, fill, quickly, what):
    """Lo que más se escribe: miles, un equipo grande y su técnico ya no está."""
    for number in range(9):
        mail = f"tecnico{number}@a.example"
        add_person(db, TECNICO, mail=mail, empresa_proveedora_id=org["id"])
    for kind in ("ABIERTA", "RESUELTA", "REABIERTA"):
        fill(kind, 667)
    quickly(what)
    quickly("técnico")
    quickly(what, True)
    assert {i.estado for i in rows(db, "incidencia")} == {"ABIERTA"}
    # De las 1334 que devuelve, a los nueve técnicos y a los dos administradores.
    told = Counter(n.usuario_id for n in rows(db, "notificacion") if n.incidencia_id)
    assert [*told.values()] == [1334] * 11


@pytest.mark.parametrize("busy", [False, True], ids=["libres", "ocupadas"])
@pytest.mark.parametrize("what", ["ruc", "cliente"])
def test_whatever_was_suspended_can_return(
    migrated_engine, db, fill, switch, monkeypatch, what, busy
):
    """Aunque leerlas y guardarlas tarde más que el límite: solo cuenta esperar a otros.

    Suspendidas no se pueden cerrar ni derivar para que sean menos: si se rechazara por
    ser muchas, el RUC o la empresa seguirían inactivos por más que se repitiera.
    """
    clock = [monotonic()]
    monkeypatch.setattr(reservations, "monotonic", lambda: clock[0])
    slowed = []

    def slow_down(name):
        work = getattr(suspension, name)

        def slowly(*args, **options):
            clock[0] += 60
            slowed.append(name)
            return work(*args, **options)

        monkeypatch.setattr(suspension, name, slowly)

    slow_down("lock_all")
    slow_down("current_time")
    fill("REABIERTA", 1)
    fill("RESUELTA", 1)
    held = {"id": rows(db, "incidencia")[0].id}

    def do(*step):
        if not busy:
            return switch(*step)
        # Lo que tarde después de haber esperado a alguien tampoco cuenta.
        with migrated_engine.connect() as holder:
            query = text("SELECT FROM incidencia WHERE id = :id FOR UPDATE")
            holder.execute(query, held)
            start = monotonic()
            with released_after(0.3, holder):
                switch(*step)
            assert monotonic() - start > 0.2

    do(what)
    do("técnico")
    do(what, True)
    assert Counter(slowed) == {"lock_all": 4, "current_time": 3}
    assert {i.estado for i in rows(db, "incidencia")} == {"ABIERTA"}


def test_a_technician_with_many_leaves(db, org, fill, quickly):
    """Lo que atendía, lo que no respondió a tiempo y lo que tenía reservado."""
    fill("REABIERTA", 200)
    fill("REABIERTA", 100, EXPIRED)
    reserve(db, org, 200)
    quickly("técnico")
    assert {i.estado for i in rows(db, "incidencia")} == {"ABIERTA"}
    assert len(rows(db, "asignacion_incidencia", estado="CANCELADA")) == 200
    for motivo, count in (("TECNICO_DESACTIVADO", 200), ("SIN_RESPUESTA", 100)):
        assert len(rows(db, "asignacion_incidencia", motivo_fin=motivo)) == count


def test_the_queries_do_not_depend_on_how_many(migrated_engine, db, org, fill, switch):
    """Con cinco veces más incidencias se hacen las mismas consultas."""
    rounds = []

    def do(*step):
        db.rollback()
        with queries(migrated_engine) as found:
            switch(*step)
        rounds[-1].append((*step, len(found)))

    def prepare(number):
        # Intercaladas: SQLAlchemy ya envía juntas las seguidas que cambian lo mismo.
        for _ in range(number):
            for kind in ("RESUELTA", "REABIERTA"):
                fill(kind, 1)
                fill(kind, 1, EXPIRED)
            reserve(db, org, 1)

    # La primera vuelta deja incidencias en la bandeja, como las que tendrán las demás.
    for number in (5, 5, 25):
        rounds.append([])
        prepare(number)
        do("ruc")
        do("ruc", True)
        do("cliente")
        do("técnico")
        do("cliente", True)
        come_back(db, org)
        prepare(number)
        do("técnico")
        come_back(db, org)
    assert rounds[1] == rounds[2]


def test_a_list_of_incidents_can_be_of_any_size(db, fill):
    fill("ABIERTA", 2)
    ids = [i.id for i in rows(db, "incidencia")]
    listed = [SimpleNamespace(id=id) for id in (ids[0], *MISSING)]
    assert db.scalars(select(Incidencia.id).where(these(listed))).all() == ids[:1]


def test_the_deadlines_can_be_of_any_number_of_rucs(migrated_engine, db, fill):
    fill("RESUELTA", 1, EXPIRED)
    (saved,) = rows(db, "incidencia")
    limit = saved.fecha_limite_confirmacion
    others = [Incidencia(ruc_id=id, fecha_limite_confirmacion=limit) for id in MISSING]
    with Session(migrated_engine) as session:
        incident = session.get_one(Incidencia, saved.id)
        assert apply_deadlines(session, [incident, *others], limit)
        session.commit()
    assert row(db, "incidencia", saved.id).estado == "CERRADA"


def test_any_number_of_technicians_can_be_told(migrated_engine, db, org):
    ids = (org[TECNICO], *MISSING)
    incidents = [SimpleNamespace(tecnico_responsable_id=id) for id in ids]
    with Session(migrated_engine) as session:
        client = SimpleNamespace(id=org["client"])
        current = SimpleNamespace(session=session, client=client)
        suspension._tell_ruc(current, org["ruc"], Aviso.RUC_DESACTIVADO, incidents)
        session.commit()
    told = {notice.usuario_id for notice in rows(db, "notificacion")}
    assert told == {org[TECNICO], org[JEFE]}


def test_any_number_of_people_can_lose_their_access(migrated_engine, db, org, admin):
    acting_as(migrated_engine, org[JEFE])
    add_link(db, org[JEFE])
    with Session(migrated_engine) as session:
        current = SimpleNamespace(
            session=session, access=admin.access, limit_wait=lambda: None
        )
        close_access(
            current,
            [org[JEFE], *MISSING],
            MotivoRevocacion.ADMINISTRATIVA,
            MotivoEnlace.CLIENTE_DESACTIVADO,
        )
        session.commit()
    closed = {s.usuario_id: bool(s.fecha_revocacion) for s in rows(db, "sesion_usuario")}
    assert closed == {org[JEFE]: True, org[ADMIN]: False}
    (link,) = rows(db, "token_recuperacion")
    assert link.fecha_revocacion


def come_back(db, org):
    update(db, "UPDATE usuario SET estado = true WHERE id = :id", id=org[TECNICO])


# --- A su hora exacta ---


@pytest.mark.parametrize("kind", ["RESUELTA", "REABIERTA"])
@pytest.mark.parametrize("early", [1, 0])
def test_the_exact_time_decides(db, fill, switch, monkeypatch, kind, early):
    """Un microsegundo antes se cancela; a su hora, el plazo ya se había cumplido."""
    fill(kind, 1, EXPIRED)
    (saved,) = rows(db, "incidencia")
    limit = saved.fecha_limite_confirmacion or saved.fecha_limite_respuesta
    now = limit - timedelta(microseconds=early)
    monkeypatch.setattr(suspension, "current_time", lambda _: now)
    switch("ruc")
    after = row(db, "incidencia", saved.id)
    if early:
        assert (after.estado, after.fecha_suspension) == (saved.estado, now)
    elif kind == "RESUELTA":
        assert (after.estado, after.fecha_cierre) == ("CERRADA", limit)
    else:
        # Volvió a la bandeja y, como sigue sin cerrar, se suspende.
        assert (after.estado, after.fecha_suspension) == ("ABIERTA", now)


def test_the_new_deadlines_are_complete(db, fill, switch, monkeypatch):
    """Exactamente 48 y 2 horas desde que se recupera; las 2, desde el aviso (7.2)."""
    fill("RESUELTA", 1)
    fill("REABIERTA", 1)
    switch("ruc")
    db.rollback()
    now = db.scalar(text("SELECT clock_timestamp()")) + timedelta(days=3)
    monkeypatch.setattr(suspension, "current_time", lambda _: now)
    switch("ruc", True)
    solved, reopened = rows(db, "incidencia")
    assert solved.fecha_limite_confirmacion - now == timedelta(hours=48)
    assert reopened.fecha_limite_respuesta - now == timedelta(hours=2)
    (notice,) = rows(db, "notificacion", tipo="INCIDENCIA_REABIERTA")
    assert notice.fecha_creacion == now
    noted = rows(db, "registro_actividad", accion="INCIDENCIA_RECUPERADA")
    assert [r.fecha_hora for r in noted] == [now, now]


def test_what_is_suspended_is_not_a_deadline(migrated_engine, db, fill, switch):
    """Por mucho que dure, el programa no la cierra ni la devuelve."""
    fill("RESUELTA", 3)
    fill("REABIERTA", 3)
    switch("cliente")
    before = everything(db)
    with Session(migrated_engine) as session:
        assert process_deadlines(session) == (0, 0)
    assert everything(db) == before


# --- Un solo límite de espera ---


@pytest.mark.parametrize("what", ["suspender", "recuperar", "desactivar"])
def test_all_the_waits_share_one_limit(
    migrated_engine, db, org, fill, switch, monkeypatch, what
):
    """Varias ocupadas, una tras otra: se rechaza a tiempo y no guarda nada."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 1)
    fill("REABIERTA", 5)
    step = ("técnico",) if what == "desactivar" else ("ruc", what == "recuperar")
    if what == "recuperar":
        switch("ruc")
    before = everything(db)
    ids = [i.id for i in before["incidencia"]]
    db.rollback()
    with (
        migrated_engine.connect() as one,
        migrated_engine.connect() as two,
        migrated_engine.connect() as three,
    ):
        query = text("SELECT FROM incidencia WHERE id = :id FOR UPDATE")
        for holder, id in zip((one, two, three), ids[1:4], strict=True):
            holder.execute(query, {"id": id})
        with (
            released_after(0.4, one),
            released_after(0.8, two),
            released_after(2, three),
        ):
            start = monotonic()
            takes(lambda: switch(*step), 1.6)
            # Esperó por las dos primeras: ninguna agotaba el límite por sí sola.
            assert monotonic() - start > 0.9
    assert everything(db) == before


def test_a_busy_technician_has_the_same_limit(
    migrated_engine, db, org, fill, switch, monkeypatch
):
    """Al recuperarlas se espera a quien esté cambiando la cuenta de su técnico."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.5)
    fill("REABIERTA", 2)
    switch("ruc")
    before = everything(db)
    db.rollback()
    with migrated_engine.connect() as holder:
        query = text("SELECT FROM usuario WHERE id = :id FOR UPDATE")
        holder.execute(query, {"id": org[TECNICO]})
        takes(lambda: switch("ruc", True), 1.2)
    assert everything(db) == before


def test_closing_the_sessions_only_has_what_is_left(
    migrated_engine, db, org, switch, monkeypatch
):
    """Si se esperó por una sesión ocupada, cerrarla ya no dispone de ese tiempo."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 1)
    acting_as(migrated_engine, org[TECNICO])
    before = everything(db)
    db.rollback()
    with migrated_engine.connect() as one, migrated_engine.connect() as two:
        query = text("SELECT FROM sesion_usuario WHERE usuario_id = :id FOR UPDATE")
        one.execute(query, {"id": org[TECNICO]})
        # Permite reservar las sesiones, pero no cambiarlas.
        two.execute(text("LOCK TABLE sesion_usuario IN SHARE MODE"))
        with released_after(0.6, one), released_after(1.8, two):
            takes(lambda: switch("técnico"), 1.35)
    assert everything(db) == before
