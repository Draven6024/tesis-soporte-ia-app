"""Pruebas de la configuración de Alembic. No aplican migraciones."""

from io import StringIO

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import inspect, text
from sqlalchemy.exc import OperationalError

from app.core.config import BACKEND_DIR, Settings

ALEMBIC_INI = BACKEND_DIR / "alembic.ini"


def alembic_config(settings=None):
    config = Config(ALEMBIC_INI, stdout=StringIO())
    if settings is not None:
        config.attributes["settings"] = settings
    return config


def test_alembic_ini_has_no_database_url():
    assert alembic_config().get_main_option("sqlalchemy.url") is None


def test_alembic_uses_the_expected_database_and_user(monkeypatch, database_settings):
    monkeypatch.setenv("DB_NAME", "soporte_dev")
    monkeypatch.setenv("DB_USER", "soporte_app")
    config = alembic_config(database_settings)
    script = ScriptDirectory.from_config(config)
    used = []

    def ask_the_server(revision, context):
        query = text("SELECT current_database(), current_user")
        used.append(tuple(context.connection.execute(query).one()))
        return []

    # Es lo que hace "alembic current", con una consulta propia en la misma
    # conexión que Alembic usa para las migraciones.
    with EnvironmentContext(config, script, fn=ask_the_server, dont_mutate=True):
        script.run_env()

    assert used == [("soporte_test", "soporte_test_app")]


def test_current_connects_without_changing_the_database(
    database_settings, database_engine
):
    tables = inspect(database_engine).get_table_names()

    command.current(alembic_config(database_settings))

    assert inspect(database_engine).get_table_names() == tables


def test_uses_the_application_settings_by_default(monkeypatch):
    # La protección de las pruebas detiene la conexión y muestra qué base se usó.
    monkeypatch.setenv("DB_NAME", "base_de_settings")

    with pytest.raises(RuntimeError, match="base_de_settings"):
        command.current(alembic_config())


def test_connection_errors_do_not_show_the_password(capsys):
    settings = Settings(db_port=1, db_host="127.0.0.1", db_password="clave-visible")

    with pytest.raises(OperationalError) as error:
        command.current(alembic_config(settings))

    output = capsys.readouterr()
    assert "clave-visible" not in str(error.value) + output.out + output.err


def test_sql_mode_is_not_available():
    with pytest.raises(CommandError, match="--sql"):
        command.upgrade(alembic_config(), "head", sql=True)
