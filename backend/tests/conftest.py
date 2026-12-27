"""Preparación común de las pruebas."""

import os
import secrets
from contextlib import ExitStack, nullcontext
from pathlib import Path

import httpx
import psycopg
import pytest
from sqlalchemy import Engine, event, text
from sqlalchemy.orm import Session

from app.core.config import ApiSettings, Settings
from app.db.session import create_database_engine
from app.services import authentication, changes, reservations, sessions
from db_lock import DatabaseInUse, DatabaseLock, LockLost, exclusive_test_database
from db_settings import DatabaseTestSettings
from pydantic import ValidationError

# Valores ficticios: permiten crear la aplicación sin una base de datos real.
FAKE_DATABASE_ENV = {
    "DB_HOST": "localhost",
    "DB_PORT": "5432",
    "DB_NAME": "ficticia_test",
    "DB_USER": "usuario_ficticio",
    "DB_PASSWORD": "clave-ficticia",
}
# Clave de firma distinta en cada ejecución: no sirve fuera de las pruebas.
FAKE_ENV = FAKE_DATABASE_ENV | {"JWT_SECRET": secrets.token_urlsafe(48)}

# Los valores ficticios se admiten para probar conexiones que deben fallar.
ALLOWED_DATABASES = {"soporte_test", FAKE_DATABASE_ENV["DB_NAME"]}
ALLOWED_USERS = {"soporte_test_app", FAKE_DATABASE_ENV["DB_USER"]}


def _isolate_settings():
    """Aísla las pruebas del .env personal y de las variables del equipo."""
    for settings_class in (Settings, ApiSettings):
        settings_class.model_config["env_file"] = None

    # Se comparan sin distinguir mayúsculas, igual que hace pydantic-settings.
    for name in list(os.environ):
        # PostgreSQL también lee variables PG*, como PGHOSTADDR o PGOPTIONS.
        if name.lower() in Settings.model_fields or name.upper().startswith("PG"):
            del os.environ[name]

    os.environ.update(FAKE_ENV)


# Se ejecuta aquí, y no en una fixture, porque pytest carga este archivo antes
# que los de pruebas. Así protege también lo que estos importen al inicio.
# Solo afecta al proceso de pytest, no a las variables del equipo.
_isolate_settings()


@event.listens_for(Engine, "do_connect")
def _only_test_databases(dialect, connection_record, cargs, cparams):
    """Última barrera: los motores solo usan la base y el usuario de pruebas."""
    name, user = cparams.get("dbname"), cparams.get("user")
    if name not in ALLOWED_DATABASES or user not in ALLOWED_USERS:
        raise RuntimeError(f"Las pruebas no pueden conectarse a {name!r} como {user!r}")


def pytest_configure(config):
    """Evita que el detalle de un error muestre contraseñas.

    Los formatos auto y long, y las opciones --showlocals y --full-trace, imprimen
    los argumentos y variables de cada función. Si PostgreSQL no responde, entre
    ellos está la contraseña que recibe psycopg.
    """
    if config.option.tbstyle in ("auto", "long"):
        config.option.tbstyle = "short"
    config.option.showlocals = False
    config.option.fulltrace = False


# --- Pruebas de integración ---

# Bloqueo de esta ejecución. Es None si ninguna prueba elegida usa PostgreSQL.
_run_lock: DatabaseLock | None = None


def _require_lock():
    """Detiene toda la ejecución si ya no tiene la base reservada."""
    if _run_lock is None:
        return
    try:
        _run_lock.check()
    except LockLost:
        pytest.exit(
            "Se perdió el bloqueo de soporte_test: otra ejecución pudo empezar a"
            " usarla. Las pruebas se detienen sin limpiar la base, y sus resultados no"
            " son válidos. Vuelve a ejecutarlas desde el principio.",
            returncode=1,
        )


@event.listens_for(Engine, "before_cursor_execute")
def _check_lock_before_each_statement(*_):
    """Incluye las migraciones y la limpieza, que también usan motores."""
    _require_lock()


@event.listens_for(Engine, "commit")
def _check_lock_before_each_commit(connection):
    """Si el bloqueo se perdió durante la transacción, sus cambios no se guardan."""
    _require_lock()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    if item.get_closest_marker("integration"):
        _require_lock()


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items):
    """Marca como integration las pruebas que usan PostgreSQL."""
    for item in items:
        if "database_settings" in item.fixturenames:
            item.add_marker("integration")


def pytest_collection_finish(session):
    """Prepara el uso de PostgreSQL, si alguna prueba elegida lo necesita.

    Detiene la ejecución si las credenciales no son válidas, si no hay conexión o si
    otra ejecución está usando la base. Ocurre antes de ejecutar ninguna prueba.
    """
    global _run_lock

    if session.config.option.collectonly:
        return
    if not any(item.get_closest_marker("integration") for item in session.items):
        return

    try:
        settings = DatabaseTestSettings()
    except ValidationError as error:
        # Solo se muestran los nombres de las variables, nunca sus valores.
        names = ", ".join(str(e["loc"][0]).upper() for e in error.errors())
        pytest.exit(
            "Falta backend/.env.test o su configuración no es válida."
            f" Revisa: {names}.\nCréalo a partir de .env.test.example (README,"
            " apartado 3). Para ejecutar solo las pruebas sin PostgreSQL:"
            ' python -m pytest -m "not integration"',
            returncode=1,
        )

    lock = ExitStack()
    try:
        _run_lock = lock.enter_context(exclusive_test_database(settings))
    except DatabaseInUse:
        pytest.exit(
            "Otra ejecución de las pruebas está usando soporte_test. Espera a que"
            " termine y vuelve a intentarlo. No se ha modificado nada.",
            returncode=1,
        )
    except psycopg.OperationalError as error:
        pytest.exit(f"No se pudo conectar a soporte_test: {error}", returncode=1)
    # pytest lo ejecuta al final de todo, después de la limpieza de las fixtures y
    # también si la ejecución se interrumpe.
    session.config.add_cleanup(lock.close)


def _partial_reasons(session, stats):
    """Motivos por los que esta ejecución no equivale a la suite completa."""
    # Cada prueba tiene tres fases: "setup", "call" y "teardown". Solo "call" ejecuta
    # su contenido; opciones como --setup-only se quedan en la preparación.
    reports = [report for group in stats.values() for report in group]
    executed = {r.nodeid for r in reports if getattr(r, "when", None) == "call"}
    all_files = set(Path(__file__).parent.glob("test_*.py"))

    reasons = {
        "se eligieron pruebas sueltas": any("::" in a for a in session.config.args),
        "hay pruebas excluidas por un filtro": stats.get("deselected"),
        "faltan archivos de pruebas": all_files - {i.path for i in session.items},
        "hay pruebas omitidas": stats.get("skipped") or stats.get("xfailed"),
        "no se ejecutaron todas": {i.nodeid for i in session.items} - executed,
    }
    return [reason for reason, applies in reasons.items() if applies]


def pytest_terminal_summary(terminalreporter, exitstatus):
    """Distingue la verificación completa de una ejecución parcial."""
    reasons = _partial_reasons(terminalreporter._session, terminalreporter.stats)

    if reasons:
        terminalreporter.write_line(
            f"EJECUCIÓN PARCIAL: {'; '.join(reasons)}."
            " No vale como verificación completa.",
            yellow=True,
        )
    elif exitstatus == 0:
        terminalreporter.write_line("SUITE COMPLETA: se ejecutaron todas las pruebas.")


@pytest.fixture
def anyio_backend():
    """Ejecuta las pruebas asíncronas con asyncio."""
    return "asyncio"


@pytest.fixture
def make_client():
    """Crea clientes HTTP que llaman a la API sin abrir un servidor."""
    from app.main import create_app

    def _make_client(**settings_values):
        app = create_app(ApiSettings(**settings_values))
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        )

    return _make_client


@pytest.fixture(scope="session")
def database_settings():
    """Configuración de la base de pruebas. Usarla marca la prueba como integration."""
    yield DatabaseTestSettings()
    # Última comprobación: cubre lo ocurrido desde la última consulta.
    if _run_lock and not _run_lock.lost:
        _require_lock()


@pytest.fixture(scope="session")
def database_lock(database_settings):
    """Bloqueo de esta ejecución. Si se perdió, no se debe limpiar la base."""
    return _run_lock


@pytest.fixture
def database_engine(database_settings):
    """Motor conectado a la base de pruebas; se cierra al terminar."""
    engine = create_database_engine(database_settings)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def migrated_engine(database_settings, database_lock):
    """Motor de la base de pruebas, con las tablas recién creadas.

    Las elimina antes por si una ejecución interrumpida dejó datos. Al terminar
    comprueba que las pruebas no hayan dejado ninguno.
    """
    from alembic import command
    from migration_tools import alembic_config

    from app.db.base import Base

    config = alembic_config(database_settings)
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    engine = create_database_engine(database_settings)
    yield engine

    if database_lock.lost:
        engine.dispose()
        return
    with engine.connect() as connection:
        leftovers = [
            table
            for table in Base.metadata.tables
            if connection.scalar(text(f"SELECT EXISTS (SELECT FROM {table})"))
        ]
    engine.dispose()
    assert not leftovers, f"Las pruebas dejaron datos en: {leftovers}"


@pytest.fixture
def connection(migrated_engine):
    """Conexión cuyos cambios se deshacen al terminar la prueba."""
    with migrated_engine.connect() as connection:
        yield connection
        connection.rollback()


@pytest.fixture
def session(connection):
    """Sesión cuyos cambios se deshacen, aunque la prueba los confirme."""
    # Con una transacción ya abierta en la conexión, los commit() de la sesión solo
    # confirman un punto intermedio.
    connection.begin()
    with Session(connection, join_transaction_mode="create_savepoint") as session:
        yield session


@pytest.fixture
def saved(migrated_engine, database_lock):
    """Proveedora guardada de verdad, para las pruebas con varias conexiones."""
    from integrity_tools import RUC_A, create_provider, delete_all_rows

    try:
        with Session(migrated_engine) as session, session.begin():
            data = create_provider(session, "a", RUC_A)
        yield data
    finally:
        if not database_lock.lost:
            delete_all_rows(migrated_engine)


@pytest.fixture
def people(migrated_engine, saved):
    """Como saved, con una contraseña real para cada usuario."""
    from integrity_tools import set_passwords

    with Session(migrated_engine) as session, session.begin():
        return set_passwords(session, saved)


@pytest.fixture
def app(migrated_engine, people):
    """La API real, conectada a la base de pruebas."""
    from api_tools import WEB

    from app.api.security import CurrentUser
    from app.main import create_app

    app = create_app(ApiSettings(web_origins=WEB))
    app.state.engine = migrated_engine

    @app.get("/prueba")
    def protected(current: CurrentUser):
        return {"usuario": current.access.usuario_id}

    return app


@pytest.fixture
def connect(app):
    """Abre un dispositivo con la sesión iniciada."""
    from api_tools import Device

    def _connect(kind, *args, **options):
        device = Device(app, kind)
        assert device.login(*args, **options).status_code == 200
        return device

    return _connect


@pytest.fixture
def db(migrated_engine):
    """Otra conexión: solo ve lo que ya está confirmado."""
    with Session(migrated_engine) as session:
        yield session


@pytest.fixture
def acting(migrated_engine, people):
    """Sesiones abiertas del personal de soporte, para llamar a los servicios."""
    from api_tools import acting_as

    staff = ("ADMINISTRADOR_SOPORTE", "second_admin", "TECNICO")
    return {key: acting_as(migrated_engine, people[key]) for key in staff}


@pytest.fixture
def separate_processes(monkeypatch):
    """Cada operación actúa como si estuviera en otro proceso, y espera sin prisa.

    Solo las coordina PostgreSQL. Los turnos y los plazos tienen sus propias pruebas.
    """
    monkeypatch.setattr(reservations, "_in_turn", lambda *_: nullcontext())
    monkeypatch.setattr(authentication, "LOGIN_WAIT", 60)
    monkeypatch.setattr(authentication, "CHANGE_WAIT", 60)
    monkeypatch.setattr(sessions, "SESSION_WAIT", 60)


@pytest.fixture
def patient(monkeypatch):
    """Como en procesos distintos: solo coordina PostgreSQL, y sin prisa."""
    monkeypatch.setattr(reservations, "_in_turn", lambda *_: nullcontext())
    monkeypatch.setattr(changes, "CHANGE_WAIT", 60)


@pytest.fixture
def org(migrated_engine, people):
    """Los dos clientes de people, cada uno con un RUC y una dirección."""
    from api_tools import RUC_3
    from integrity_tools import RUC_X, insert

    data = dict(people)
    with migrated_engine.begin() as connection:
        for key, number in (("client", RUC_X), ("other_client", RUC_3)):
            ruc = insert(
                connection,
                "ruc",
                empresa_proveedora_id=people["id"],
                cliente_empresarial_id=people[key],
                numero_ruc=number,
            )
            address = insert(connection, "direccion_ruc", ruc_id=ruc)
            prefix = "" if key == "client" else "other_"
            data |= {prefix + "ruc": ruc, prefix + "address": address}
    return data


@pytest.fixture
def foreign(migrated_engine, people):
    """Otra proveedora con un cliente, un RUC y una dirección."""
    from api_tools import RUC_1
    from integrity_tools import RUC_B, create_provider, insert

    with Session(migrated_engine) as session, session.begin():
        data = create_provider(session, "b", RUC_B)
        connection = session.connection()
        ruc = insert(
            connection,
            "ruc",
            empresa_proveedora_id=data["id"],
            cliente_empresarial_id=data["client"],
            numero_ruc=RUC_1,
        )
        address = insert(connection, "direccion_ruc", ruc_id=ruc)
    return data | {"ruc": ruc, "address": address}


@pytest.fixture
def staff(org, migrated_engine):
    """org, con una dirección más y el trabajador ya asignado a la primera."""
    from integrity_tools import insert

    with migrated_engine.begin() as connection:
        second = insert(
            connection, "direccion_ruc", ruc_id=org["ruc"], direccion="Jr. Dos 2"
        )
        assignment = insert(
            connection,
            "usuario_direccion",
            usuario_id=org["TRABAJADOR"],
            cliente_empresarial_id=org["client"],
            ruc_id=org["ruc"],
            direccion_ruc_id=org["address"],
        )
    return org | {"second": second, "assignment": assignment}


@pytest.fixture
def world(app, migrated_engine, people, monkeypatch):
    """Dos proveedoras completas, para comprobar permisos y aislamiento.

    Con margen en las esperas: si el disco va lento, un plazo vencido no es un error de
    permisos. Los plazos reales tienen sus propias pruebas.
    """
    from access_matrix import World

    monkeypatch.setattr(changes, "CHANGE_WAIT", 60)
    monkeypatch.setattr(sessions, "SESSION_WAIT", 60)
    return World(app, migrated_engine, people)
