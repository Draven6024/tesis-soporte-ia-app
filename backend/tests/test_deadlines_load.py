"""Los plazos con muchas incidencias, muchas peticiones y todas las conexiones ocupadas."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from functools import partial
from threading import Thread, Timer
from time import monotonic, sleep
from uuid import uuid4

import incident_tools
import psycopg
import pytest
from api_tools import acting_as, update
from incident_tools import PROBLEM, add_person, row, rows
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.api import security
from app.models import Incidencia, Rol
from app.models.incidents import EstadoIncidencia
from app.services import changes, deadlines, incidents
from app.services.incidents import DeQuien, PossibleDuplicates
from app.services.permissions import active_user
from app.services.reservations import AccountBusy

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol

# Por confirmar, por responder y cerradas: mucho más de lo que tendría una MYPE.
MANY = 10_000


@pytest.fixture
def actors(migrated_engine, org):
    return {rol: acting_as(migrated_engine, org[rol]) for rol in Rol}


@pytest.fixture
def fill(db, org):
    return partial(incident_tools.fill, db, org)


@pytest.fixture
def crowd(migrated_engine):
    """Ocupa todas las conexiones libres."""
    held = []

    def _crowd():
        pool = migrated_engine.pool
        while pool.checkedout() < pool.size() + pool._max_overflow:
            held.append(migrated_engine.connect())

    yield _crowd
    for connection in held:
        connection.close()


def report(actor, org, **options):
    values = {"ruc_id": org["ruc"], "descripcion": PROBLEM} | options
    values.setdefault("identificador_envio", uuid4())
    return lambda session: incidents.report_incident(session, actor, **values)


# --- El plan de PostgreSQL ---


def nodes(plan):
    yield plan
    for child in plan.get("Plans", []):
        yield from nodes(child)


@contextmanager
def deadline_queries(engine):
    """Reúne, tal como se envían, las consultas que buscan plazos vencidos."""
    found = []

    def keep(_, __, statement, parameters, ___, ____):
        if statement.startswith("WITH vencida"):
            found.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", keep)
    try:
        yield found
    finally:
        event.remove(engine, "before_cursor_execute", keep)


def page_of(access, estados, offset=0):
    reading = incidents.matching(access, DeQuien.TODAS, None, None)
    return incidents.changes_the_page(access, reading, estados, limit=5, offset=offset)


SCOPES = {
    "programa": lambda org, access: None,
    "listado": lambda org, access: page_of(access, [EstadoIncidencia.ABIERTA]),
    "listado sin filtro": lambda org, access: page_of(access, []),
    "reporte": lambda org, access: Incidencia.ruc_id == org["ruc"],
}


@pytest.mark.parametrize("recent", [True, False], ids=["al día", "atrasadas"])
def test_only_what_expired_is_read(migrated_engine, db, org, fill, recent):
    """Con miles de plazos futuros, no se recorren para encontrar los pocos vencidos.

    Tampoco si las estadísticas de PostgreSQL son anteriores a esos vencimientos.
    """
    for kind in ("RESUELTA", "REABIERTA", "CERRADA"):
        fill(kind, MANY)
    # Las otras dos, porque PostgreSQL pudo analizarlas vacías, entre dos pruebas: al
    # creer que hay un solo RUC, repite la búsqueda por cada uno.
    db.execute(text("ANALYZE incidencia, cliente_empresarial, ruc"))
    db.commit()
    fill("RESUELTA", 3, "interval '-1 hour'")
    fill("REABIERTA", 2, "interval '-1 hour'")
    if recent:
        db.execute(text("ANALYZE incidencia"))
        db.commit()
    with Session(migrated_engine) as session:
        access = active_user(session, org[ADMIN])
        for name, scope in SCOPES.items():
            with deadline_queries(migrated_engine) as found:
                # La misma conexión varias veces: PostgreSQL puede cambiar de plan.
                for _ in range(12):
                    with pytest.raises(AccountBusy):
                        deadlines.require_on_time(session, scope(org, access))
            for limit in (None, 100):
                with deadline_queries(migrated_engine) as more:
                    deadlines._overdue(session, scope(org, access), limit)
                found += more
            generic = session.scalar(
                text(
                    "SELECT coalesce(sum(generic_plans), 0) FROM pg_prepared_statements"
                    " WHERE statement LIKE '%fecha_limite_confirmacion <=%'"
                )
            )
            assert generic == 0, name
            assert len(found) == 14
            for statement, parameters in found[-3:]:
                (plan,) = session.connection().exec_driver_sql(
                    "EXPLAIN (ANALYZE, FORMAT JSON) " + statement, parameters
                ).scalar_one()
                read = [
                    node
                    for node in nodes(plan["Plan"])
                    if node.get("Relation Name") == "incidencia"
                    or node["Node Type"] == "Bitmap Index Scan"
                ]
                assert read, name
                for node in read:
                    seen = node["Actual Rows"] * node["Actual Loops"]
                    seen += node.get("Rows Removed by Filter", 0)
                    seen += node.get("Rows Removed by Index Recheck", 0)
                    assert seen <= 5, (name, node["Node Type"], seen)


@pytest.fixture
def strangers(db, org, foreign):
    """Muchos plazos vencidos de otra proveedora y de otro cliente, ya inactivo."""
    incident_tools.fill(db, foreign, "RESUELTA", MANY // 2, "interval '-1 hour'")
    incident_tools.fill(db, foreign, "REABIERTA", MANY // 2, "interval '-1 hour'")
    owner = {"cliente_empresarial_id": org["other_client"]}
    worker = add_person(db, TRABAJADOR, mail="otro@a.example", **owner)
    inactive = org | {
        "client": org["other_client"],
        "ruc": org["other_ruc"],
        TRABAJADOR: worker,
    }
    incident_tools.fill(db, inactive, "RESUELTA", MANY // 2, "interval '-1 hour'")
    query = "UPDATE cliente_empresarial SET estado = false WHERE id = :id"
    update(db, query, id=org["other_client"])


@contextmanager
def loaded(engine):
    """Cuenta las filas de incidencias que llegan a Python."""
    counts = []

    def count(_, cursor, statement, *__):
        if "incidencia" in statement and statement.startswith("WITH"):
            counts.append(cursor.rowcount)

    event.listen(engine, "after_cursor_execute", count)
    try:
        yield counts
    finally:
        event.remove(engine, "after_cursor_execute", count)


def test_the_delays_of_others_are_not_loaded(
    migrated_engine, db, org, fill, strangers
):
    """PostgreSQL descarta lo ajeno y lo inactivo: a Python solo llega lo propio."""
    fill("RESUELTA", MANY // 2)
    fill("REABIERTA", MANY // 2)
    scopes = SCOPES | {
        # Las demás proveedoras sí entran en el programa: aquí, solo la propia.
        "programa": lambda org, _: Incidencia.empresa_proveedora_id == org["id"],
        # Ahí no se muestra ninguna de las vencidas.
        "página lejana": lambda _, access: page_of(access, [], offset=MANY - 5),
    }
    # Sin ningún vencimiento propio, y después con tres de cada plazo.
    for own in (0, 3):
        if own:
            fill("RESUELTA", own, "interval '-1 hour'")
            fill("REABIERTA", own, "interval '-1 hour'")
        db.execute(text("ANALYZE incidencia"))
        db.commit()
        expected = {
            "listado": own,
            "listado sin filtro": min(5, own * 2),
            "página lejana": 0,
        }
        with Session(migrated_engine) as session:
            access = active_user(session, org[ADMIN])
            for name, scope in scopes.items():
                for limit in (100, 1):
                    start = monotonic()
                    with loaded(migrated_engine) as counts:
                        found = deadlines._overdue(session, scope(org, access), limit)
                    elapsed = monotonic() - start
                    total = min(limit, expected.get(name, own * 2))
                    assert (len(found), counts) == (total, [total]), name
                    # Mucho menos que la espera, también en un equipo ocupado.
                    assert elapsed < 0.5, name


def test_queries_at_once_with_the_delays_of_others(
    migrated_engine, db, org, actors, fill, strangers
):
    """Nadie recibe un rechazo por los atrasos ajenos, que siguen como estaban."""
    fill("RESUELTA", 5, "interval '-1 hour'")
    fill("RESUELTA", MANY // 2)
    db.execute(text("ANALYZE incidencia"))
    db.commit()

    def ask(number):
        actor = actors[(ADMIN, TECNICO, JEFE, TRABAJADOR)[number % 4]]
        scope = page_of(actor.access, [], offset=5 * (number % 3))
        start = monotonic()
        with Session(migrated_engine) as session:
            security.open_on_time(session, actor, scope)
        return monotonic() - start

    with ThreadPoolExecutor(16) as executor:
        times = list(executor.map(ask, range(32)))
    assert max(times) < changes.CHANGE_WAIT
    states = {}
    for incident in rows(db, "incidencia"):
        key = (incident.empresa_proveedora_id, incident.cliente_empresarial_id)
        states.setdefault(key, []).append(incident.estado)
    own = states.pop((org["id"], org["client"]))
    # Se cerraron las de esas páginas y ninguna más de una vez.
    assert own.count("RESUELTA") >= MANY // 2
    kinds = [e.tipo for e in rows(db, "evento_incidencia")]
    assert kinds.count("CERRADA_SIN_CONFIRMAR") == own.count("CERRADA")
    assert all("CERRADA" not in others for others in states.values())


# --- Exactamente a su hora ---


@pytest.mark.parametrize("kind", ["RESUELTA", "REABIERTA"])
def test_it_expires_at_its_exact_time(migrated_engine, db, fill, monkeypatch, kind):
    """Ni un microsegundo antes. La búsqueda y la aplicación usan el mismo límite."""
    fill(kind, 1, "interval '-1 hour'")
    (saved,) = rows(db, "incidencia")
    limit = saved.fecha_limite_confirmacion or saved.fecha_limite_respuesta
    if kind == "RESUELTA":
        assert limit - saved.fecha_resolucion == timedelta(hours=48)
    scope = Incidencia.id == saved.id
    for early, expected in ((1, (0, 0)), (0, (1, 0))):
        now = limit - timedelta(microseconds=early)
        monkeypatch.setattr(deadlines, "current_time", lambda _, now=now: now)
        with Session(migrated_engine) as session:
            if early:
                deadlines.require_on_time(session, scope)
            else:
                with pytest.raises(AccountBusy):
                    deadlines.require_on_time(session, scope)
            session.rollback()
            assert deadlines.process_deadlines(session) == expected
    after = row(db, "incidencia", saved.id)
    assert after.estado == ("CERRADA" if kind == "RESUELTA" else "ABIERTA")
    ended = after.fecha_cierre or rows(db, "asignacion_incidencia")[-1].fecha_fin
    assert ended == limit


# --- Un solo límite de espera ---


@pytest.fixture
def one_second(monkeypatch):
    monkeypatch.setattr(changes, "CHANGE_WAIT", 1)


def takes(action, seconds):
    """La operación se rechaza para que se repita, y no tarda más."""
    start = monotonic()
    with pytest.raises(AccountBusy):
        action()
    assert monotonic() - start < seconds


def test_the_wait_of_a_report_is_two_seconds():
    assert changes.CHANGE_WAIT == 2


def test_a_report_shares_one_wait(migrated_engine, db, org, actors, fill, one_second):
    """Espera por un plazo ocupado y después por la conversación: todo cuenta junto."""
    fill("RESUELTA", 1, "interval '-1 hour'")
    with Session(migrated_engine) as holder, Session(migrated_engine) as session:
        holder.execute(text("SELECT 1 FROM incidencia FOR UPDATE"))
        holder.execute(text("SELECT 1 FROM conversacion FOR UPDATE"))
        takes(lambda: report(actors[TRABAJADOR], org)(session), 1.5)


@pytest.mark.parametrize("release", [1, 2, 3])
def test_a_report_does_not_wait_long_for_a_connection(
    migrated_engine, db, org, actors, fill, one_second, crowd, monkeypatch, release
):
    """La suelta al empezar, tras comprobar el acceso y tras buscar los plazos.

    En cada uno de esos momentos, otros la ocupan.
    """
    fill("RESUELTA", 1)
    db.rollback()
    with Session(migrated_engine) as session:
        rollback, calls = session.rollback, []

        def rollback_and_crowd():
            rollback()
            calls.append(1)
            if len(calls) == release:
                crowd()

        monkeypatch.setattr(session, "rollback", rollback_and_crowd)
        takes(lambda: report(actors[TRABAJADOR], org)(session), 1.8)


@pytest.mark.parametrize("who", ["reporte", "consulta"])
def test_the_search_has_a_limit_too(migrated_engine, db, org, actors, one_second, who):
    """PostgreSQL no la termina a tiempo: se cancela y se puede repetir."""

    def act(session):
        if who == "reporte":
            return report(actors[TRABAJADOR], org)(session)
        scope = Incidencia.ruc_id == org["ruc"]
        return security.open_on_time(session, actors[JEFE], scope)

    db.rollback()
    with migrated_engine.connect() as holder, Session(migrated_engine) as session:
        holder.execute(text("LOCK TABLE incidencia IN ACCESS EXCLUSIVE MODE"))
        # Por si no se cancelara, para que la prueba falle en vez de quedarse esperando.
        release = Timer(4, holder.rollback)
        release.start()
        try:
            takes(lambda: act(session), 1.8)
        finally:
            release.cancel()
            release.join()


@contextmanager
def released_after(seconds, holder):
    """Libera lo que ocupa esa conexión pasado un tiempo, o al terminar."""
    timer = Timer(seconds, holder.rollback)
    timer.start()
    try:
        yield
    finally:
        timer.join()


@pytest.mark.parametrize("table", ["conversacion", "ruc", "mensaje"])
def test_the_first_queries_of_a_report_have_a_limit(
    migrated_engine, db, org, actors, one_second, table
):
    """Todavía no reservó nada y ya cuenta el tiempo: acceso, RUC y envío anterior."""
    db.rollback()
    with migrated_engine.connect() as holder, Session(migrated_engine) as session:
        holder.execute(text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))
        with released_after(3, holder):
            takes(lambda: report(actors[TRABAJADOR], org)(session), 1.8)
    assert not rows(db, "incidencia")


@pytest.mark.parametrize("who", ["reporte", "consulta"])
def test_reading_the_time_has_a_limit_too(
    migrated_engine, org, actors, one_second, monkeypatch, who
):
    def slow(session):
        return session.scalar(text("SELECT clock_timestamp() FROM pg_sleep(3)"))

    monkeypatch.setattr(deadlines, "current_time", slow)
    with Session(migrated_engine) as session:
        if who == "reporte":
            takes(lambda: report(actors[TRABAJADOR], org)(session), 1.8)
        else:
            scope = Incidencia.ruc_id == org["ruc"]
            takes(lambda: security.open_on_time(session, actors[JEFE], scope), 1.8)


@contextmanager
def watching_waits(engine, holders, on_wait):
    """Anota cuándo empieza la aplicación a esperar por cada una de esas conexiones."""
    names = {
        connection.scalar(text("SELECT pg_backend_pid()")): name
        for name, connection in holders.items()
    }
    seen, finished = {}, []
    query = text(
        "SELECT DISTINCT unnest(pg_blocking_pids(pid)) FROM pg_stat_activity"
        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )

    def watch():
        with engine.connect() as observer:
            while not finished:
                for pid in observer.scalars(query):
                    if (name := names.get(pid)) and name not in seen:
                        seen[name] = monotonic()
                        on_wait(name)
                observer.rollback()
                sleep(0.01)

    thread = Thread(target=watch)
    thread.start()
    try:
        yield seen
    finally:
        finished.append(True)
        thread.join()


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("LOCK TABLE mensaje", "SELECT FROM conversacion FOR UPDATE"),
        ("SELECT FROM incidencia FOR UPDATE", "SELECT FROM conversacion FOR UPDATE"),
        ("SELECT FROM conversacion FOR UPDATE", "LOCK TABLE ruc"),
        ("SELECT FROM conversacion FOR UPDATE", "LOCK TABLE solicitud_atencion"),
    ],
    ids=["envío y reserva", "plazo y reserva", "reserva y RUC", "reserva y guardado"],
)
def test_successive_waits_share_the_same_time(
    migrated_engine, db, org, actors, fill, one_second, first, second
):
    """La primera se libera a tiempo; la segunda solo dispone de lo que queda."""
    fill("RESUELTA", 1, "interval '-1 hour'")
    db.rollback()
    with (
        migrated_engine.connect() as holder,
        migrated_engine.connect() as other,
        Session(migrated_engine) as session,
    ):
        holder.execute(text(first))
        # El RUC se consulta también antes de reservar la conversación. Se ocupa cuando
        # ya pasó esa consulta: al empezar la primera espera.
        late = second == "LOCK TABLE ruc"
        if not late:
            other.execute(text(second))

        def on_wait(name):
            if late and name == "primera":
                other.execute(text(second))

        holders = {"primera": holder, "segunda": other}
        with watching_waits(migrated_engine, holders, on_wait) as seen:
            start = monotonic()
            with released_after(0.7, holder), released_after(3, other):
                takes(lambda: report(actors[TRABAJADOR], org)(session), 1.4)
                end = monotonic()
    # Esperó por las dos, una tras otra, y entre ambas consumieron un solo límite.
    assert set(seen) == {"primera", "segunda"}
    assert seen["primera"] - start < 0.5
    assert seen["segunda"] - start > 0.6
    assert end - start > 0.9
    # No quedó nada a medias del reporte rechazado.
    assert len(rows(db, "incidencia")) == 1
    assert not rows(db, "mensaje")


def test_confirming_what_expired_has_no_limit(
    migrated_engine, org, actors, fill, monkeypatch
):
    """El tiempo limita las esperas, no una confirmación que ya empezó."""
    fill("RESUELTA", 2, "interval '-1 hour'")
    commit, limits = psycopg.Connection.commit, []

    def commit_and_note(self):
        limits.append(self.execute("SHOW statement_timeout").fetchone()[0])
        commit(self)

    with Session(migrated_engine) as session:
        usual = session.scalar(text("SHOW statement_timeout"))
        monkeypatch.setattr(psycopg.Connection, "commit", commit_and_note)
        security.open_on_time(session, actors[JEFE], Incidencia.ruc_id == org["ruc"])
    assert limits == [usual, usual]


def test_the_limit_of_the_search_ends_with_it(migrated_engine, org, actors):
    """Lo que se lee después no se cancela por ese límite."""
    with Session(migrated_engine) as session:
        before = session.scalar(text("SHOW statement_timeout"))
        security.open_on_time(session, actors[JEFE], Incidencia.ruc_id == org["ruc"])
        assert session.scalar(text("SHOW statement_timeout")) == before


# --- Muchas peticiones a la vez ---


def test_many_queries_reports_and_programs_at_once(
    migrated_engine, db, org, actors, fill
):
    """Más peticiones que conexiones: cada plazo se aplica una vez y ninguna se atasca."""
    fill("RESUELTA", 20, "interval '-1 hour'")
    fill("REABIERTA", 20, "interval '-1 hour'")
    db.rollback()
    scope = Incidencia.ruc_id == org["ruc"]
    actions = [
        lambda s: deadlines.process_deadlines(s) and None,
        lambda s: security.open_on_time(s, actors[ADMIN], scope) and None,
        report(actors[TRABAJADOR], org),
    ] * 6

    def run(action):
        start = monotonic()
        try:
            with Session(migrated_engine) as session:
                action(session)
            result = "hecho"
        except (AccountBusy, PossibleDuplicates) as error:
            result = type(error).__name__
        return result, monotonic() - start

    with ThreadPoolExecutor(len(actions)) as executor:
        results = list(executor.map(run, actions))
    # Las consultas y los reportes. El programa espera a cada incidencia por separado.
    slow = [r for n, r in enumerate(results) if n % 3 and r[1] > 5]
    assert not slow
    with Session(migrated_engine) as session:
        deadlines.process_deadlines(session)
    states = [i.estado for i in rows(db, "incidencia")]
    assert (states.count("CERRADA"), states.count("ABIERTA")) == (20, 20)
    kinds = [e.tipo for e in rows(db, "evento_incidencia")]
    assert kinds.count("CERRADA_SIN_CONFIRMAR") == kinds.count("DEVUELTA_A_BANDEJA") == 20
    requests = rows(db, "solicitud_atencion")
    assert len(requests) == len({r.incidencia_id for r in requests}) == 20
