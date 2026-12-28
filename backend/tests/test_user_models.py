"""Estructura de los modelos de usuarios, acceso, permisos y auditoría.

No se conecta a PostgreSQL: comprueba qué declaran los modelos y el SQL que generan.
"""

import re

import pytest
from integrity_tools import FAKE_HASH, TOKEN_HASH
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateIndex

from app.db.base import Base
from app.models import (
    HistorialContrasena,
    PermisoRol,
    RegistroActividad,
    Rol,
    SesionUsuario,
    TokenRecuperacion,
    Usuario,
    UsuarioDireccion,
)

ORGANIZATIONS = {"empresa_proveedora", "cliente_empresarial", "ruc", "direccion_ruc"}
# Tienen sus propias pruebas, en test_incident_models.py.
INCIDENTS = {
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
}
TIMESTAMP = "TIMESTAMP WITH TIME ZONE"

# Columna: (tipo, admite nulos). El id se comprueba aparte.
COLUMNS = {
    "usuario": {
        "empresa_proveedora_id": ("BIGINT", True),
        "cliente_empresarial_id": ("BIGINT", True),
        "rol": ("VARCHAR(30)", False),
        "nombres": ("VARCHAR(100)", False),
        "apellidos": ("VARCHAR(100)", False),
        "correo": ("VARCHAR(254)", True),
        "nombre_usuario": ("VARCHAR(50)", True),
        "telefono": ("VARCHAR(20)", True),
        "contrasena_hash": ("VARCHAR(255)", False),
        "debe_cambiar_contrasena": ("BOOLEAN", False),
        "intentos_fallidos": ("INTEGER", False),
        "bloqueado_hasta": (TIMESTAMP, True),
        "ultimo_acceso": (TIMESTAMP, True),
        "estado": ("BOOLEAN", False),
        "fecha_registro": (TIMESTAMP, False),
    },
    "usuario_direccion": {
        "usuario_id": ("BIGINT", False),
        "cliente_empresarial_id": ("BIGINT", False),
        "ruc_id": ("BIGINT", False),
        "direccion_ruc_id": ("BIGINT", False),
        "es_principal": ("BOOLEAN", False),
        "fecha_asignacion": (TIMESTAMP, False),
        "fecha_fin": (TIMESTAMP, True),
    },
    "historial_contrasena": {
        "usuario_id": ("BIGINT", False),
        "contrasena_hash": ("VARCHAR(255)", False),
        "fecha_creacion": (TIMESTAMP, False),
    },
    "token_recuperacion": {
        "usuario_id": ("BIGINT", False),
        "token_hash": ("VARCHAR(255)", False),
        "fecha_creacion": (TIMESTAMP, False),
        "fecha_expiracion": (TIMESTAMP, False),
        "fecha_uso": (TIMESTAMP, True),
        "fecha_revocacion": (TIMESTAMP, True),
    },
    "sesion_usuario": {
        "usuario_id": ("BIGINT", False),
        "identificador": ("UUID", False),
        "refresh_token_hash": ("VARCHAR(255)", False),
        "tipo_dispositivo": ("VARCHAR(10)", False),
        "dispositivo_info": ("VARCHAR(255)", True),
        "ip_creacion": ("INET", True),
        "mantener_sesion": ("BOOLEAN", False),
        "fecha_creacion": (TIMESTAMP, False),
        "fecha_expiracion": (TIMESTAMP, False),
        "fecha_ultima_actividad": (TIMESTAMP, False),
        "fecha_revocacion": (TIMESTAMP, True),
        "motivo_revocacion": ("VARCHAR(30)", True),
    },
    "permiso_rol": {
        "empresa_proveedora_id": ("BIGINT", False),
        "rol": ("VARCHAR(30)", False),
        "permiso": ("VARCHAR(50)", False),
        "habilitado": ("BOOLEAN", False),
    },
    "registro_actividad": {
        "empresa_proveedora_id": ("BIGINT", False),
        "usuario_id": ("BIGINT", True),
        "accion": ("VARCHAR(50)", False),
        "entidad": ("VARCHAR(50)", False),
        "entidad_id": ("BIGINT", True),
        "detalle": ("JSONB", False),
        "fecha_hora": (TIMESTAMP, False),
    },
}
TABLES = [Base.metadata.tables[name] for name in COLUMNS]

# Tabla: {columnas: tabla y columnas de destino}
FOREIGN_KEYS = {
    "usuario": {
        "empresa_proveedora_id": "empresa_proveedora(id)",
        "cliente_empresarial_id": "cliente_empresarial(id)",
    },
    "usuario_direccion": {
        "usuario_id, cliente_empresarial_id": "usuario(id, cliente_empresarial_id)",
        "ruc_id, cliente_empresarial_id": "ruc(id, cliente_empresarial_id)",
        "direccion_ruc_id, ruc_id": "direccion_ruc(id, ruc_id)",
    },
    "historial_contrasena": {"usuario_id": "usuario(id)"},
    "token_recuperacion": {"usuario_id": "usuario(id)"},
    "sesion_usuario": {"usuario_id": "usuario(id)"},
    "permiso_rol": {"empresa_proveedora_id": "empresa_proveedora(id)"},
    "registro_actividad": {
        "empresa_proveedora_id": "empresa_proveedora(id)",
        "usuario_id": "usuario(id)",
    },
}
UNIQUES = {
    "usuario": {("id", "cliente_empresarial_id"), ("id", "empresa_proveedora_id")},
    "usuario_direccion": set(),
    "historial_contrasena": set(),
    "token_recuperacion": {("token_hash",)},
    "sesion_usuario": {("identificador",), ("refresh_token_hash",)},
    "permiso_rol": {("empresa_proveedora_id", "rol", "permiso")},
    "registro_actividad": set(),
}
UNIQUE_INDEXES = {
    "CREATE UNIQUE INDEX uq_usuario_correo ON usuario"
    ' (lower(correo COLLATE "pg_c_utf8"))',
    "CREATE UNIQUE INDEX uq_usuario_nombre_usuario ON usuario"
    ' (lower(nombre_usuario COLLATE "pg_c_utf8"))',
    "CREATE UNIQUE INDEX uq_usuario_direccion_principal ON usuario_direccion"
    " (usuario_id) WHERE es_principal AND fecha_fin IS NULL",
    "CREATE UNIQUE INDEX uq_usuario_direccion_vigente ON usuario_direccion"
    " (usuario_id, direccion_ruc_id) WHERE fecha_fin IS NULL",
}

by_table = pytest.mark.parametrize("table", TABLES, ids=lambda table: table.name)


def constraints(table, kind):
    return [c for c in table.constraints if type(c) is kind]


def roles_in(table, constraint):
    [check] = [c for c in constraints(table, CheckConstraint) if c.name == constraint]
    return set(re.findall(r"'(\w+)'", str(check.sqltext)))


def test_only_the_approved_tables_are_registered():
    assert set(Base.metadata.tables) == ORGANIZATIONS | set(COLUMNS) | INCIDENTS


@by_table
def test_columns_types_and_nullability(table):
    columns = {
        c.name: (c.type.compile(postgresql.dialect()), c.nullable)
        for c in table.columns
    }

    assert columns == {"id": ("BIGINT", False)} | COLUMNS[table.name]
    assert table.c.id.identity.always
    assert table.primary_key.columns.keys() == ["id"]


@by_table
def test_foreign_keys_prevent_deleting_referenced_rows(table):
    keys = constraints(table, ForeignKeyConstraint)
    found = {}
    for key in keys:
        target = ", ".join(element.column.name for element in key.elements)
        found[", ".join(key.column_keys)] = f"{key.referred_table.name}({target})"

    assert found == FOREIGN_KEYS[table.name]
    assert all(key.ondelete == "RESTRICT" and key.onupdate is None for key in keys)


@by_table
def test_unique_constraints(table):
    found = {tuple(c.columns.keys()) for c in constraints(table, UniqueConstraint)}

    assert found == UNIQUES[table.name]


def test_unique_indexes():
    assert {
        str(CreateIndex(index).compile(dialect=postgresql.dialect())).strip()
        for table in TABLES
        for index in table.indexes
        if index.unique
    } == UNIQUE_INDEXES


@by_table
def test_names_follow_the_convention_and_fit_in_postgresql(table):
    for item in [*table.constraints, *table.indexes]:
        assert re.match(rf"(pk|fk|uq|ck|ix)_{table.name}(_|$)", item.name)
        assert len(item.name) <= 63


def test_there_are_exactly_four_roles():
    roles = {"ADMINISTRADOR_SOPORTE", "TECNICO", "JEFE_MYPE", "TRABAJADOR"}

    assert set(Rol) == roles
    assert roles_in(Usuario.__table__, "ck_usuario_rol_valido") == roles


def test_administrator_permissions_are_not_configurable():
    assert roles_in(PermisoRol.__table__, "ck_permiso_rol_rol_configurable") == set(
        Rol
    ) - {Rol.ADMINISTRADOR_SOPORTE}


def test_relationships_do_not_delete_in_cascade():
    configure_mappers()

    for model in (Usuario, UsuarioDireccion, HistorialContrasena, TokenRecuperacion):
        for relationship in model.__mapper__.relationships:
            assert not relationship.cascade.delete
            assert not relationship.cascade.delete_orphan
    assert Usuario.__mapper__.relationships["direcciones"].passive_deletes == "all"


@pytest.mark.parametrize(
    "row",
    [
        Usuario(correo="ana@bodega.example", contrasena_hash=FAKE_HASH),
        HistorialContrasena(contrasena_hash=FAKE_HASH),
        TokenRecuperacion(token_hash=TOKEN_HASH),
        SesionUsuario(refresh_token_hash=TOKEN_HASH),
        RegistroActividad(detalle={"dato": TOKEN_HASH}),
    ],
    ids=lambda row: type(row).__name__,
)
def test_printing_a_row_does_not_show_its_data(row):
    shown = f"{row} {row!r}"

    assert FAKE_HASH not in shown
    assert TOKEN_HASH not in shown
    assert "ana@" not in shown
