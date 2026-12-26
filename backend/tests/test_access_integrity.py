"""PostgreSQL aplica las reglas de acceso, permisos y auditoría."""

import json

import pytest
from integrity_tools import (
    CHECK,
    FOREIGN_KEY,
    NO_PERMISSION,
    NOT_NULL,
    RUC_B,
    TOKEN_HASH,
    UNIQUE,
    delete_all_rows,
    insert,
    rejected,
)
from sqlalchemy import text

OTHER_TOKEN = "f" * 64


@pytest.fixture
def provider(connection):
    return insert(connection, "empresa_proveedora")


@pytest.fixture
def user(connection, provider):
    """Un técnico."""
    values = {"rol": "TECNICO", "empresa_proveedora_id": provider}
    return insert(connection, "usuario", **values)


# --- Contraseñas, recuperación y sesiones ---


@pytest.mark.parametrize(
    "table", ["historial_contrasena", "token_recuperacion", "sesion_usuario"]
)
def test_access_rows_need_an_existing_user(connection, user, table):
    assert insert(connection, table, usuario_id=user)

    changes = {}
    # Otro token, para no incumplir antes la unicidad.
    if table == "token_recuperacion":
        changes = {"token_hash": OTHER_TOKEN}
    elif table == "sesion_usuario":
        changes = {"refresh_token_hash": OTHER_TOKEN}
    with rejected(connection, FOREIGN_KEY, f"fk_{table}_usuario_id"):
        insert(connection, table, usuario_id=user + 1000, **changes)


def test_password_history_rejects_plain_passwords(connection, user):
    constraint = "ck_historial_contrasena_contrasena_hash_argon2id"

    with rejected(connection, CHECK, constraint):
        insert(
            connection,
            "historial_contrasena",
            usuario_id=user,
            contrasena_hash="Ficticia-2026",
        )


@pytest.mark.parametrize(
    ("table", "column"),
    [("token_recuperacion", "token_hash"), ("sesion_usuario", "refresh_token_hash")],
)
def test_tokens_are_unique_and_hashed(connection, user, table, column):
    insert(connection, table, usuario_id=user)

    with rejected(connection, UNIQUE, f"uq_{table}_{column}"):
        insert(connection, table, usuario_id=user)
    for plain in ("un-token-sin-cifrar", TOKEN_HASH.upper(), TOKEN_HASH[:-1], ""):
        with rejected(connection, CHECK, f"ck_{table}_{column}_sha256"):
            insert(connection, table, usuario_id=user, **{column: plain})


@pytest.mark.parametrize("table", ["token_recuperacion", "sesion_usuario"])
def test_expiration_must_be_after_creation(connection, user, table):
    with rejected(connection, CHECK, f"ck_{table}_fechas"):
        insert(connection, table, usuario_id=user, fecha_expiracion="2000-01-01T00:00Z")


def test_each_session_has_its_own_identifier(connection, user):
    insert(connection, "sesion_usuario", usuario_id=user)
    other = {"refresh_token_hash": OTHER_TOKEN}
    insert(connection, "sesion_usuario", usuario_id=user, **other)

    query = text("SELECT count(DISTINCT identificador) FROM sesion_usuario")
    assert connection.scalar(query) == 2
    with rejected(connection, UNIQUE, "uq_sesion_usuario_identificador"):
        connection.execute(
            text(
                "UPDATE sesion_usuario SET identificador ="
                " '00000000-0000-4000-8000-000000000000'"
            )
        )


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        (
            {"tipo_dispositivo": "MOVIL", "mantener_sesion": True},
            "mantener_sesion_solo_pc",
        ),
        ({"tipo_dispositivo": "TABLET"}, "tipo_dispositivo"),
        ({"motivo_revocacion": "LOGOUT"}, "revocacion_completa"),
        ({"fecha_revocacion": "2026-12-26T00:00Z"}, "revocacion_completa"),
        (
            {"fecha_revocacion": "2026-12-26T00:00Z", "motivo_revocacion": "ROTADA"},
            "motivo_revocacion",
        ),
    ],
)
def test_invalid_sessions(connection, user, changes, constraint):
    with rejected(connection, CHECK, f"ck_sesion_usuario_{constraint}"):
        insert(connection, "sesion_usuario", usuario_id=user, **changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"tipo_dispositivo": "PC", "mantener_sesion": True},
        {"tipo_dispositivo": "MOVIL", "ip_creacion": "2001:db8::1"},
        {
            "fecha_revocacion": "2026-12-26T00:00Z",
            "motivo_revocacion": "TOKEN_REUTILIZADO",
        },
    ],
)
def test_valid_sessions(connection, user, changes):
    assert insert(connection, "sesion_usuario", usuario_id=user, **changes)


# --- Permisos por rol ---


def test_permissions_are_set_once_per_provider_and_role(connection, provider):
    other = insert(connection, "empresa_proveedora", ruc=RUC_B)
    insert(connection, "permiso_rol", empresa_proveedora_id=provider)

    assert insert(connection, "permiso_rol", empresa_proveedora_id=other)
    assert insert(
        connection, "permiso_rol", empresa_proveedora_id=provider, rol="JEFE_MYPE"
    )
    with rejected(
        connection, UNIQUE, "uq_permiso_rol_empresa_proveedora_id_rol_permiso"
    ):
        insert(
            connection, "permiso_rol", empresa_proveedora_id=provider, habilitado=False
        )


@pytest.mark.parametrize("rol", ["ADMINISTRADOR_SOPORTE", "ROL_INVENTADO"])
def test_administrator_and_unknown_roles_have_no_permissions_to_edit(
    connection, provider, rol
):
    with rejected(connection, CHECK, "ck_permiso_rol_rol_configurable"):
        insert(connection, "permiso_rol", empresa_proveedora_id=provider, rol=rol)


def test_a_permission_must_say_if_it_is_enabled(connection, provider):
    with rejected(connection, NOT_NULL, column="habilitado"):
        insert(
            connection, "permiso_rol", empresa_proveedora_id=provider, habilitado=None
        )


# --- Auditoría ---

CHANGE = {
    "rol": "TECNICO",
    "permiso": "PERMISO_FICTICIO",
    "valor_anterior": True,
    "valor_nuevo": False,
}


def test_a_permission_change_must_be_complete(connection, provider, user):
    entry = {"empresa_proveedora_id": provider, "accion": "PERMISO_MODIFICADO"}
    constraint = "ck_registro_actividad_cambio_permiso_completo"

    for missing in CHANGE:
        detail = {key: value for key, value in CHANGE.items() if key != missing}
        with rejected(connection, CHECK, constraint):
            insert(
                connection,
                "registro_actividad",
                **entry,
                usuario_id=user,
                detalle=json.dumps(detail),
            )
    with rejected(connection, CHECK, constraint):
        insert(connection, "registro_actividad", **entry, detalle=json.dumps(CHANGE))

    assert insert(
        connection,
        "registro_actividad",
        **entry,
        usuario_id=user,
        detalle=json.dumps(CHANGE),
    )


@pytest.mark.parametrize("detail", ["[]", '"texto"', "null"])
def test_audit_detail_must_be_an_object(connection, provider, detail):
    with rejected(connection, CHECK, "ck_registro_actividad_detalle_objeto"):
        insert(
            connection,
            "registro_actividad",
            empresa_proveedora_id=provider,
            detalle=detail,
        )


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE registro_actividad SET accion = 'OTRA'",
        "UPDATE registro_actividad SET detalle = '{}'",
        "DELETE FROM registro_actividad",
        "TRUNCATE registro_actividad",
        "INSERT INTO registro_actividad (empresa_proveedora_id, accion, entidad)"
        " SELECT id, 'OTRA', 'RUC' FROM empresa_proveedora"
        " ON CONFLICT (id) DO UPDATE SET accion = 'OTRA'",
        "MERGE INTO registro_actividad r USING empresa_proveedora p"
        " ON r.empresa_proveedora_id = p.id WHEN MATCHED THEN DELETE",
    ],
    ids=["modificar", "vaciar detalle", "borrar", "vaciar tabla", "upsert", "merge"],
)
def test_audit_entries_cannot_be_changed(connection, provider, statement):
    """Con el mismo usuario y los mismos permisos que usa la aplicación."""
    insert(connection, "registro_actividad", empresa_proveedora_id=provider)

    with rejected(connection, NO_PERMISSION):
        connection.execute(text(statement))

    query = text("SELECT accion FROM registro_actividad")
    assert connection.scalars(query).all() == ["ACCION_FICTICIA"]


def privileges(connection):
    query = text(
        "SELECT p FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE',"
        " 'TRUNCATE']) p WHERE has_table_privilege('registro_actividad', p)"
    )
    return set(connection.scalars(query))


def test_audit_privileges_survive_cleaning_the_database(migrated_engine):
    with migrated_engine.connect() as connection:
        assert privileges(connection) == {"SELECT", "INSERT"}

    # Los concede un momento para poder limpiar; debe dejarlos como estaban.
    delete_all_rows(migrated_engine)

    with migrated_engine.connect() as connection:
        assert privileges(connection) == {"SELECT", "INSERT"}


def test_users_can_never_be_deleted(connection, user):
    # Ni siquiera sin datos asociados: haría falta permiso sobre la auditoría.
    with rejected(connection, NO_PERMISSION):
        connection.execute(text("DELETE FROM usuario"))
