"""Preparación común de las pruebas."""

import os
from pathlib import Path

import httpx
import pytest
from sqlalchemy import Engine, event

from app.core.config import Settings
from app.db.session import create_database_engine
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

# Los valores ficticios se admiten para probar conexiones que deben fallar.
ALLOWED_DATABASES = {"soporte_test", FAKE_DATABASE_ENV["DB_NAME"]}
ALLOWED_USERS = {"soporte_test_app", FAKE_DATABASE_ENV["DB_USER"]}


def _isolate_settings():
    """Aísla las pruebas del .env personal y de las variables del equipo."""
    Settings.model_config["env_file"] = None

    # Se comparan sin distinguir mayúsculas, igual que hace pydantic-settings.
    for name in list(os.environ):
        # PostgreSQL también lee variables PG*, como PGHOSTADDR o PGOPTIONS.
        if name.lower() in Settings.model_fields or name.upper().startswith("PG"):
            del os.environ[name]

    os.environ.update(FAKE_DATABASE_ENV)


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


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items):
    """Marca como integration las pruebas que usan PostgreSQL."""
    for item in items:
        if "database_settings" in item.fixturenames:
            item.add_marker("integration")


def pytest_collection_finish(session):
    """Detiene la ejecución si hacen falta las credenciales y no son válidas."""
    if session.config.option.collectonly:
        return
    if not any(item.get_closest_marker("integration") for item in session.items):
        return

    try:
        DatabaseTestSettings()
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
        app = create_app(Settings(**settings_values))
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        )

    return _make_client


@pytest.fixture
def database_settings():
    """Configuración de la base de pruebas. Usarla marca la prueba como integration."""
    return DatabaseTestSettings()


@pytest.fixture
def database_engine(database_settings):
    """Motor conectado a la base de pruebas; se cierra al terminar."""
    engine = create_database_engine(database_settings)
    yield engine
    engine.dispose()
