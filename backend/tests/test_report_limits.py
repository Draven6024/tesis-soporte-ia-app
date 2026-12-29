"""Qué ocurre cuando se agota el tiempo de un reporte o se corta su confirmación."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from time import monotonic, sleep

import psycopg
import pytest
from api_tools import MOVIL, code, everything, update
from incident_tools import (
    PROBLEM,
    check_finished,
    conversation_of,
    envelope,
    fill,
    give,
    row,
    rows,
)
from integrity_tools import email
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api import security
from app.db import session as database
from app.models import Rol
from app.services import changes, deadlines, incidents, reservations
from app.services.reservations import AccountBusy, limited

BUSY = (503, "CUENTA_OCUPADA")
FAILED = (500, "ERROR_INTERNO")
ONE_OF_EACH = ("incidencia", "mensaje", "solicitud_atencion")
NEW_ROWS = (*ONE_OF_EACH, "evento_incidencia", "notificacion")


@pytest.fixture(autouse=True)
def one_second(monkeypatch):
    monkeypatch.setattr(changes, "CHANGE_WAIT", 1)


@pytest.fixture
def worker(connect, org):
    return connect(MOVIL, email(Rol.TRABAJADOR))


@pytest.fixture
def ask(worker, org):
    """La misma petición cada vez, como al repetirla desde el teléfono."""
    body = envelope(ruc_id=org["ruc"], descripcion=PROBLEM)
    return {
        "reporte": lambda: worker.call("POST", "/incidents", body),
        "consulta": lambda: worker.call("GET", "/incidents"),
    }


@pytest.fixture
def replace_query(monkeypatch):
    """Cambia una consulta por otra, que PostgreSQL ejecuta de verdad. Una sola vez."""

    def _replace(chosen, instead, first=lambda: None):
        execute, done = psycopg.Cursor.execute, []

        def execute_instead(self, query, params=None, **options):
            if not done and chosen(str(query), params):
                done.append(query)
                first()
                return execute(self, instead)
            return execute(self, query, params, **options)

        monkeypatch.setattr(psycopg.Cursor, "execute", execute_instead)
        return done

    return _replace


def with_limit(query_to_choose=""):
    """Con el límite ya puesto, la primera que contiene ese texto o la que lo renueva."""
    seen = []

    def chosen(query, params):
        limits = isinstance(params, tuple) and params[:1] == ("statement_timeout",)
        found = bool(seen) and (query_to_choose in query if query_to_choose else limits)
        if limits:
            seen.append(query)
        return found

    return chosen


CHOSEN = {
    "fijar el límite": with_limit,
    "restaurarlo": lambda: with_limit("reset_val"),
    "leer la hora": lambda: with_limit("clock_timestamp"),
}


def check_connections(engine):
    """Todas las conexiones libres funcionan y con el límite habitual."""
    held = [engine.connect() for _ in range(engine.pool.checkedin() or 1)]
    try:
        for connection in held:
            usual = "SELECT reset_val, setting FROM pg_settings WHERE name = :name"
            row = connection.execute(text(usual), {"name": "statement_timeout"}).one()
            assert row.reset_val == row.setting
    finally:
        for connection in held:
            connection.close()


# --- PostgreSQL cancela una consulta ---

CANCEL = "SELECT pg_cancel_backend(pg_backend_pid()), pg_sleep(0.5)"


@pytest.mark.parametrize("who", ["reporte", "consulta"])
@pytest.mark.parametrize("step", CHOSEN)
def test_running_out_of_time_is_always_repeatable(
    migrated_engine, db, ask, replace_query, who, step
):
    """También si se cancela la consulta con la que se pone o se quita el límite."""
    done = replace_query(CHOSEN[step](), "SELECT pg_sleep(5)")
    start = monotonic()
    assert code(ask[who]()) == BUSY
    assert monotonic() - start < 2
    assert done
    assert not rows(db, "incidencia")
    check_connections(migrated_engine)
    assert ask[who]().status_code == (201 if who == "reporte" else 200)


@pytest.mark.parametrize("who", ["reporte", "consulta"])
@pytest.mark.parametrize("step", CHOSEN)
def test_other_cancellations_are_not_hidden(
    migrated_engine, db, ask, replace_query, who, step
):
    """Alguien la cancela cuando aún quedaba tiempo: no es una espera agotada."""
    done = replace_query(CHOSEN[step](), CANCEL)
    assert code(ask[who]()) == FAILED
    assert done
    assert not rows(db, "incidencia")
    check_connections(migrated_engine)
    assert ask[who]().status_code == (201 if who == "reporte" else 200)


@pytest.fixture
def limits(monkeypatch):
    """La hora límite de cada petición, en orden."""
    noted = []
    for module in (incidents, security):

        def note_limit(session, until, original=module.limited):
            noted.append(until)
            return original(session, until)

        monkeypatch.setattr(module, "limited", note_limit)
    return noted


@pytest.fixture
def stop_clock(monkeypatch, limits):
    """Detiene el reloj del servicio a esa distancia de la hora límite."""

    def _stop(distance):
        stopped = limits[-1] + distance
        monkeypatch.setattr(reservations, "monotonic", lambda: stopped)

    return _stop


@pytest.mark.parametrize("who", ["reporte", "consulta"])
@pytest.mark.parametrize("step", CHOSEN)
@pytest.mark.parametrize(
    ("distance", "expected"), [(-0.001, FAILED), (0, BUSY)], ids=["1 ms antes", "límite"]
)
def test_a_cancellation_counts_as_time_only_when_it_is_over(
    db, ask, replace_query, stop_clock, who, step, distance, expected
):
    """La cancela otra causa. Hasta la hora límite, se ve como lo que es.

    Desde ella no se puede distinguir de una espera agotada: es el riesgo aceptado. En
    ninguno de los dos casos se guarda nada.
    """
    done = replace_query(CHOSEN[step](), CANCEL, first=lambda: stop_clock(distance))
    assert code(ask[who]()) == expected
    assert done
    for table in NEW_ROWS:
        assert not rows(db, table), table


@pytest.mark.parametrize("query", ["FOR NO KEY UPDATE", "INSERT INTO incidencia"])
def test_a_slow_rollback_does_not_hide_the_cause(
    db, ask, replace_query, monkeypatch, query
):
    """Deshacer también tarda. Cuenta la hora de antes, no la de después."""
    done = replace_query(with_limit(query), CANCEL)
    rollback, waited = psycopg.Connection.rollback, []

    def slow_rollback(self):
        if done and not waited:
            waited.append(True)
            sleep(1.1)
        rollback(self)

    monkeypatch.setattr(psycopg.Connection, "rollback", slow_rollback)
    assert code(ask["reporte"]()) == FAILED
    assert waited
    for table in NEW_ROWS:
        assert not rows(db, table), table


def test_its_own_limit_is_always_recognized(migrated_engine):
    """Con límites muy cortos y sin margen: ninguna espera agotada parece otra cosa."""
    with Session(migrated_engine) as session:
        for milliseconds in range(1, 61):
            with (
                pytest.raises(AccountBusy),
                limited(session, monotonic() + milliseconds / 1000),
            ):
                session.execute(text("SELECT pg_sleep(5)"))
            session.rollback()


# --- La confirmación ---


# El bloqueo que detiene una confirmación. Solo lo usan estas pruebas.
BARRIER = 48
# Segundos que se espera, como máximo, a que se detenga la confirmación, y otros tantos a
# su respuesta. No limita el resto de la prueba.
PATIENCE = 60


@pytest.fixture
def clock(monkeypatch):
    """El reloj del servicio, que solo avanza cuando lo mueve la prueba."""
    now = [monotonic()]
    for module in (changes, database, deadlines, incidents, reservations):
        monkeypatch.setattr(module, "monotonic", lambda: now[0])
    return now


@pytest.fixture
def before_commit(monkeypatch):
    """Ejecuta algo con la sesión del reporte cuando ya solo falta confirmar."""

    def _before(action):
        ensure_current = changes.ensure_current

        def ensure_and_act(session, *args):
            ensure_current(session, *args)
            action(session)

        monkeypatch.setattr(changes, "ensure_current", ensure_and_act)

    return _before


@pytest.fixture
def held_confirmation(migrated_engine, db, ask, clock, before_commit):
    """Detiene un reporte mientras PostgreSQL lo confirma, hasta que la prueba lo suelte.

    Lo hace un disparador que solo existe durante la prueba: se ejecuta al confirmar y
    espera un bloqueo que tiene otra conexión. Entrega la respuesta pendiente, el número
    de la conexión del reporte y esa otra conexión.
    """
    numbers = []

    def note_number(session):
        connection = session.connection().connection.driver_connection
        numbers.append(connection.info.backend_pid)

    @contextmanager
    def _held():
        numbers.clear()
        waits = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
        # Al salir, también si algo falla, holder se cierra primero y suelta el bloqueo.
        with ThreadPoolExecutor(1) as executor, migrated_engine.connect() as holder:
            holder.execute(text(f"SELECT pg_advisory_xact_lock({BARRIER})"))
            answer = executor.submit(ask["reporte"])
            end = monotonic() + PATIENCE
            while not (numbers and holder.scalar(waits, {"pid": numbers[0]})):
                assert not answer.done(), answer.result().text
                assert monotonic() < end, "El reporte no llegó a confirmarse."
                sleep(0.01)
            yield answer, numbers[0], holder

    before_commit(note_number)
    with migrated_engine.connect() as connection:
        # Sin lock_timeout: en la aplicación, una confirmación no espera bloqueos.
        connection.execute(
            text(
                "CREATE FUNCTION pg_temp.wait() RETURNS trigger LANGUAGE plpgsql"
                " SET lock_timeout = 0 AS 'BEGIN"
                f" PERFORM pg_advisory_xact_lock_shared({BARRIER}); RETURN NULL; END'"
            )
        )
        connection.execute(
            text(
                "CREATE CONSTRAINT TRIGGER tg_wait AFTER INSERT ON incidencia"
                " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
                " EXECUTE FUNCTION pg_temp.wait()"
            )
        )
        connection.commit()
        yield _held
        # Libera lo que esta sesión estuviera leyendo.
        db.rollback()
        connection.execute(text("DROP FUNCTION pg_temp.wait() CASCADE"))
        connection.commit()


@pytest.mark.parametrize("distance", [-0.001, 1], ids=["con tiempo", "sin tiempo"])
def test_cancelling_the_confirmation_is_a_real_error(
    migrated_engine, db, ask, held_confirmation, clock, limits, monkeypatch, distance
):
    """Otra conexión cancela la confirmación, que ya empezó: no se agotó ninguna espera.

    PostgreSQL la deshace entera, y el mismo envío se puede repetir. No importa lo que
    tarde el equipo: el reloj del servicio está detenido y la confirmación, retenida.
    """
    monkeypatch.setattr(changes, "CHANGE_WAIT", PATIENCE)
    cancel = text(
        "SELECT pg_cancel_backend(pid) FROM pg_stat_activity"
        " WHERE pid = :pid AND query = 'COMMIT'"
    )
    with held_confirmation() as (answer, pid, holder):
        clock[0] = limits[-1] + distance
        assert holder.scalar(cancel, {"pid": pid})
        assert code(answer.result(PATIENCE)) == FAILED
    for table in NEW_ROWS:
        assert not rows(db, table), table
    check_connections(migrated_engine)
    answer = ask["reporte"]()
    assert answer.status_code == 201, answer.text
    for table in ONE_OF_EACH:
        assert len(rows(db, table)) == 1, table


def test_a_slow_confirmation_in_postgresql_ends(db, held_confirmation, clock, limits):
    """Tarda más que las esperas permitidas, y se guarda igualmente, una sola vez.

    PostgreSQL no limita lo que tarda en confirmar y el servicio no vuelve a mirar la hora.
    """
    with held_confirmation() as (answer, *_):
        sleep(1.5)
        clock[0] = limits[-1] + 1
    answer = answer.result()
    assert answer.status_code == 201, answer.text
    for table in ONE_OF_EACH:
        assert len(rows(db, table)) == 1, table


@pytest.fixture
def replace_commit(monkeypatch, before_commit):
    """Cambia una vez la confirmación del reporte, no las de la sesión."""

    def _replace(action):
        commit, reached, done = psycopg.Connection.commit, [], []

        def commit_instead(self):
            if reached and not done:
                done.append(True)
                return action(self, commit)
            return commit(self)

        before_commit(lambda _: reached.append(True))
        monkeypatch.setattr(psycopg.Connection, "commit", commit_instead)

    return _replace


def test_without_time_left_it_is_not_confirmed(
    migrated_engine, db, ask, before_commit, monkeypatch
):
    with monkeypatch.context():
        before_commit(lambda _: sleep(1.1))
        assert code(ask["reporte"]()) == BUSY
    for table in NEW_ROWS:
        assert not rows(db, table), table
    check_connections(migrated_engine)


def test_a_started_confirmation_is_not_interrupted(db, ask, replace_commit):
    """El tiempo limita las esperas anteriores. Lo ya empezado puede acabar después."""
    limits = []

    def slow(connection, commit):
        limits.append(connection.execute("SHOW statement_timeout").fetchone())
        sleep(1.2)
        commit(connection)

    replace_commit(slow)
    start = monotonic()
    answer = ask["reporte"]()
    assert monotonic() - start > 1.2
    assert answer.status_code == 201, answer.text
    assert [i.id for i in rows(db, "incidencia")] == [answer.json()["id"]]
    # Al confirmar, PostgreSQL ya no tiene el límite de la espera.
    db.rollback()
    assert limits == [tuple(db.execute(text("SHOW statement_timeout")).one())]


@pytest.mark.parametrize("was_saved", [True, False], ids=["guardado", "sin guardar"])
def test_repeating_after_an_uncertain_confirmation(
    migrated_engine, db, ask, replace_commit, was_saved
):
    """Se corta la conexión al confirmar: no se sabe si se guardó.

    No se responde que no se guardó nada. Al repetir el mismo envío queda uno solo.
    """

    def cut(connection, commit):
        if was_saved:
            commit(connection)
        connection.close()
        raise psycopg.OperationalError("conexión perdida")

    replace_commit(cut)
    assert code(ask["reporte"]()) == FAILED
    before = {table: rows(db, table) for table in NEW_ROWS}
    assert len(before["incidencia"]) == was_saved
    answer = ask["reporte"]()
    assert answer.status_code == 201, answer.text
    after = {table: rows(db, table) for table in before}
    for table in ONE_OF_EACH:
        assert len(after[table]) == 1, table
    kinds = [event.tipo for event in after["evento_incidencia"]]
    assert kinds == ["REPORTADA", "ATENCION_SOLICITADA"]
    sent = [(n.tipo, n.usuario_id) for n in after["notificacion"]]
    assert sent and len(sent) == len(set(sent))
    assert after["incidencia"][0].id == answer.json()["id"]
    if was_saved:
        assert after == before
    check_connections(migrated_engine)


# --- Plazos vencidos antes de pedir que se repita (regla B) ---


@pytest.mark.parametrize("kind", ["cierre", "respuesta"])
def test_a_rejected_report_may_save_what_expired(
    migrated_engine, db, org, foreign, connect, ask, kind
):
    """Regla aceptada: el plazo vencido se guarda entero y una vez; el reporte, nada.

    Al reportar un problema nuevo se cierran las que vencieron sin confirmar, porque ya no
    son duplicados. Si se repite un reporte guardado, se responde con esa incidencia, y
    cuenta también su plazo de dos horas.
    """
    if kind == "cierre":
        fill(db, org, "RESUELTA", 1, "interval '-1 hour'")
    else:
        assert ask["reporte"]().status_code == 201
        (reported,) = rows(db, "incidencia")
        give(db, reported.id, org[Rol.TECNICO])
        update(
            db,
            "UPDATE incidencia SET espera_respuesta = true, fecha_creacion ="
            " fecha_creacion - interval '3 hours', fecha_limite_respuesta ="
            " now() - interval '1 hour'",
        )
        update(
            db,
            "UPDATE asignacion_incidencia SET fecha_creacion = fecha_creacion"
            " - interval '3 hours', fecha_inicio = fecha_inicio - interval '3 hours'",
        )
    # La de otra proveedora también venció: este reporte no puede tocarla.
    fill(db, foreign, "RESUELTA", 1, "interval '-1 hour'")
    (expired,) = rows(db, "incidencia", empresa_proveedora_id=org["id"])
    (assignment,) = rows(db, "asignacion_incidencia", incidencia_id=expired.id)
    before = everything(db)
    with migrated_engine.connect() as holder:
        busy = text("SELECT 1 FROM conversacion WHERE id = :id FOR UPDATE")
        conversation = conversation_of(db, org[Rol.TRABAJADOR])
        db.rollback()
        holder.execute(busy, {"id": conversation})
        answer = ask["reporte"]()
        assert code(answer) == BUSY
        assert set(answer.json()) == {"detail", "codigo"}
        saved = everything(db)
        # Repetirlo mientras sigue ocupada no vuelve a aplicar el plazo.
        assert code(ask["reporte"]()) == BUSY
        assert everything(db) == saved

    # Solo cambió lo que corresponde a ese vencimiento. Del reporte no quedó nada.
    changed = {name for name in before if before[name] != saved[name]}
    returned = {"solicitud_atencion"} if kind == "respuesta" else set()
    assert changed == returned | {
        "incidencia",
        "asignacion_incidencia",
        "evento_incidencia",
        "notificacion",
    }
    for table in ("incidencia", "asignacion_incidencia"):
        pairs = zip(before[table], saved[table], strict=True)
        altered = [new for old, new in pairs if old != new]
        owner = "id" if table == "incidencia" else "incidencia_id"
        assert [getattr(new, owner) for new in altered] == [expired.id], table

    def added(newer, older, table):
        """Las filas nuevas. Las anteriores deben seguir igual."""
        assert newer[table][: len(older[table])] == older[table], table
        return newer[table][len(older[table]) :]

    def sent(newer, older):
        new = added(newer, older, "notificacion")
        return sorted((n.incidencia_id, n.tipo, n.usuario_id) for n in new)

    after = row(db, "incidencia", expired.id)
    limit = expired.fecha_limite_confirmacion or expired.fecha_limite_respuesta
    team = {org[Rol.TECNICO], org[Rol.ADMINISTRADOR_SOPORTE], org["second_admin"]}
    if kind == "cierre":
        assert (after.estado, after.motivo_cierre) == ("CERRADA", "FALTA_DE_CONFIRMACION")
        assert after.fecha_cierre == limit
        check_finished(db, assignment, "CIERRE", limit)
        events = ["CERRADA_SIN_CONFIRMAR"]
        notice = "INCIDENCIA_CERRADA_SIN_CONFIRMAR"
        people = {org[Rol.TRABAJADOR], org[Rol.TECNICO]}
    else:
        assert (after.estado, after.tecnico_responsable_id) == ("ABIERTA", None)
        check_finished(db, assignment, "SIN_RESPUESTA", limit)
        events = ["DEVUELTA_A_BANDEJA", "ATENCION_SOLICITADA"]
        notice, people = "INCIDENCIA_EN_BANDEJA", team
        (request,) = added(saved, before, "solicitud_atencion")
        assert (request.incidencia_id, request.estado) == (expired.id, "PENDIENTE")

    new = added(saved, before, "evento_incidencia")
    assert [(e.incidencia_id, e.tipo) for e in new] == [(expired.id, e) for e in events]
    assert sent(saved, before) == [(expired.id, notice, p) for p in sorted(people)]

    # Al desaparecer el bloqueo, el mismo envío termina y lo anterior no cambia.
    answer = ask["reporte"]()
    assert answer.status_code == 201, answer.text
    final = everything(db)
    if kind == "respuesta":
        # Ya estaba reportada: muestra cómo quedó.
        assert (answer.json()["id"], answer.json()["estado"]) == (expired.id, "PENDIENTE")
        assert final == saved
        technician = connect(MOVIL, email(Rol.TECNICO))
        tray = technician.call("GET", "/attention/tray").json()["elementos"]
        assert [waiting["incidencia_id"] for waiting in tray] == [expired.id]
    else:
        (report,) = added(final, saved, "incidencia")
        assert (report.id, report.estado) == (answer.json()["id"], "ABIERTA")
        for table in ("mensaje", "solicitud_atencion"):
            assert [r.incidencia_id for r in added(final, saved, table)] == [report.id]
        kinds = [e.tipo for e in added(final, saved, "evento_incidencia")]
        assert kinds == ["REPORTADA", "ATENCION_SOLICITADA"]
        assert not added(final, saved, "asignacion_incidencia")
        assert sent(final, saved) == [
            (report.id, "INCIDENCIA_DE_TRABAJADOR", org[Rol.JEFE_MYPE]),
            *((report.id, "INCIDENCIA_EN_BANDEJA", p) for p in sorted(team)),
        ]
