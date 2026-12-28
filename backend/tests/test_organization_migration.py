"""Ciclo completo de las migraciones, solo en la base de pruebas."""

import pytest
from alembic import command
from integrity_tools import delete_all_rows, insert
from migration_tools import alembic_config
from sqlalchemy import Engine, event, text

from app.db.base import Base

# En el orden en que se aplican, con las tablas que crea cada una.
MIGRATIONS = {
    "eb1c3daade37": {
        "empresa_proveedora",
        "cliente_empresarial",
        "ruc",
        "direccion_ruc",
    },
    "482660cb444d": {
        "usuario",
        "usuario_direccion",
        "historial_contrasena",
        "token_recuperacion",
        "sesion_usuario",
    },
    "6986b7ea07e2": {"permiso_rol", "registro_actividad"},
    "5d910ffb14e5": {
        "conversacion",
        "incidencia",
        "mensaje",
        "solicitud_atencion",
        "asignacion_incidencia",
        "derivacion_incidencia",
        "evento_incidencia",
        "notificacion",
        "evaluacion_incidencia",
        "evaluacion_tecnico",
    },
    "b27c41d09e6a": set(),
}
HEAD = list(MIGRATIONS)[-1]
CONTROL_TABLE = "alembic_version"
ORGANIZATIONS = MIGRATIONS["eb1c3daade37"]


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
    assert {name for name, kind in before if kind == "r"} == set().union(
        *MIGRATIONS.values()
    )
    assert current_revisions(migrated_engine) == [HEAD]
    # Una conexión propia de Alembic para retroceder y otra para avanzar.
    assert len(identities) >= 2
    assert set(identities) == {("soporte_test", "soporte_test_app")}


def full_structure(engine):
    """Columnas, reglas, índices y permisos de cada tabla."""
    in_public = "relnamespace = 'public'::regnamespace"
    return {
        "columnas": rows(
            engine,
            "SELECT attrelid::regclass::text, attnum, attname::text,"
            " format_type(atttypid, atttypmod), attnotnull, attidentity::text,"
            " pg_get_expr(adbin, adrelid) FROM pg_attribute"
            " JOIN pg_class ON pg_class.oid = attrelid"
            " LEFT JOIN pg_attrdef ON adrelid = attrelid AND adnum = attnum"
            f" WHERE {in_public} AND relkind = 'r' AND attnum > 0"
            " AND NOT attisdropped ORDER BY 1, 2",
        ),
        "reglas": rows(
            engine,
            "SELECT conrelid::regclass::text, conname::text, pg_get_constraintdef(oid)"
            " FROM pg_constraint WHERE connamespace = 'public'::regnamespace"
            " ORDER BY 1, 2",
        ),
        "índices": rows(
            engine,
            "SELECT indexname::text, indexdef FROM pg_indexes"
            " WHERE schemaname = 'public' ORDER BY 1",
        ),
        "permisos": rows(
            engine,
            f"SELECT relname::text, relacl::text FROM pg_class WHERE {in_public}"
            " ORDER BY 1",
        ),
        "permisos por columna": rows(
            engine,
            "SELECT attrelid::regclass::text, attname::text, attacl::text"
            " FROM pg_attribute JOIN pg_class ON pg_class.oid = attrelid"
            f" WHERE {in_public} AND attacl IS NOT NULL ORDER BY 1, 2",
        ),
    }


def test_each_migration_can_be_undone(migrated_engine, database_settings):
    config = alembic_config(database_settings)
    going_up, going_down = {}, {}

    try:
        command.downgrade(config, "base")
        for revision in MIGRATIONS:
            command.upgrade(config, revision)
            going_up[revision] = full_structure(migrated_engine)
        for revision in reversed(MIGRATIONS):
            command.downgrade(config, revision)
            going_down[revision] = full_structure(migrated_engine)
    finally:
        command.upgrade(config, "head")

    # Retroceder deja la base igual que antes de avanzar, en cada paso.
    assert going_down == going_up
    # Volver a avanzar da el mismo resultado.
    assert full_structure(migrated_engine) == going_up[HEAD]


def test_new_migrations_keep_existing_organizations(
    migrated_engine, database_settings, database_lock
):
    config = alembic_config(database_settings)
    query = (
        "SELECT r.numero_ruc, d.direccion FROM ruc r"
        " JOIN direccion_ruc d ON d.ruc_id = r.id"
    )

    try:
        command.downgrade(config, "eb1c3daade37")
        with migrated_engine.begin() as connection:
            provider = insert(connection, "empresa_proveedora")
            owner = {"empresa_proveedora_id": provider}
            client = insert(connection, "cliente_empresarial", **owner)
            ruc = insert(connection, "ruc", **owner, cliente_empresarial_id=client)
            insert(connection, "direccion_ruc", ruc_id=ruc)
        before = rows(migrated_engine, query)

        command.upgrade(config, "head")
        assert len(before) == 1 and rows(migrated_engine, query) == before

        command.downgrade(config, "eb1c3daade37")
        assert rows(migrated_engine, query) == before
    finally:
        command.upgrade(config, "head")
        if not database_lock.lost:
            delete_all_rows(migrated_engine)


def test_existing_client_accounts_receive_their_conversation(
    migrated_engine, database_settings, database_lock
):
    """También las inactivas. El personal de soporte no tiene."""
    config = alembic_config(database_settings)
    users = "SELECT id, rol, correo, estado FROM usuario ORDER BY id"

    try:
        command.downgrade(config, "6986b7ea07e2")
        with migrated_engine.begin() as connection:
            provider = insert(connection, "empresa_proveedora")
            staff = {"empresa_proveedora_id": provider}
            clients = [
                insert(connection, "cliente_empresarial", nombre=name, **staff)
                for name in ("Sol", "Luna")
            ]
            for rol in ("ADMINISTRADOR_SOPORTE", "TECNICO"):
                insert(connection, "usuario", rol=rol, correo=f"{rol}@x.example", **staff)
            expected = [
                (
                    insert(
                        connection,
                        "usuario",
                        rol=rol,
                        correo=f"{rol}.{client}.{active}@x.example",
                        cliente_empresarial_id=client,
                        estado=active,
                    ),
                    client,
                )
                for client in clients
                for rol in ("JEFE_MYPE", "TRABAJADOR")
                for active in (True, False)
            ]
        before = rows(migrated_engine, users)

        command.upgrade(config, "head")
        found = rows(
            migrated_engine,
            "SELECT usuario_id, cliente_empresarial_id FROM conversacion ORDER BY 1",
        )
        assert [tuple(row) for row in found] == expected
        assert rows(migrated_engine, users) == before

        command.downgrade(config, "6986b7ea07e2")
        assert rows(migrated_engine, users) == before
    finally:
        command.upgrade(config, "head")
        if not database_lock.lost:
            delete_all_rows(migrated_engine)


def test_existing_providers_receive_the_new_permission_disabled(
    migrated_engine, database_settings, database_lock
):
    config = alembic_config(database_settings)
    every = (
        "SELECT empresa_proveedora_id, rol, permiso, habilitado FROM permiso_rol"
        " ORDER BY id"
    )

    try:
        command.downgrade(config, "5d910ffb14e5")
        with migrated_engine.begin() as connection:
            providers = [
                insert(connection, "empresa_proveedora", ruc=f"2000000000{n}")
                for n in (1, 2)
            ]
            for provider in providers:
                insert(connection, "permiso_rol", empresa_proveedora_id=provider)
        before = rows(migrated_engine, every)

        command.upgrade(config, "head")
        assert [tuple(row) for row in rows(migrated_engine, every)] == [
            *(tuple(row) for row in before),
            *(
                (provider, "TECNICO", "RUC_CORREGIR_CON_INCIDENCIAS", False)
                for provider in providers
            ),
        ]

        command.downgrade(config, "5d910ffb14e5")
        assert rows(migrated_engine, every) == before
    finally:
        command.upgrade(config, "head")
        if not database_lock.lost:
            delete_all_rows(migrated_engine)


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

    for table in ORGANIZATIONS:
        assert columns[table, "id"] == ("bigint", None, "ALWAYS")
        assert columns[table, "estado"] == ("boolean", "true", None)
        assert columns[table, "fecha_registro"] == (
            "timestamp with time zone",
            "now()",
            None,
        )
