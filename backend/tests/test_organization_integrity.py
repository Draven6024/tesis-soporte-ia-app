"""PostgreSQL aplica las reglas de las organizaciones. Todos los datos son ficticios.

Los datos se insertan con SQL directo: así, si algo se rechaza, lo rechaza la base y
no Python. De cada rechazo se comprueban el código de error y la regla incumplida.

Que un cliente tenga al menos un RUC, y un RUC una dirección, NO lo garantiza la base:
será tarea del backend.
"""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.models import ClienteEmpresarial, DireccionRuc, EmpresaProveedora, Ruc

# Códigos de error de PostgreSQL (SQLSTATE).
NOT_NULL = "23502"
FOREIGN_KEY = "23503"
UNIQUE = "23505"
CHECK = "23514"
RESTRICT = "23001"
TOO_LONG = "22001"
GENERATED_ALWAYS = "428C9"

RUC_A = "20000000001"
RUC_B = "20000000002"
RUC_X = "20999999999"
MISSING_ID = 999_999_999

# Valores válidos de cada tabla, sin sus claves foráneas.
VALID = {
    "empresa_proveedora": {
        "razon_social": "Soporte Ficticio S.A.C.",
        "ruc": RUC_A,
        "correo": "contacto@proveedora.example",
        "telefono": None,
        "direccion": "Av. Inventada 100",
    },
    "cliente_empresarial": {
        "nombre": "Bodega Sol",
        "correo": "contacto@bodega.example",
        "telefono": None,
    },
    "ruc": {"numero_ruc": RUC_X, "razon_social": "Bodega Sol E.I.R.L."},
    "direccion_ruc": {"direccion": "Jr. Imaginario 200"},
}


def insert(connection, table, **changes):
    """Inserta una fila válida, con los cambios indicados, y devuelve su id."""
    values = VALID[table] | changes
    columns = ", ".join(values)
    parameters = ", ".join(f":{column}" for column in values)
    query = f"INSERT INTO {table} ({columns}) VALUES ({parameters}) RETURNING id"
    return connection.scalar(text(query), values)


@contextmanager
def rejected(connection, code, constraint=None, column=None):
    """Exige que PostgreSQL rechace la operación por el motivo indicado."""
    with pytest.raises(DBAPIError) as caught, connection.begin_nested():
        yield

    error = caught.value.orig
    assert error.sqlstate == code
    assert error.diag.constraint_name == constraint
    assert error.diag.column_name == column


@pytest.fixture
def parents(connection):
    """Una fila válida en cada tabla y las claves foráneas para añadir otra."""
    provider = insert(connection, "empresa_proveedora")
    client = insert(connection, "cliente_empresarial", empresa_proveedora_id=provider)
    owner = {"empresa_proveedora_id": provider, "cliente_empresarial_id": client}
    ruc = insert(connection, "ruc", **owner)
    insert(connection, "direccion_ruc", ruc_id=ruc)
    return {
        "empresa_proveedora": {},
        "cliente_empresarial": {"empresa_proveedora_id": provider},
        "ruc": owner,
        "direccion_ruc": {"ruc_id": ruc},
    }


@pytest.fixture
def client(parents):
    """Claves del cliente ya registrado, que tiene el RUC_X."""
    return parents["ruc"]


@pytest.fixture
def other_provider(connection):
    return insert(connection, "empresa_proveedora", ruc=RUC_B)


# --- Registros válidos ---


def test_one_to_many_relationships(connection, parents, client):
    provider = client["empresa_proveedora_id"]
    insert(
        connection,
        "cliente_empresarial",
        empresa_proveedora_id=provider,
        nombre="Ferretería Luna",
    )
    # La razón social puede repetirse entre los RUC de un cliente.
    insert(connection, "ruc", **client, numero_ruc=RUC_B)
    insert(connection, "ruc", **client, numero_ruc=RUC_A, razon_social="Otra S.A.C.")
    insert(connection, "direccion_ruc", **parents["direccion_ruc"], direccion="Otra 3")

    def count(table, column, value):
        query = f"SELECT count(*) FROM {table} WHERE {column} = :value"
        return connection.scalar(text(query), {"value": value})

    ruc = parents["direccion_ruc"]["ruc_id"]
    client_id = client["cliente_empresarial_id"]
    assert count("cliente_empresarial", "empresa_proveedora_id", provider) == 2
    assert count("ruc", "cliente_empresarial_id", client_id) == 3
    assert count("direccion_ruc", "ruc_id", ruc) == 2


@pytest.mark.parametrize("table", VALID)
def test_postgresql_assigns_id_state_and_date(connection, parents, table):
    query = f"SELECT id, estado, fecha_registro FROM {table}"
    row = connection.execute(text(query)).one()

    assert row.id > 0
    assert row.estado is True
    assert row.fecha_registro.utcoffset() == timedelta(0)
    assert abs(datetime.now(UTC) - row.fecha_registro) < timedelta(minutes=1)


def test_ids_are_different_and_cannot_be_chosen(connection, other_provider):
    assert insert(connection, "empresa_proveedora") != other_provider

    with rejected(connection, GENERATED_ALWAYS):
        insert(connection, "empresa_proveedora", id=1, ruc=RUC_X)


def test_dates_keep_the_instant_of_other_time_zones(connection):
    # Las 10:00 en Lima son las 15:00 en UTC.
    query = text("SELECT CAST('2026-12-25 10:00-05' AS timestamptz)")

    assert connection.scalar(query).isoformat() == "2026-12-25T15:00:00+00:00"


# --- Unicidad ---


def test_provider_ruc_is_unique(connection, parents):
    with rejected(connection, UNIQUE, "uq_empresa_proveedora_ruc"):
        insert(connection, "empresa_proveedora", razon_social="Otra S.A.C.")


def test_providers_can_share_their_legal_name(connection, parents):
    assert insert(connection, "empresa_proveedora", ruc=RUC_B)


def test_ruc_cannot_repeat_within_a_provider(connection, client):
    provider = client["empresa_proveedora_id"]
    other_client = insert(
        connection,
        "cliente_empresarial",
        empresa_proveedora_id=provider,
        nombre="Ferretería Luna",
    )

    for client_id in (client["cliente_empresarial_id"], other_client):
        with rejected(connection, UNIQUE, "uq_ruc_empresa_proveedora_id_numero_ruc"):
            insert(
                connection,
                "ruc",
                empresa_proveedora_id=provider,
                cliente_empresarial_id=client_id,
            )


def test_other_provider_can_repeat_client_name_and_ruc(
    connection, client, other_provider
):
    other_client = insert(
        connection, "cliente_empresarial", empresa_proveedora_id=other_provider
    )

    assert insert(
        connection,
        "ruc",
        empresa_proveedora_id=other_provider,
        cliente_empresarial_id=other_client,
    )


def test_a_provider_can_be_client_of_another(connection, client):
    # RUC_A ya es el RUC propio de la proveedora; las dos tablas son independientes.
    assert insert(connection, "ruc", **client, numero_ruc=RUC_A)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Bodega Luna", "Bodega Luna"),
        ("Bodega Luna", "BODEGA LUNA"),
        ("Bodega Ñandú", "BODEGA ÑANDÚ"),
        ("áéíóúüñ", "ÁÉÍÓÚÜÑ"),
    ],
)
def test_client_name_is_unique_within_a_provider(connection, parents, first, second):
    owner = parents["cliente_empresarial"]
    insert(connection, "cliente_empresarial", **owner, nombre=first)

    with rejected(
        connection, UNIQUE, "uq_cliente_empresarial_empresa_proveedora_id_nombre"
    ):
        insert(connection, "cliente_empresarial", **owner, nombre=second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Bodega Luna", "Bodega Luna 2"),
        # Una tilde o una ñ distinguen dos nombres: solo se ignoran las mayúsculas.
        ("Peña", "PENA"),
        ("Ferretería", "FERRETERIA"),
    ],
)
def test_different_client_names_are_allowed(connection, parents, first, second):
    owner = parents["cliente_empresarial"]
    insert(connection, "cliente_empresarial", **owner, nombre=first)

    assert insert(connection, "cliente_empresarial", **owner, nombre=second)


NAME_INDEX = "uq_cliente_empresarial_empresa_proveedora_id_nombre"


def copy_with_c_collation(connection, index_definition):
    """Copia temporal de la tabla cuyo nombre usa la colación C, con ese índice.

    El usuario de pruebas no puede crear bases de datos. Una columna sin colación
    propia usa la de su base, así que esta equivale a la de una base creada con C.
    """
    connection.execute(text("DROP TABLE IF EXISTS pg_temp.copia"))
    connection.execute(
        text(
            "CREATE TEMP TABLE copia"
            ' (empresa_proveedora_id bigint, nombre varchar(255) COLLATE "C")'
        )
    )
    connection.execute(
        text(
            index_definition.replace(
                "public.cliente_empresarial", "pg_temp.copia"
            ).replace(NAME_INDEX, "uq_copia")
        )
    )


def insert_copy(connection, name):
    query = text("INSERT INTO pg_temp.copia VALUES (1, :name)")
    connection.execute(query, {"name": name})


def test_client_name_does_not_depend_on_the_database_collation(connection):
    query = text("SELECT indexdef FROM pg_indexes WHERE indexname = :name")
    definition = connection.scalar(query, {"name": NAME_INDEX})
    assert "COLLATE pg_c_utf8" in definition

    # Control: sin la colación fija, una base con C admitiría el nombre repetido.
    copy_with_c_collation(connection, definition.replace(" COLLATE pg_c_utf8", ""))
    insert_copy(connection, "Bodega Ñandú")
    insert_copy(connection, "BODEGA ÑANDÚ")

    # Con la definición real del índice, lo rechaza.
    copy_with_c_collation(connection, definition)
    insert_copy(connection, "Bodega Ñandú")
    with rejected(connection, UNIQUE, "uq_copia"):
        insert_copy(connection, "BODEGA ÑANDÚ")


# --- Valores no válidos ---


@pytest.mark.parametrize(
    ("table", "column"), [("empresa_proveedora", "ruc"), ("ruc", "numero_ruc")]
)
@pytest.mark.parametrize(
    ("value", "code"),
    [
        ("2000000000", CHECK),
        ("", CHECK),
        ("2000000000A", CHECK),
        ("20000 00001", CHECK),
        ("2000000001 ", CHECK),
        ("2000000001\n", CHECK),
        ("200000000011", TOO_LONG),
    ],
    ids=["10 dígitos", "vacío", "letra", "espacio", "final", "salto", "12 dígitos"],
)
def test_ruc_must_have_eleven_digits(connection, parents, table, column, value, code):
    constraint = f"ck_{table}_{column}_formato" if code == CHECK else None

    with rejected(connection, code, constraint):
        insert(connection, table, **parents[table] | {column: value})


REQUIRED = [
    ("empresa_proveedora", "razon_social"),
    ("empresa_proveedora", "ruc"),
    ("empresa_proveedora", "correo"),
    ("empresa_proveedora", "direccion"),
    ("cliente_empresarial", "empresa_proveedora_id"),
    ("cliente_empresarial", "nombre"),
    ("cliente_empresarial", "correo"),
    ("ruc", "empresa_proveedora_id"),
    ("ruc", "cliente_empresarial_id"),
    ("ruc", "numero_ruc"),
    ("ruc", "razon_social"),
    ("direccion_ruc", "ruc_id"),
    ("direccion_ruc", "direccion"),
    *((table, column) for table in VALID for column in ("estado", "fecha_registro")),
]


@pytest.mark.parametrize(("table", "column"), REQUIRED)
def test_required_columns_reject_null(connection, parents, table, column):
    with rejected(connection, NOT_NULL, column=column):
        insert(connection, table, **parents[table] | {column: None})


# Columna de texto: longitud máxima.
TEXTS = [
    ("empresa_proveedora", "razon_social", 255),
    ("empresa_proveedora", "correo", 254),
    ("empresa_proveedora", "telefono", 20),
    ("empresa_proveedora", "direccion", 255),
    ("cliente_empresarial", "nombre", 255),
    ("cliente_empresarial", "correo", 254),
    ("cliente_empresarial", "telefono", 20),
    ("ruc", "razon_social", 255),
    ("direccion_ruc", "direccion", 255),
]
# Permiten insertar una segunda fila sin repetir un valor único.
DISTINCT = {
    "empresa_proveedora": {"ruc": RUC_B},
    "cliente_empresarial": {"nombre": "Ferretería Luna"},
    "ruc": {"numero_ruc": RUC_B},
    "direccion_ruc": {},
}


@pytest.mark.parametrize(("table", "column", "length"), TEXTS)
def test_texts_cannot_be_blank_or_too_long(connection, parents, table, column, length):
    values = parents[table] | DISTINCT[table]

    for blank in ("", "   "):
        with rejected(connection, CHECK, f"ck_{table}_{column}_no_vacio"):
            insert(connection, table, **values | {column: blank})

    with rejected(connection, TOO_LONG):
        insert(connection, table, **values | {column: "x" * (length + 1)})
    assert insert(connection, table, **values | {column: "x" * length})


# --- Relaciones entre tablas ---


@pytest.mark.parametrize(
    ("table", "column", "constraint"),
    [
        (
            "cliente_empresarial",
            "empresa_proveedora_id",
            "fk_cliente_empresarial_empresa_proveedora_id",
        ),
        (
            "ruc",
            "cliente_empresarial_id",
            "fk_ruc_empresa_proveedora_id_cliente_empresarial_id",
        ),
        ("direccion_ruc", "ruc_id", "fk_direccion_ruc_ruc_id"),
    ],
)
def test_parent_must_exist(connection, parents, table, column, constraint):
    values = parents[table] | DISTINCT[table] | {column: MISSING_ID}

    with rejected(connection, FOREIGN_KEY, constraint):
        insert(connection, table, **values)


def test_ruc_must_belong_to_the_provider_of_its_client(
    connection, client, other_provider
):
    # La proveedora y el cliente existen, pero el cliente es de otra proveedora.
    constraint = "fk_ruc_empresa_proveedora_id_cliente_empresarial_id"

    with rejected(connection, FOREIGN_KEY, constraint):
        insert(connection, "ruc", **client | {"empresa_proveedora_id": other_provider})

    with rejected(connection, FOREIGN_KEY, constraint):
        connection.execute(
            text("UPDATE cliente_empresarial SET empresa_proveedora_id = :id"),
            {"id": other_provider},
        )


@pytest.mark.parametrize(
    ("table", "constraint"),
    [
        ("empresa_proveedora", "fk_cliente_empresarial_empresa_proveedora_id"),
        ("cliente_empresarial", "fk_ruc_empresa_proveedora_id_cliente_empresarial_id"),
        ("ruc", "fk_direccion_ruc_ruc_id"),
    ],
)
def test_rows_with_dependents_cannot_be_deleted(connection, parents, table, constraint):
    with rejected(connection, RESTRICT, constraint):
        connection.execute(text(f"DELETE FROM {table}"))


def test_deactivating_keeps_the_row_and_its_dependents(connection, parents):
    connection.execute(text("UPDATE cliente_empresarial SET estado = false"))

    query = text(
        "SELECT c.estado, r.estado, d.estado FROM cliente_empresarial c"
        " JOIN ruc r ON r.cliente_empresarial_id = c.id"
        " JOIN direccion_ruc d ON d.ruc_id = r.id"
    )
    assert tuple(connection.execute(query).one()) == (False, True, True)


# --- Modelos de SQLAlchemy ---


def new_provider(**changes):
    return EmpresaProveedora(**VALID["empresa_proveedora"] | changes)


def new_client(provider, numero_ruc=RUC_X, direccion="Jr. Imaginario 200"):
    """Cliente con un RUC y una dirección, enlazados por sus relaciones."""
    return ClienteEmpresarial(
        **VALID["cliente_empresarial"],
        empresa_proveedora=provider,
        rucs=[
            Ruc(
                numero_ruc=numero_ruc,
                razon_social="Bodega Sol E.I.R.L.",
                direcciones=[DireccionRuc(direccion=direccion)],
            )
        ],
    )


def test_ruc_takes_its_provider_from_its_client(connection):
    with Session(connection) as session:
        session.add(new_provider(ruc=RUC_B))
        client = new_client(new_provider())
        session.add(client)
        ruc = client.rucs[0]
        assert ruc.empresa_proveedora_id is None

        session.flush()

        query = text(
            "SELECT p.ruc FROM ruc r"
            " JOIN empresa_proveedora p ON p.id = r.empresa_proveedora_id"
        )
        assert ruc.empresa_proveedora_id == client.empresa_proveedora_id
        assert session.scalar(query) == RUC_A


def test_each_provider_only_reaches_its_own_data(connection):
    with Session(connection) as session:
        providers = [new_provider(), new_provider(ruc=RUC_B)]
        session.add_all(new_client(provider) for provider in providers)
        session.flush()
        session.expire_all()

        for provider in providers:
            [client] = provider.clientes
            [ruc] = client.rucs
            [address] = ruc.direcciones
            assert ruc.empresa_proveedora_id == provider.id
            assert address.ruc.cliente_empresarial.empresa_proveedora is provider


def test_orm_does_not_detach_dependents_when_deleting(connection):
    with Session(connection) as session:
        client = new_client(new_provider())
        session.add(client)
        session.flush()

        session.delete(client)
        with pytest.raises(DBAPIError) as caught:
            session.flush()

    # Si SQLAlchemy desvinculara antes el RUC, el error sería NOT_NULL.
    assert caught.value.orig.sqlstate == RESTRICT


# --- Transacciones ---


@pytest.fixture
def saved_provider(migrated_engine, database_lock):
    """Proveedora guardada de verdad; se elimina al terminar, con lo que dependa."""
    with Session(migrated_engine) as session, session.begin():
        provider = new_provider()
        session.add(provider)
        session.flush()
        provider_id = provider.id

    yield provider_id

    if database_lock.lost:
        return
    with migrated_engine.begin() as connection:
        for table in ("direccion_ruc", "ruc", "cliente_empresarial"):
            connection.execute(text(f"DELETE FROM {table}"))
        connection.execute(
            text("DELETE FROM empresa_proveedora WHERE id = :id"), {"id": provider_id}
        )


def register_client(
    engine, provider_id, numero_ruc=RUC_X, direccion="Jr. Imaginario 200"
):
    """Alta en una sola transacción: cliente, después RUC y después dirección.

    Cada flush envía los datos a PostgreSQL sin confirmarlos.
    """
    with Session(engine) as session, session.begin():
        client = ClienteEmpresarial(
            **VALID["cliente_empresarial"], empresa_proveedora_id=provider_id
        )
        session.add(client)
        session.flush()

        ruc = Ruc(
            cliente_empresarial=client,
            numero_ruc=numero_ruc,
            razon_social="Bodega Sol E.I.R.L.",
        )
        session.add(ruc)
        session.flush()

        session.add(DireccionRuc(ruc=ruc, direccion=direccion))


def count_rows(engine):
    """Cuenta las filas desde otra conexión: solo ve lo confirmado."""
    with engine.connect() as connection:
        return [
            connection.scalar(text(f"SELECT count(*) FROM {table}")) for table in VALID
        ]


def test_complete_registration_is_saved(migrated_engine, saved_provider):
    register_client(migrated_engine, saved_provider)

    assert count_rows(migrated_engine) == [1, 1, 1, 1]


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"numero_ruc": "2000000000A"}, "ck_ruc_numero_ruc_formato"),
        ({"direccion": "   "}, "ck_direccion_ruc_direccion_no_vacio"),
    ],
    ids=["falla el RUC", "falla la dirección"],
)
def test_failed_registration_saves_nothing(
    migrated_engine, saved_provider, changes, constraint
):
    with pytest.raises(DBAPIError) as caught:
        register_client(migrated_engine, saved_provider, **changes)

    assert caught.value.orig.diag.constraint_name == constraint
    # Queda la proveedora, que ya existía, y nada del alta.
    assert count_rows(migrated_engine) == [1, 0, 0, 0]
