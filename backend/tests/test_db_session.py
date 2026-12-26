"""Pruebas del motor y las sesiones que no necesitan PostgreSQL."""

import logging
import socket
import time

import psycopg
import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from app.core.config import Settings
from app.db import session as db_session
from app.db.session import build_database_url, create_database_engine

SPECIAL_PASSWORD = "p@ss:w/rd#%40?&='\"\\ ñ"


def connection_arguments(settings):
    """Argumentos que SQLAlchemy entrega a psycopg."""
    engine = create_database_engine(settings)
    _, arguments = engine.dialect.create_connect_args(engine.url)
    return arguments


def test_special_characters_reach_the_driver_unchanged():
    arguments = connection_arguments(Settings(db_password=SPECIAL_PASSWORD))
    conninfo = psycopg.conninfo.make_conninfo(password=arguments["password"])

    assert arguments["password"] == SPECIAL_PASSWORD
    assert psycopg.conninfo.conninfo_to_dict(conninfo)["password"] == SPECIAL_PASSWORD


def test_accepts_a_cloud_sql_socket_as_host():
    host = "/cloudsql/proyecto:region:instancia"

    assert connection_arguments(Settings(db_host=host))["host"] == host


def test_connections_are_configured_in_utc():
    engine = create_database_engine(Settings())
    received = {}

    @event.listens_for(engine, "do_connect")
    def stop_before_connecting(dialect, record, args, arguments):
        received.update(arguments)
        raise RuntimeError("Sin conexión real")

    with pytest.raises(RuntimeError, match="Sin conexión real"):
        engine.connect()

    assert received["options"] == "-c timezone=UTC"


def test_password_is_hidden_in_url_and_engine():
    settings = Settings(db_password="clave-visible")

    for value in (build_database_url(settings), create_database_engine(settings)):
        assert "clave-visible" not in str(value)
        assert "clave-visible" not in repr(value)


def test_creating_the_engine_does_not_connect():
    engine = create_database_engine(Settings())

    assert engine.pool.checkedin() == 0
    assert engine.pool.checkedout() == 0


@pytest.mark.parametrize(
    "values",
    [
        {"db_name": "soporte_dev"},
        {"db_name": "soporte_dev", "db_user": "soporte_test_app"},
        {"db_name": "soporte_test", "db_user": "soporte_app"},
        {"db_name": "postgres", "db_user": "postgres"},
    ],
)
def test_engines_refuse_any_other_database_or_user(values):
    engine = create_database_engine(Settings(**values))

    with pytest.raises(RuntimeError, match="no pueden conectarse"):
        engine.connect()


def test_development_environment_cannot_open_a_connection(monkeypatch):
    monkeypatch.setenv("DB_NAME", "soporte_dev")
    monkeypatch.setenv("DB_USER", "soporte_app")
    engine = create_database_engine(Settings())

    with pytest.raises(RuntimeError, match="soporte_dev"):
        engine.connect()


@pytest.fixture
def silent_server():
    """Servidor falso que acepta la conexión, pero nunca responde."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield server.getsockname()[1]


def test_closed_port_fails_without_showing_the_password(caplog):
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    # Al salir del bloque, el puerto queda cerrado.
    caplog.set_level(logging.DEBUG)
    engine = create_database_engine(
        Settings(db_host="127.0.0.1", db_port=port, db_password="clave-visible")
    )

    with pytest.raises(OperationalError) as error:
        engine.connect()

    assert "clave-visible" not in str(error.value)
    assert "clave-visible" not in repr(error.value)
    assert "clave-visible" not in caplog.text


def test_silent_server_fails_after_the_timeout(monkeypatch, silent_server):
    # Dos segundos es el mínimo que admite psycopg.
    monkeypatch.setattr(db_session, "CONNECT_TIMEOUT", 2)
    engine = create_database_engine(
        Settings(db_host="127.0.0.1", db_port=silent_server)
    )
    start = time.monotonic()

    with pytest.raises(OperationalError):
        engine.connect()

    assert time.monotonic() - start < 5
