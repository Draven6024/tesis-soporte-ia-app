"""Creación de la primera proveedora y de su administrador."""

import re
from dataclasses import dataclass, field

from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import BACKEND_DIR
from app.core.passwords import hash_password
from app.db.base import Base
from app.models import (
    EmpresaProveedora,
    HistorialContrasena,
    PermisoRol,
    Rol,
    Usuario,
)
from app.services.permissions import CONFIGURABLE, create_default_permissions

# Datos que se piden. Su longitud y si son obligatorios se toman de los modelos.
PROVIDER_FIELDS = ("razon_social", "ruc", "correo", "telefono", "direccion")
ADMIN_FIELDS = ("nombres", "apellidos", "correo", "telefono")
# El modelo admite usuarios sin correo, pero un administrador siempre lo necesita.
REQUIRED_FOR_ADMIN = {"correo"}

FORMATS = {
    "ruc": (r"[0-9]{11}", "Debe tener exactamente 11 dígitos."),
    "correo": (r"[^@\s]+@[^@\s]+", "Debe tener la forma nombre@dominio."),
}


# Espera máxima por otra operación que tenga ocupada la tabla de proveedoras.
LOCK_TIMEOUT = text("SET LOCAL lock_timeout = '10s'")


class SetupStopped(Exception):
    """No se puede inicializar. No se ha modificado nada."""


class OutdatedDatabase(SetupStopped):
    """Faltan migraciones por aplicar, o la base tiene otras."""


class AlreadyInitialized(SetupStopped):
    """Ya existe una proveedora."""


class InconsistentState(SetupStopped):
    """Hay datos incompletos de antes. No se reparan: debe revisarlos una persona."""


@dataclass(frozen=True)
class CreatedAdmin:
    """Administrador de una ejecución concreta, para reconocerlo sin confundirlo."""

    usuario_id: int
    empresa_proveedora_id: int
    correo: str
    contrasena_hash: str = field(repr=False)


def clean_value(model: type[Base], column: str, value: str | None) -> str | None:
    """Quita los espacios de los extremos y valida el dato. Vacío equivale a None."""
    details = model.__table__.c[column]
    required = not details.nullable or (
        model is Usuario and column in REQUIRED_FOR_ADMIN
    )
    value = (value or "").strip()
    if not value:
        if required:
            raise ValueError("Es obligatorio.")
        return None
    # Tabuladores, saltos de línea y otros caracteres invisibles.
    if not value.isprintable():
        raise ValueError("Contiene caracteres no válidos.")
    pattern, message = FORMATS.get(column, (None, None))
    if pattern and not re.fullmatch(pattern, value):
        raise ValueError(message)
    if len(value) > details.type.length:
        raise ValueError(f"Admite como máximo {details.type.length} caracteres.")
    return value


def _clean(model, columns, values: dict[str, str | None]) -> dict[str, str | None]:
    return {c: clean_value(model, c, values.get(c)) for c in columns}


def _check_migrations(session: Session) -> None:
    applied = MigrationContext.configure(session.connection()).get_current_heads()
    expected = ScriptDirectory(str(BACKEND_DIR / "migrations")).get_heads()
    if set(applied) != set(expected):
        raise OutdatedDatabase(
            "La estructura de la base no corresponde a esta versión de la aplicación."
            " Revisa las migraciones."
        )


def _problems(session: Session, provider_id: int) -> list[str]:
    """Qué le falta a una proveedora para poder funcionar."""
    problems = []
    admins = session.scalars(
        select(Usuario.id).where(
            Usuario.empresa_proveedora_id == provider_id,
            Usuario.rol == Rol.ADMINISTRADOR_SOPORTE,
        )
    ).all()
    if not admins:
        problems.append("no tiene administrador")
    with_history = session.scalars(
        select(HistorialContrasena.usuario_id).where(
            HistorialContrasena.usuario_id.in_(admins)
        )
    )
    if set(admins) - set(with_history):
        problems.append("un administrador no tiene registro inicial de contraseña")

    query = select(PermisoRol.rol, PermisoRol.permiso)
    saved = session.execute(query.filter_by(empresa_proveedora_id=provider_id))
    expected = {(rol, p) for rol, group in CONFIGURABLE.items() for p in group}
    if missing := expected - {tuple(row) for row in saved}:
        problems.append(f"le faltan {len(missing)} permisos")
    return problems


def ensure_can_initialize(session: Session) -> None:
    """Exige una base actualizada y vacía; si no, SetupStopped. Solo consulta."""
    _check_migrations(session)

    providers = session.scalars(select(EmpresaProveedora.id)).all()
    if not providers:
        # Las claves foráneas lo impiden, salvo que alguien las haya quitado a mano.
        used = [
            table.name
            for table in Base.metadata.sorted_tables
            if session.scalar(select(select(table).exists()))
        ]
        if used:
            raise InconsistentState(
                f"No hay ninguna proveedora, pero sí datos en: {', '.join(used)}."
            )
        return

    problems = [
        f"La proveedora {provider} {problem}."
        for provider in providers
        for problem in _problems(session, provider)
    ]
    if problems:
        raise InconsistentState(" ".join(problems))
    raise AlreadyInitialized("Ya existe una proveedora.")


def create_first_provider(
    session: Session,
    provider: dict[str, str | None],
    admin: dict[str, str | None],
    password: SecretStr,
) -> CreatedAdmin:
    """Crea la proveedora, sus permisos, su administrador y su contraseña temporal.

    No confirma los cambios: hasta que quien llama ejecute commit() no existe nada.
    """
    provider = _clean(EmpresaProveedora, PROVIDER_FIELDS, provider)
    admin = _clean(Usuario, ADMIN_FIELDS, admin)
    # Antes del bloqueo, porque tarda.
    password_hash = hash_password(password)

    # Nadie más puede crear proveedoras hasta que termine esta transacción. Otra
    # ejecución espera aquí y después encuentra la ya creada.
    session.execute(LOCK_TIMEOUT)
    session.execute(text("LOCK TABLE empresa_proveedora IN SHARE ROW EXCLUSIVE MODE"))
    ensure_can_initialize(session)

    company = EmpresaProveedora(**provider, estado=True)
    user = Usuario(
        **admin,
        rol=Rol.ADMINISTRADOR_SOPORTE,
        empresa_proveedora=company,
        contrasena_hash=password_hash,
        debe_cambiar_contrasena=True,
        estado=True,
    )
    history = HistorialContrasena(usuario=user, contrasena_hash=password_hash)
    session.add_all([company, user, history])
    session.flush()
    create_default_permissions(session, company.id)
    return CreatedAdmin(user.id, company.id, user.correo, password_hash)


def was_saved(session: Session, created: CreatedAdmin) -> bool:
    """Indica si se guardó el administrador de esa ejecución. Solo consulta.

    Sirve cuando falla la confirmación. Que exista una proveedora no basta: pudo crearla
    otra persona. Si no se puede saber con certeza, produce un error.
    """
    # La transacción que creó los datos tiene ocupada esta tabla hasta que termina. Al
    # obtener el bloqueo se sabe que ya se guardó o se descartó.
    session.execute(LOCK_TIMEOUT)
    session.execute(text("LOCK TABLE empresa_proveedora IN SHARE MODE"))

    row = session.execute(
        select(
            Usuario.id,
            Usuario.empresa_proveedora_id,
            Usuario.correo,
            Usuario.contrasena_hash,
            Usuario.rol,
        ).where(Usuario.id == created.usuario_id)
    ).one_or_none()
    if row is None:
        return False
    if CreatedAdmin(*row[:4]) != created or row.rol != Rol.ADMINISTRADOR_SOPORTE:
        raise InconsistentState("El administrador guardado no es el de esta ejecución.")
    return True
