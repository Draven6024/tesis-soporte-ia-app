"""Ciclo completo de la primera migración, solo en la base de pruebas."""

import pytest
from alembic import command
from migration_tools import alembic_config
from sqlalchemy import Engine, event, text

from app.db.base import Base

REVISION = "eb1c3daade37"
CONTROL_TABLE = "alembic_version"
TABLES = {"empresa_proveedora", "cliente_empresarial", "ruc", "direccion_ruc"}


def rows(engine, query):
    with engine.connect() as connection:
        return connection.execute(text(query)).all()


def functional_objects(engine):
    """Tablas, índices y secuencias, sin la tabla de control de Alembic."""
    query = (
        "SELECT relname, relkind::text FROM pg_class"
        " WHERE relnamespace = 'public'::regnamespace"
    )
    return {
        (name, kind)
        for name, kind in rows(engine, query)
        if not name.startswith(CONTROL_TABLE)
    }


def current_revisions(engine):
    return [row[0] for row in rows(engine, f"SELECT version_num FROM {CONTROL_TABLE}")]


@pytest.fixture
def identities():
    """Base y usuario, según el servidor, de cada conexión que se abra."""
    found = []

    def ask_the_server(dbapi_connection, record):
        query = "SELECT current_database(), current_user"
        found.append(dbapi_connection.execute(query).fetchone())
        dbapi_connection.rollback()

    event.listen(Engine, "connect", ask_the_server)
    yield found
    event.remove(Engine, "connect", ask_the_server)


def test_upgrade_downgrade_upgrade(migrated_engine, database_settings, identities):
    config = alembic_config(database_settings)
    before = functional_objects(migrated_engine)
    identities.clear()

    try:
        command.downgrade(config, "base")
        assert functional_objects(migrated_engine) == set()
        assert current_revisions(migrated_engine) == []
    finally:
        # Las demás pruebas necesitan las tablas, aunque esta falle.
        command.upgrade(config, "head")

    assert functional_objects(migrated_engine) == before
    assert {name for name, kind in before if kind == "r"} == TABLES
    assert current_revisions(migrated_engine) == [REVISION]
    # Una conexión propia de Alembic para retroceder y otra para avanzar.
    assert len(identities) >= 2
    assert set(identities) == {("soporte_test", "soporte_test_app")}


def test_models_match_the_migrated_schema(migrated_engine, database_settings):
    # Falla si Alembic encuentra algo que migrar.
    command.check(alembic_config(database_settings))


def test_constraints_exist_with_the_names_of_the_models(migrated_engine):
    # "alembic check" no compara las reglas CHECK ni los valores iniciales.
    query = (
        "SELECT conrelid::regclass::text, conname FROM pg_constraint"
        " WHERE connamespace = 'public'::regnamespace AND contype <> 'n'"
    )
    existing = {
        (table, name)
        for table, name in rows(migrated_engine, query)
        if table != CONTROL_TABLE
    }

    assert existing == {
        (table.name, constraint.name)
        for table in Base.metadata.tables.values()
        for constraint in table.constraints
    }


def test_column_types_and_defaults(migrated_engine):
    query = (
        "SELECT table_name, column_name, data_type, column_default, identity_generation"
        " FROM information_schema.columns WHERE table_schema = 'public'"
    )
    columns = {(row[0], row[1]): tuple(row[2:]) for row in rows(migrated_engine, query)}

    for table in TABLES:
        assert columns[table, "id"] == ("bigint", None, "ALWAYS")
        assert columns[table, "estado"] == ("boolean", "true", None)
        assert columns[table, "fecha_registro"] == (
            "timestamp with time zone",
            "now()",
            None,
        )
