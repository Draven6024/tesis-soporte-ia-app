"""PostgreSQL aplica las reglas de los usuarios y de sus direcciones.

Que todo trabajador activo tenga una dirección principal activa NO lo garantiza la
base: será tarea del backend.
"""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from integrity_tools import (
    CHECK,
    FAKE_HASH,
    FOREIGN_KEY,
    NOT_NULL,
    RESTRICT,
    RUC_A,
    RUC_B,
    TOO_LONG,
    UNIQUE,
    delete_all_rows,
    insert,
    rejected,
)
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import DireccionRuc, Rol, Usuario, UsuarioDireccion

STAFF = {"ADMINISTRADOR_SOPORTE", "TECNICO"}
NO_LOGIN = {"correo": None, "nombre_usuario": None}
EMAIL = {"correo": "persona@correo.example", "nombre_usuario": None}
USERNAME = {"correo": None, "nombre_usuario": "TRAB-X8K92"}
BOTH = {"correo": "persona@correo.example", "nombre_usuario": "TRAB-X8K92"}


def create_client(connection, provider, name, number):
    """Cliente con un RUC y dos direcciones."""
    client = insert(
        connection, "cliente_empresarial", empresa_proveedora_id=provider, nombre=name
    )
    ruc = insert(
        connection,
        "ruc",
        empresa_proveedora_id=provider,
        cliente_empresarial_id=client,
        numero_ruc=number,
    )
    addresses = [insert(connection, "direccion_ruc", ruc_id=ruc) for _ in range(2)]
    return {"client": client, "ruc": ruc, "addresses": addresses}


def create_data(connection):
    """Una proveedora con dos clientes, y una trabajadora del primero."""
    provider = insert(connection, "empresa_proveedora")
    sol = create_client(connection, provider, "Bodega Sol", RUC_A)
    luna = create_client(connection, provider, "Ferretería Luna", RUC_B)
    ana = insert(connection, "usuario", cliente_empresarial_id=sol["client"])
    return {"provider": provider, "sol": sol, "luna": luna, "ana": ana}


@pytest.fixture
def data(connection):
    return create_data(connection)


def owner(data, rol):
    """Organización que corresponde al rol."""
    if rol in STAFF:
        return {"empresa_proveedora_id": data["provider"]}
    return {"cliente_empresarial_id": data["sol"]["client"]}


def assignment(user, organization, address=0, **changes):
    """Valores para asignar a un usuario una dirección de un cliente."""
    return {
        "usuario_id": user,
        "cliente_empresarial_id": organization["client"],
        "ruc_id": organization["ruc"],
        "direccion_ruc_id": organization["addresses"][address],
    } | changes


# --- Rol, organización e identificadores ---


@pytest.mark.parametrize("rol", Rol)
def test_each_role_belongs_to_its_kind_of_organization(connection, data, rol):
    provider = {"empresa_proveedora_id": data["provider"]}
    client = {"cliente_empresarial_id": data["sol"]["client"]}
    right, wrong = (provider, client) if rol in STAFF else (client, provider)
    user = {"rol": rol} | EMAIL

    for organization in (wrong, provider | client, {}):
        with rejected(connection, CHECK, "ck_usuario_rol_organizacion"):
            insert(connection, "usuario", **user, **organization)
    assert insert(connection, "usuario", **user, **right)


@pytest.mark.parametrize("rol", ["ADMINISTRADOR_GLOBAL", "tecnico", ""])
def test_other_roles_are_rejected(connection, data, rol):
    # Con un cliente y un correo cumple las demás reglas: solo puede fallar la del rol.
    user = owner(data, "JEFE_MYPE") | EMAIL
    with rejected(connection, CHECK, "ck_usuario_rol_valido"):
        insert(connection, "usuario", rol=rol, **user)
    assert insert(connection, "usuario", rol="JEFE_MYPE", **user)


@pytest.mark.parametrize(
    ("rol", "allowed", "forbidden"),
    [
        ("ADMINISTRADOR_SOPORTE", [EMAIL], [NO_LOGIN, USERNAME, BOTH]),
        ("JEFE_MYPE", [EMAIL], [NO_LOGIN, USERNAME, BOTH]),
        ("TECNICO", [EMAIL, BOTH], [NO_LOGIN, USERNAME]),
        ("TRABAJADOR", [EMAIL, USERNAME, BOTH], [NO_LOGIN]),
    ],
)
def test_login_identifiers_of_each_role(connection, data, rol, allowed, forbidden):
    user = {"rol": rol} | owner(data, rol)

    for identifiers in forbidden:
        with rejected(connection, CHECK, "ck_usuario_identificadores"):
            insert(connection, "usuario", **user | identifiers)
    for identifiers in allowed:
        with connection.begin_nested() as savepoint:
            assert insert(connection, "usuario", **user | identifiers)
            savepoint.rollback()


@pytest.mark.parametrize(
    "value", ["abc", "a" * 50, "TRAB-X8K92", "ana.maria_01", "123", "..."]
)
def test_valid_usernames(connection, data, value):
    user = owner(data, "TRABAJADOR") | {"correo": None, "nombre_usuario": value}

    assert insert(connection, "usuario", **user)


@pytest.mark.parametrize(
    "value",
    ["ab", "", "ana maria", "ana@correo", "peña", "josé", "ＡＢＣ", "ana\n", "ana+1"],
)
def test_invalid_usernames(connection, data, value):
    user = owner(data, "TRABAJADOR") | {"nombre_usuario": value, "correo": None}

    with rejected(connection, CHECK, "ck_usuario_nombre_usuario_formato"):
        insert(connection, "usuario", **user)


def test_username_has_a_maximum_length(connection, data):
    user = owner(data, "TRABAJADOR") | {"nombre_usuario": "a" * 51, "correo": None}

    with rejected(connection, TOO_LONG):
        insert(connection, "usuario", **user)


@pytest.mark.parametrize(
    "value", ["", "ana", "ana@", "@correo.example", "a@b@c", "a b@c.example", "a@b\n"]
)
def test_invalid_emails(connection, data, value):
    # Todo correo lleva @, y ningún nombre de usuario: así nunca pueden coincidir.
    with rejected(connection, CHECK, "ck_usuario_correo_formato"):
        insert(connection, "usuario", **owner(data, "TRABAJADOR"), correo=value)


@pytest.mark.parametrize(
    ("column", "first", "second"),
    [
        ("correo", "luis@correo.example", "LUIS@Correo.Example"),
        ("correo", "ñandú@correo.example", "ÑANDÚ@correo.example"),
        ("nombre_usuario", "TRAB-X8K92", "trab-x8k92"),
    ],
)
def test_identifiers_are_unique_everywhere(connection, data, column, first, second):
    # La segunda cuenta es de otra organización: la unicidad es de todo el sistema.
    user = owner(data, "TRABAJADOR") | EMAIL | {column: first}
    insert(connection, "usuario", **user)
    other = {"rol": "TECNICO", "correo": "otro@correo.example", column: second}

    with rejected(connection, UNIQUE, f"uq_usuario_{column}"):
        insert(connection, "usuario", **owner(data, "TECNICO"), **other)


def test_real_names_keep_accents(connection, data):
    query = text("SELECT nombres, apellidos FROM usuario WHERE id = :id")

    row = connection.execute(query, {"id": data["ana"]}).one()
    assert tuple(row) == ("Ana María", "Peña Ñahui")


@pytest.mark.parametrize("column", ["rol", "nombres", "apellidos", "contrasena_hash"])
def test_required_columns(connection, data, column):
    user = owner(data, "TRABAJADOR") | EMAIL | {column: None}

    with rejected(connection, NOT_NULL, column=column):
        insert(connection, "usuario", **user)


@pytest.mark.parametrize("column", ["nombres", "apellidos", "telefono"])
def test_texts_cannot_be_blank(connection, data, column):
    with rejected(connection, CHECK, f"ck_usuario_{column}_no_vacio"):
        insert(connection, "usuario", **owner(data, "TRABAJADOR"), **{column: "  "})


@pytest.mark.parametrize(
    "value",
    ["Ficticia-2026", "", "$argon2id$Ficticia-2026", FAKE_HASH.replace("2id", "2i")],
)
def test_unhashed_passwords_are_rejected(connection, data, value):
    user = owner(data, "TRABAJADOR") | EMAIL | {"contrasena_hash": value}

    with rejected(connection, CHECK, "ck_usuario_contrasena_hash_argon2id"):
        insert(connection, "usuario", **user)


def test_a_real_hash_is_accepted(connection, data):
    from app.core.passwords import generate_temporary_password, hash_password

    password_hash = hash_password(generate_temporary_password())
    user = owner(data, "TRABAJADOR") | EMAIL | {"contrasena_hash": password_hash}

    assert insert(connection, "usuario", **user)


def test_initial_values(connection, data):
    query = text("SELECT * FROM usuario WHERE id = :id")
    row = connection.execute(query, {"id": data["ana"]}).one()

    assert row.estado is True
    assert row.debe_cambiar_contrasena is False
    assert row.intentos_fallidos == 0
    assert row.bloqueado_hasta is None and row.ultimo_acceso is None

    with rejected(connection, CHECK, "ck_usuario_intentos_fallidos_positivo"):
        connection.execute(text("UPDATE usuario SET intentos_fallidos = -1"))


# --- Direcciones asignadas ---


def test_one_main_address_and_several_additional(connection, data):
    ana, sol = data["ana"], data["sol"]
    third = insert(connection, "direccion_ruc", ruc_id=sol["ruc"])
    insert(connection, "usuario_direccion", **assignment(ana, sol))
    for address in (sol["addresses"][1], third):
        extra = {"es_principal": False, "direccion_ruc_id": address}
        insert(connection, "usuario_direccion", **assignment(ana, sol, **extra))

    query = text("SELECT count(*) FROM usuario_direccion WHERE usuario_id = :id")
    assert connection.scalar(query, {"id": ana}) == 3


def test_two_main_addresses_are_rejected(connection, data):
    ana, sol = data["ana"], data["sol"]
    insert(connection, "usuario_direccion", **assignment(ana, sol))
    extra = insert(
        connection, "usuario_direccion", **assignment(ana, sol, 1, es_principal=False)
    )

    with rejected(connection, UNIQUE, "uq_usuario_direccion_principal"):
        connection.execute(
            text("UPDATE usuario_direccion SET es_principal = true WHERE id = :id"),
            {"id": extra},
        )
    connection.execute(text("DELETE FROM usuario_direccion WHERE NOT es_principal"))
    with rejected(connection, UNIQUE, "uq_usuario_direccion_principal"):
        insert(connection, "usuario_direccion", **assignment(ana, sol, 1))


def test_two_users_can_share_their_main_address(connection, data):
    sol = data["sol"]
    luis = insert(connection, "usuario", **owner(data, "TRABAJADOR"), **EMAIL)

    for user in (data["ana"], luis):
        assert insert(connection, "usuario_direccion", **assignment(user, sol))


def test_same_address_cannot_be_assigned_twice_at_once(connection, data):
    values = assignment(data["ana"], data["sol"])
    insert(connection, "usuario_direccion", **values)

    with rejected(connection, UNIQUE, "uq_usuario_direccion_vigente"):
        insert(connection, "usuario_direccion", **values, es_principal=False)


def test_reassigning_keeps_the_history(connection, data):
    ana, sol = data["ana"], data["sol"]
    close = text(
        "UPDATE usuario_direccion SET fecha_fin = clock_timestamp()"
        " WHERE usuario_id = :id AND fecha_fin IS NULL"
    )
    # De la primera dirección a la segunda, y de vuelta a la primera.
    for address in (0, 1, 0):
        connection.execute(close, {"id": ana})
        insert(connection, "usuario_direccion", **assignment(ana, sol, address))

    query = text(
        "SELECT direccion_ruc_id, fecha_fin IS NULL FROM usuario_direccion ORDER BY id"
    )
    first, second = sol["addresses"]
    assert [tuple(row) for row in connection.execute(query)] == [
        (first, False),
        (second, False),
        (first, True),
    ]


def test_an_assignment_cannot_end_before_it_starts(connection, data):
    insert(connection, "usuario_direccion", **assignment(data["ana"], data["sol"]))

    with rejected(connection, CHECK, "ck_usuario_direccion_fechas"):
        connection.execute(
            text(
                "UPDATE usuario_direccion"
                " SET fecha_fin = fecha_asignacion - interval '1 second'"
            )
        )


# --- Misma empresa cliente ---

USER_KEY = "fk_usuario_direccion_usuario_id_cliente_empresarial_id"
RUC_KEY = "fk_usuario_direccion_ruc_id_cliente_empresarial_id"
ADDRESS_KEY = "fk_usuario_direccion_direccion_ruc_id_ruc_id"


@pytest.mark.parametrize(
    ("fields", "constraint"),
    [
        # Cada caso declara de "Ferretería Luna" una parte distinta de la cadena.
        (["client", "ruc", "address"], USER_KEY),
        (["ruc", "address"], RUC_KEY),
        (["address"], ADDRESS_KEY),
    ],
    ids=["todo de otro cliente", "RUC de otro cliente", "dirección de otro RUC"],
)
def test_addresses_of_another_client_are_rejected(connection, data, fields, constraint):
    luna = data["luna"]
    other = {
        "client": {"cliente_empresarial_id": luna["client"]},
        "ruc": {"ruc_id": luna["ruc"]},
        "address": {"direccion_ruc_id": luna["addresses"][0]},
    }
    values = assignment(data["ana"], data["sol"])
    for field in fields:
        values |= other[field]

    with rejected(connection, FOREIGN_KEY, constraint):
        insert(connection, "usuario_direccion", **values)


def test_addresses_of_another_ruc_of_the_same_client_are_allowed(connection, data):
    sol = data["sol"]
    ruc = insert(
        connection,
        "ruc",
        empresa_proveedora_id=data["provider"],
        cliente_empresarial_id=sol["client"],
        numero_ruc="20111111111",
    )
    address = insert(connection, "direccion_ruc", ruc_id=ruc)
    values = assignment(data["ana"], sol, ruc_id=ruc, direccion_ruc_id=address)

    assert insert(connection, "usuario_direccion", **values)


def test_support_staff_cannot_have_addresses(connection, data):
    technician = insert(
        connection, "usuario", rol="TECNICO", **EMAIL, **owner(data, "TECNICO")
    )
    values = assignment(technician, data["sol"])

    with rejected(connection, FOREIGN_KEY, USER_KEY):
        insert(connection, "usuario_direccion", **values)
    with rejected(connection, NOT_NULL, column="cliente_empresarial_id"):
        insert(
            connection, "usuario_direccion", **values | {"cliente_empresarial_id": None}
        )


def test_a_manager_may_have_addresses_or_none(connection, data):
    manager = insert(
        connection, "usuario", rol="JEFE_MYPE", **EMAIL, **owner(data, "JEFE_MYPE")
    )

    assert insert(connection, "usuario_direccion", **assignment(manager, data["sol"]))


def test_a_user_with_addresses_cannot_move_to_another_client(connection, data):
    insert(connection, "usuario_direccion", **assignment(data["ana"], data["sol"]))
    move = text("UPDATE usuario SET cliente_empresarial_id = :client WHERE id = :id")

    with rejected(connection, FOREIGN_KEY, USER_KEY):
        connection.execute(move, {"client": data["luna"]["client"], "id": data["ana"]})


@pytest.mark.parametrize(
    ("table", "key", "constraint"),
    [
        ("direccion_ruc", "address", ADDRESS_KEY),
        ("usuario", "ana", USER_KEY),
    ],
)
def test_rows_in_use_cannot_be_deleted(connection, data, table, key, constraint):
    sol = data["sol"]
    insert(connection, "usuario_direccion", **assignment(data["ana"], sol))
    row = {"address": sol["addresses"][0], "ana": data["ana"]}[key]

    with rejected(connection, RESTRICT, constraint):
        connection.execute(text(f"DELETE FROM {table} WHERE id = :id"), {"id": row})


def test_deactivating_a_ruc_keeps_addresses_and_assignments(connection, data):
    insert(connection, "usuario_direccion", **assignment(data["ana"], data["sol"]))
    addresses = {"first": data["sol"]["addresses"][1], "ruc": data["sol"]["ruc"]}
    # Una dirección ya estaba inactiva antes de desactivar el RUC.
    connection.execute(
        text("UPDATE direccion_ruc SET estado = false WHERE id = :first"), addresses
    )
    usable = text(
        "SELECT count(*) FROM direccion_ruc d JOIN ruc r ON r.id = d.ruc_id"
        " WHERE r.id = :ruc AND d.estado AND r.estado"
    )
    counts = []
    for active in (True, False, True):
        connection.execute(
            text("UPDATE ruc SET estado = :active WHERE id = :ruc"),
            {"active": active, **addresses},
        )
        counts.append(connection.scalar(usable, addresses))

    # Al reactivarlo vuelve solo la que estaba activa.
    assert counts == [1, 0, 1]
    query = text("SELECT count(*) FROM usuario_direccion WHERE fecha_fin IS NULL")
    assert connection.scalar(query) == 1


# --- Modelos de SQLAlchemy ---


def test_the_model_fills_in_the_technical_columns(connection, data):
    with Session(connection) as session:
        address = session.get(DireccionRuc, data["sol"]["addresses"][0])
        user = session.get(Usuario, data["ana"])
        user.direcciones.append(
            UsuarioDireccion(direccion_ruc=address, es_principal=True)
        )
        session.flush()

        [saved] = user.direcciones
        assert saved.cliente_empresarial_id == data["sol"]["client"]
        assert saved.ruc_id == data["sol"]["ruc"]


def test_the_model_cannot_assign_addresses_of_another_client(connection, data):
    with Session(connection) as session:
        address = session.get(DireccionRuc, data["luna"]["addresses"][0])
        user = session.get(Usuario, data["ana"])
        user.direcciones.append(
            UsuarioDireccion(direccion_ruc=address, es_principal=True)
        )
        with pytest.raises(IntegrityError) as caught:
            session.flush()

    assert caught.value.orig.diag.constraint_name == RUC_KEY


# --- Operaciones simultáneas ---


@pytest.fixture
def saved_data(migrated_engine, database_lock):
    """Datos guardados de verdad, para usarlos desde dos conexiones."""
    with migrated_engine.begin() as connection:
        data = create_data(connection)
    yield data
    if not database_lock.lost:
        delete_all_rows(migrated_engine)


def test_two_simultaneous_main_addresses(migrated_engine, saved_data):
    ana, sol = saved_data["ana"], saved_data["sol"]

    def assign_second():
        with migrated_engine.begin() as other:
            other.execute(text("SET LOCAL lock_timeout = '10s'"))
            other.execute(text("SET LOCAL application_name = 'segunda_asignacion'"))
            insert(other, "usuario_direccion", **assignment(ana, sol, 1))

    waiting = text(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
        " AND application_name = 'segunda_asignacion'"
    )
    with ThreadPoolExecutor(1) as executor, migrated_engine.connect() as first:
        insert(first, "usuario_direccion", **assignment(ana, sol, 0))
        second = executor.submit(assign_second)

        # La segunda espera a saber si la primera se confirma.
        deadline = time.monotonic() + 8
        with migrated_engine.connect() as monitor:
            while not monitor.scalar(waiting):
                monitor.rollback()
                assert time.monotonic() < deadline, "La segunda no llegó a esperar"
                time.sleep(0.05)
        first.commit()

        with pytest.raises(IntegrityError) as caught:
            second.result(timeout=15)

    error = caught.value.orig
    assert error.diag.constraint_name == "uq_usuario_direccion_principal"
    with migrated_engine.connect() as connection:
        query = text("SELECT direccion_ruc_id FROM usuario_direccion")
        assert connection.scalars(query).all() == [sol["addresses"][0]]
