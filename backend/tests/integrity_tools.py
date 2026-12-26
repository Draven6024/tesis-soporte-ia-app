"""Herramientas para comprobar qué acepta y qué rechaza PostgreSQL.

Los datos se insertan con SQL directo: así, si algo se rechaza, lo rechaza la base y
no Python. Todos los datos son ficticios.
"""

from contextlib import contextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import app.models  # noqa: F401  Registra las tablas en Base.metadata.
from app.db.base import Base

# Códigos de error de PostgreSQL (SQLSTATE).
NOT_NULL = "23502"
FOREIGN_KEY = "23503"
UNIQUE = "23505"
CHECK = "23514"
RESTRICT = "23001"
TOO_LONG = "22001"
GENERATED_ALWAYS = "428C9"
NO_PERMISSION = "42501"

RUC_A = "20000000001"
RUC_B = "20000000002"
RUC_X = "20999999999"

# Hash con forma de Argon2id, pero inventado: calcular uno real tarda más.
FAKE_HASH = "$argon2id$v=19$m=65536,t=3,p=4$c2FsZmljdGljaWE$aGFzaGZpY3RpY2lv"
TOKEN_HASH = "ab" * 32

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
    "usuario": {
        "rol": "TRABAJADOR",
        "nombres": "Ana María",
        "apellidos": "Peña Ñahui",
        "correo": "ana@bodega.example",
        "contrasena_hash": FAKE_HASH,
    },
    "usuario_direccion": {"es_principal": True},
    "historial_contrasena": {"contrasena_hash": FAKE_HASH},
    "token_recuperacion": {
        "token_hash": TOKEN_HASH,
        "fecha_expiracion": "2999-01-01T00:00:00Z",
    },
    "sesion_usuario": {
        "refresh_token_hash": TOKEN_HASH,
        "tipo_dispositivo": "PC",
        "fecha_expiracion": "2999-01-01T00:00:00Z",
    },
    "permiso_rol": {
        "rol": "TECNICO",
        "permiso": "PERMISO_FICTICIO",
        "habilitado": True,
    },
    "registro_actividad": {"accion": "ACCION_FICTICIA", "entidad": "RUC"},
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


def delete_all_rows(engine):
    """Vacía la base de pruebas, para las que guardan datos de verdad.

    Borrar proveedoras o usuarios exige permisos sobre la auditoría que la aplicación no
    tiene. Aquí se conceden los que falten y se retiran en la misma transacción: si algo
    falla, no quedan concedidos. Solo es posible porque el usuario es propietario de la
    tabla. Los que ya tuviera no se retiran: eso ocultaría un error de la migración.
    """
    with engine.begin() as connection:
        missing = connection.scalars(
            text(
                "SELECT p FROM unnest(ARRAY['UPDATE', 'DELETE']) p"
                " WHERE NOT has_table_privilege('registro_actividad', p)"
            )
        ).all()
        for privilege in missing:
            connection.execute(
                text(f"GRANT {privilege} ON registro_actividad TO CURRENT_USER")
            )
        for table in reversed(Base.metadata.sorted_tables):
            connection.execute(table.delete())
        for privilege in missing:
            connection.execute(
                text(f"REVOKE {privilege} ON registro_actividad FROM CURRENT_USER")
            )
