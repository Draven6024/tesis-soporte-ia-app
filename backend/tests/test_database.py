"""Pruebas de conexión, sesiones y permisos con la base de pruebas real."""

import logging
from datetime import timedelta

import httpx
import pytest
from db_checks import connection_error, is_wrong_password
from fastapi import Depends
from pydantic import SecretStr
from sqlalchemy import NullPool, create_engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from app.db.session import get_session
from app.main import create_app

CURRENT_TRANSACTION = text("SELECT pg_current_xact_id()::text")
TRANSACTION_STATUS = text("SELECT pg_xact_status(CAST(:id AS xid8))")


def test_select_one(database_engine):
    with database_engine.connect() as connection:
        assert connection.scalar(text("SELECT 1")) == 1


def test_connects_to_the_expected_server(database_engine):
    query = text(
        "SELECT current_database(), current_user,"
        " current_setting('server_version_num')::int / 10000"
    )

    with database_engine.connect() as connection:
        row = connection.execute(query).one()

    assert tuple(row) == ("soporte_test", "soporte_test_app", 18)


def test_connections_use_utc(database_engine):
    with database_engine.connect() as connection:
        assert connection.scalar(text("SHOW timezone")) == "UTC"
        assert connection.scalar(text("SELECT now()")).utcoffset() == timedelta(0)


def test_wrong_password_is_rejected_and_hidden(database_settings, caplog):
    caplog.set_level(logging.DEBUG)

    assert is_wrong_password(database_settings, SecretStr("clave-visible"))

    error = connection_error(database_settings, SecretStr("clave-visible"))
    assert "clave-visible" not in str(error)
    assert "clave-visible" not in repr(error)
    assert "clave-visible" not in caplog.text


@pytest.mark.parametrize(
    "change",
    [
        {"db_host": "127.0.0.1", "db_port": 1},
        {"db_name": "ficticia_test"},
        {"db_user": "usuario_ficticio"},
    ],
    ids=["servidor inaccesible", "base inexistente", "usuario inexistente"],
)
def test_other_failures_are_not_reported_as_wrong_password(database_settings, change):
    settings = database_settings.model_copy(update=change)

    password = SecretStr("clave-incorrecta")

    assert connection_error(settings, password) is not None
    assert not is_wrong_password(settings, password)


def test_correct_password_is_not_reported_as_wrong(database_settings):
    assert not is_wrong_password(database_settings, database_settings.db_password)


def test_query_values_are_hidden_in_errors(database_engine):
    with database_engine.connect() as connection:
        with pytest.raises(ProgrammingError) as error:
            connection.execute(text("SELECT no_existe, :v"), {"v": "dato-privado"})

    assert "dato-privado" not in str(error.value)


# --- Sesiones y transacciones ---
# PostgreSQL recuerda si una transacción se confirmó. Permite comprobarlo sin
# crear tablas.


def test_committed_transaction_is_saved(database_engine):
    with Session(database_engine) as session:
        transaction = session.scalar(CURRENT_TRANSACTION)
        session.commit()

    with database_engine.connect() as connection:
        status = connection.scalar(TRANSACTION_STATUS, {"id": transaction})
    assert status == "committed"


def test_closing_without_commit_discards_the_transaction(database_engine):
    with Session(database_engine) as session:
        transaction = session.scalar(CURRENT_TRANSACTION)

    with database_engine.connect() as connection:
        status = connection.scalar(TRANSACTION_STATUS, {"id": transaction})
    assert status == "aborted"


def test_connections_are_reused(database_engine):
    pids = set()
    for _ in range(20):
        with Session(database_engine) as session:
            pids.add(session.scalar(text("SELECT pg_backend_pid()")))

    assert len(pids) == 1
    assert database_engine.pool.checkedout() == 0


def test_recovers_from_a_lost_connection(database_engine):
    with database_engine.connect() as connection:
        lost = connection.scalar(text("SELECT pg_backend_pid()"))

    # Otro motor cierra esa conexión desde el servidor.
    other_engine = create_engine(database_engine.url, poolclass=NullPool)
    with other_engine.connect() as other:
        query = text("SELECT pg_terminate_backend(:pid, 5000)")
        assert other.scalar(query, {"pid": lost})

    with database_engine.connect() as connection:
        assert connection.scalar(text("SELECT pg_backend_pid()")) != lost


# --- Uso desde la API ---


@pytest.fixture
def api(database_settings):
    """Aplicación real con rutas que solo existen en esta prueba."""
    app = create_app(database_settings)
    app.state.transactions = []

    @app.get("/consulta")
    def query(session: Session = Depends(get_session)):
        app.state.transactions.append(session.scalar(CURRENT_TRANSACTION))
        return {"valor": session.scalar(text("SELECT 1"))}

    @app.get("/fallo")
    def failure(session: Session = Depends(get_session)):
        app.state.transactions.append(session.scalar(CURRENT_TRANSACTION))
        raise RuntimeError("fallo provocado")

    yield app
    app.state.engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize(("path", "status"), [("/consulta", 200), ("/fallo", 500)])
async def test_request_releases_its_connection(api, path, status):
    transport = httpx.ASGITransport(app=api, raise_app_exceptions=False)

    # Más peticiones que conexiones tiene el grupo.
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(15):
            assert (await client.get(path)).status_code == status

    pool = api.state.engine.pool
    assert pool.checkedout() == 0
    assert pool.checkedin() == 1

    with api.state.engine.connect() as connection:
        for transaction in api.state.transactions:
            values = {"id": transaction}
            assert connection.scalar(TRANSACTION_STATUS, values) == "aborted"


@pytest.mark.anyio
async def test_stopping_the_api_closes_the_connections(api):
    async with api.router.lifespan_context(api):
        with api.state.engine.connect():
            pass
        assert api.state.engine.pool.checkedin() == 1

    assert api.state.engine.pool.checkedin() == 0


@pytest.mark.anyio
async def test_a_failure_also_closes_the_connections(api):
    with pytest.raises(RuntimeError, match="fallo provocado"):
        async with api.router.lifespan_context(api):
            with api.state.engine.connect():
                pass
            assert api.state.engine.pool.checkedin() == 1
            raise RuntimeError("fallo provocado")

    assert api.state.engine.pool.checkedin() == 0


# --- Permisos y aislamiento ---
# Se consultan en el catálogo, desde soporte_test: ninguna prueba intenta entrar
# en soporte_dev.


def test_users_have_no_administrator_privileges(database_engine):
    query = text(
        "SELECT rolname FROM pg_roles"
        " WHERE rolname IN ('soporte_app', 'soporte_test_app') AND NOT (rolsuper"
        " OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)"
        " ORDER BY rolname"
    )

    with database_engine.connect() as connection:
        assert connection.scalars(query).all() == ["soporte_app", "soporte_test_app"]


@pytest.mark.parametrize(
    ("user", "database", "allowed"),
    [
        ("soporte_app", "soporte_dev", True),
        ("soporte_app", "soporte_test", False),
        ("soporte_test_app", "soporte_test", True),
        ("soporte_test_app", "soporte_dev", False),
        ("soporte_test_app", "postgres", False),
        ("soporte_app", "postgres", False),
    ],
)
def test_each_user_can_only_connect_to_its_database(
    database_engine, user, database, allowed
):
    query = text("SELECT has_database_privilege(:user, :database, 'CONNECT')")

    with database_engine.connect() as connection:
        values = {"user": user, "database": database}
        assert connection.scalar(query, values) is allowed
