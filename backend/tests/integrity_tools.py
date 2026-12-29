"""Herramientas para comprobar qué acepta y qué rechaza PostgreSQL.

Los datos se insertan con SQL directo: así, si algo se rechaza, lo rechaza la base y
no Python. Todos los datos son ficticios.
"""

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import app.models  # noqa: F401  Registra las tablas en Base.metadata.
from app.core.passwords import hash_password
from app.db.base import Base
from app.models import Rol
from app.services.authentication import InvalidCredentials, WrongCurrentPassword
from app.services.permissions import AccessDenied, create_default_permissions
from app.services.sessions import InvalidSession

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

# Rechazos que una operación puede dar al coincidir con otra.
EXPECTED_REJECTIONS = (
    AccessDenied,
    InvalidCredentials,
    InvalidSession,
    WrongCurrentPassword,
)

# Hash con forma de Argon2id, pero inventado: calcular uno real tarda más.
FAKE_HASH = "$argon2id$v=19$m=65536,t=3,p=4$c2FsZmljdGljaWE$aGFzaGZpY3RpY2lv"
TOKEN_HASH = "ab" * 32

CURRENT = SecretStr("Ficticia-Actual-1")
NEW = SecretStr("Ficticia-Nueva-2")
WRONG = SecretStr("Ficticia-Falsa-3")
# Calcular un hash tarda: todos los usuarios de estas pruebas comparten el mismo.
CURRENT_HASH = hash_password(CURRENT)

USERNAMES = {Rol.TECNICO: "tecnico.sol", Rol.TRABAJADOR: "TRAB-X8K92"}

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
    "conversacion": {},
    "incidencia": {"titulo": "No imprime la caja"},
    "mensaje": {"tipo": "USUARIO", "contenido": "La impresora no responde."},
    "solicitud_atencion": {"origen": "REPORTE"},
    "asignacion_incidencia": {"origen": "BANDEJA", "estado": "VIGENTE"},
    "derivacion_incidencia": {"motivo": "Necesita revisar la red"},
    "evento_incidencia": {"tipo": "REPORTADA"},
    "notificacion": {"tipo": "INCIDENCIA_EN_BANDEJA"},
    "evaluacion_incidencia": {"calificacion": 4},
    "evaluacion_tecnico": {},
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

    Borrar proveedoras o usuarios exige permisos sobre la auditoría y las incidencias que
    la aplicación no tiene. Aquí se conceden los que falten y se retiran en la misma
    transacción: si algo falla, no quedan concedidos. Solo es posible porque el usuario es
    propietario de las tablas. Los que ya tuviera no se retiran: eso ocultaría un error de
    la migración.
    """
    tables = list(Base.metadata.tables)
    with engine.begin() as connection:
        missing = connection.execute(
            text(
                "SELECT t, p FROM unnest(CAST(:tables AS text[])) t,"
                " unnest(ARRAY['UPDATE', 'DELETE']) p"
                " WHERE NOT has_table_privilege(t, p)"
            ),
            {"tables": tables},
        ).all()
        # Al retirar un permiso de la tabla se pierde también el de sus columnas.
        columns = connection.execute(
            text(
                "SELECT t, attname FROM unnest(CAST(:tables AS text[])) t"
                " JOIN pg_attribute ON attrelid = to_regclass(t) AND attnum > 0"
                " WHERE NOT has_table_privilege(t, 'UPDATE')"
                " AND has_column_privilege(attrelid, attnum, 'UPDATE')"
            ),
            {"tables": tables},
        ).all()
        for table, privilege in missing:
            connection.execute(text(f"GRANT {privilege} ON {table} TO CURRENT_USER"))
        for table in reversed(Base.metadata.sorted_tables):
            connection.execute(table.delete())
        for table, privilege in missing:
            connection.execute(
                text(f"REVOKE {privilege} ON {table} FROM CURRENT_USER")
            )
        for table, column in columns:
            connection.execute(
                text(f"GRANT UPDATE ({column}) ON {table} TO CURRENT_USER")
            )


def create_provider(session, label, ruc):
    """Proveedora con dos clientes y un usuario de cada rol en el primero."""
    connection = session.connection()
    provider = insert(connection, "empresa_proveedora", ruc=ruc)
    client, other_client = (
        insert(
            connection,
            "cliente_empresarial",
            empresa_proveedora_id=provider,
            nombre=name,
        )
        for name in ("Bodega Sol", "Ferretería Luna")
    )

    def create_user(rol, number=1):
        staff = rol in (Rol.ADMINISTRADOR_SOPORTE, Rol.TECNICO)
        owner = (
            {"empresa_proveedora_id": provider}
            if staff
            else {"cliente_empresarial_id": client}
        )
        email = f"{rol}.{number}@{label}.example"
        user = insert(connection, "usuario", rol=rol, correo=email, **owner)
        if not staff:
            insert(connection, "conversacion", usuario_id=user, **owner)
        return user

    users = {rol: create_user(rol) for rol in Rol}
    second_admin = create_user(Rol.ADMINISTRADOR_SOPORTE, 2)
    create_default_permissions(session, provider)
    return users | {
        "id": provider,
        "client": client,
        "other_client": other_client,
        "second_admin": second_admin,
    }


def set_passwords(session, users):
    """Da a los usuarios una contraseña real, con su registro en el historial."""
    connection = session.connection()
    for rol in Rol:
        connection.execute(
            text(
                "UPDATE usuario SET contrasena_hash = :hash, nombre_usuario = :name"
                " WHERE id = :id"
            ),
            {"hash": CURRENT_HASH, "name": USERNAMES.get(rol), "id": users[rol]},
        )
        insert(
            connection,
            "historial_contrasena",
            usuario_id=users[rol],
            contrasena_hash=CURRENT_HASH,
        )
    return users


def email(rol):
    return f"{rol}.1@a.example"


# Sin las consultas, que podrían contener datos.
_STATES = text(
    "SELECT application_name, state, wait_event_type, wait_event"
    " FROM pg_stat_activity WHERE datname = current_database()"
)


def wait_until_blocked(engine, name, operation=None, count=1):
    """Espera a que la conexión con ese nombre se detenga en un bloqueo.

    Si operation, el Future que la ejecuta, termina antes, muestra cómo terminó. count
    dice cuántas deben estar detenidas, si varias tienen el mismo nombre.
    """
    query = text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE wait_event_type = 'Lock' AND application_name = :name"
    )
    deadline = time.monotonic() + 30
    with engine.connect() as monitor:
        while monitor.scalar(query, {"name": name}) < count:
            monitor.rollback()
            if operation is not None and operation.done():
                raise AssertionError(f"{name} no esperó: {operation.result()!r}")
            if time.monotonic() >= deadline:
                states = monitor.execute(_STATES).all()
                raise AssertionError(f"{name} no llegó a esperar: {states}")
            time.sleep(0.05)


def attempt(engine, name, action):
    """Ejecuta una operación en su propia conexión. Devuelve su resultado o su error.

    Usa un motor propio: el nombre debe conservarse aunque la operación devuelva la
    conexión y pida otra.
    """
    own_engine = create_engine(engine.url, hide_parameters=True)

    @event.listens_for(own_engine, "connect")
    def identify(connection, _):
        connection.execute("SET lock_timeout = '60s'")
        connection.execute(f"SET application_name = '{name}'")
        connection.commit()

    try:
        return _attempt(own_engine, action)
    finally:
        own_engine.dispose()


def _attempt(engine, action):
    with Session(engine) as session:
        try:
            result = action(session)
        except EXPECTED_REJECTIONS as error:
            # Lo que haría un endpoint que olvidara confirmar.
            session.rollback()
            return error
        session.commit()
        return result


def at_the_same_time(engine, first, *others, meanwhile=lambda: None):
    """Hace que las demás operaciones esperen a la primera, y después la confirma.

    meanwhile se ejecuta cuando todas están esperando.
    """
    with ThreadPoolExecutor(len(others)) as executor, Session(engine) as session:
        first(session)
        futures = []
        for number, action in enumerate(others):
            futures.append(executor.submit(attempt, engine, f"op{number}", action))
            wait_until_blocked(engine, f"op{number}", futures[-1])
        meanwhile()
        session.commit()
        return [future.result(timeout=60) for future in futures]
