"""Cuentas de técnicos, jefes y trabajadores, y sus direcciones asignadas.

Las funciones que registran o modifican confirman ellas mismas, todo o nada, y deben
llamarse sin otros cambios pendientes. Reciben textos ya validados con fields.py.

Quién puede actuar depende del rol de la cuenta afectada. Nadie gestiona aquí a un
administrador ni a sí mismo. Una cuenta ajena, una que no le corresponde y una
inexistente reciben la misma respuesta.
"""

import secrets
from collections.abc import Iterator
from contextlib import contextmanager

from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.orm import Session, contains_eager

from app.core.passwords import (
    TEMPORARY_ALPHABET,
    generate_temporary_password,
    hash_password,
)
from app.models import (
    Conversacion,
    DireccionRuc,
    HistorialContrasena,
    Rol,
    Ruc,
    Usuario,
)
from app.models import UsuarioDireccion as Asignacion
from app.services.audit import Accion
from app.services.changes import (
    Change,
    DuplicateUsername,
    InactiveRecord,
    change,
)
from app.services.organizations import ADDRESS_IS_ACTIVE
from app.services.permissions import (
    AccessDenied,
    Permiso,
    require_client_access,
    require_permission,
)
from app.services.recovery import (
    MotivoEnlace,
    RecoveryLink,
    close_access,
    create_link,
    revoke_links,
)
from app.services.sessions import CurrentSession, MotivoRevocacion
from app.services.suspension import release_technician

# Permiso para registrar y modificar las cuentas de cada rol.
_EDIT = {
    Rol.TECNICO: Permiso.TECNICOS_GESTIONAR,
    Rol.JEFE_MYPE: Permiso.JEFES_REGISTRAR_MODIFICAR,
    Rol.TRABAJADOR: Permiso.TRABAJADORES_REGISTRAR_MODIFICAR,
}

# Permiso para desactivarlas y reactivarlas.
_CHANGE_STATE = {
    Rol.TECNICO: Permiso.TECNICOS_GESTIONAR,
    Rol.JEFE_MYPE: Permiso.JEFES_CAMBIAR_ESTADO,
    Rol.TRABAJADOR: Permiso.TRABAJADORES_CAMBIAR_ESTADO,
}

# Lo que declara quien corrige un correo. El sistema no puede comprobarlo: queda en la
# auditoría como declaración suya.
EMAIL_STATEMENT = (
    "Verifiqué la identidad de la persona y el correo anterior estaba mal escrito."
)

# Nombre de usuario generado, como TRAB-X8K92. Sin los caracteres que se confunden.
_USERNAME_ALPHABET = "".join(c for c in TEMPORARY_ALPHABET if not c.islower())
_USERNAME_ATTEMPTS = 10


class AddressNotAvailable(Exception):
    """No existe, está inactiva o es de otro cliente: no se distingue."""

    def __init__(self):
        super().__init__("Alguna dirección no existe o no está activa en ese cliente.")


class MainAddressRequired(Exception):
    def __init__(self):
        super().__init__("Un trabajador necesita una dirección principal activa.")


class IdentityNotConfirmed(Exception):
    """Falta declarar que se verificó la identidad."""

    def __init__(self):
        super().__init__(f"Para corregir el correo, confirma: «{EMAIL_STATEMENT}»")


class NoEmailToCorrect(Exception):
    def __init__(self):
        super().__init__("La cuenta no tiene correo. Aquí no se puede añadir.")


# --- Consultar ---


def _page(session: Session, query, activo: bool | None, limit: int, offset: int):
    if activo is not None:
        query = query.where(Usuario.estado == activo)
    total = session.scalar(select(func.count()).select_from(query.subquery()))
    query = query.order_by(
        func.lower(Usuario.apellidos), func.lower(Usuario.nombres), Usuario.id
    )
    return list(session.scalars(query.limit(limit).offset(offset))), total


def list_technicians(
    session: Session, usuario_id: int, *, activo: bool | None, limit: int, offset: int
) -> tuple[list[Usuario], int]:
    """Técnicos de la proveedora, por apellidos. Solo para el administrador."""
    access = require_permission(session, usuario_id, Permiso.TECNICOS_GESTIONAR)
    query = select(Usuario).where(
        Usuario.rol == Rol.TECNICO,
        Usuario.empresa_proveedora_id == access.empresa_proveedora_id,
    )
    return _page(session, query, activo, limit, offset)


def list_client_users(
    session: Session,
    usuario_id: int,
    client_id: int,
    rol: Rol,
    *,
    activo: bool | None,
    limit: int,
    offset: int,
) -> tuple[list[Usuario], int]:
    """Jefes o trabajadores de un cliente. El jefe solo ve a sus trabajadores."""
    _require_view(session, usuario_id, client_id, rol)
    query = select(Usuario).where(
        Usuario.rol == rol, Usuario.cliente_empresarial_id == client_id
    )
    return _page(session, query, activo, limit, offset)


def _require_view(
    session: Session, usuario_id: int, client_id: int | None, rol: Rol
) -> None:
    if rol is Rol.TECNICO:
        require_permission(session, usuario_id, Permiso.TECNICOS_GESTIONAR)
        return
    access = require_client_access(
        session, usuario_id, cliente_empresarial_id=client_id
    )
    if access.rol is Rol.JEFE_MYPE and rol is not Rol.TRABAJADOR:
        raise AccessDenied


def get_user(session: Session, usuario_id: int, target_id: int) -> Usuario:
    user = session.get(Usuario, target_id)
    if user is None or user.rol == Rol.ADMINISTRADOR_SOPORTE:
        raise AccessDenied
    _require_view(session, usuario_id, user.cliente_empresarial_id, Rol(user.rol))
    if user.rol == Rol.TECNICO:
        actor = session.get_one(Usuario, usuario_id)
        if user.empresa_proveedora_id != actor.empresa_proveedora_id:
            raise AccessDenied
    return user


def list_assignments(
    session: Session, usuario_id: int, target_id: int
) -> list[Asignacion]:
    """Direcciones asignadas a una persona. Primero, la principal."""
    get_user(session, usuario_id, target_id)
    return _assignments(session, target_id)


def _assignments(session: Session, target_id: int) -> list[Asignacion]:
    """Asignaciones vigentes, con su dirección y su RUC ya leídos."""
    return list(
        session.scalars(
            select(Asignacion)
            .join(Asignacion.direccion_ruc)
            .join(DireccionRuc.ruc)
            .options(
                contains_eager(Asignacion.direccion_ruc).contains_eager(
                    DireccionRuc.ruc
                )
            )
            .where(Asignacion.usuario_id == target_id, Asignacion.fecha_fin.is_(None))
            .order_by(Asignacion.es_principal.desc(), Asignacion.id)
            .execution_options(populate_existing=True)
        )
    )


# --- Registrar ---


def _new_username() -> str:
    return "TRAB-" + "".join(secrets.choice(_USERNAME_ALPHABET) for _ in range(5))


def register_user(
    session: Session,
    actor: CurrentSession,
    rol: Rol,
    client_id: int | None,
    *,
    nombres: str,
    apellidos: str,
    correo: str | None,
    telefono: str | None,
    direccion_principal_id: int | None = None,
) -> tuple[Usuario, SecretStr]:
    """Crea una cuenta activa y devuelve su contraseña temporal, que no se guarda.

    La de un jefe o un trabajador nace con su conversación permanente.

    Un trabajador nace con su dirección principal y, si no tiene correo, con un nombre
    de usuario generado.
    """
    permiso = _EDIT[rol]
    # Antes del hash, que tarda: nadie sin permiso debe provocarlo.
    require_permission(
        session, actor.access.usuario_id, permiso, cliente_empresarial_id=client_id
    )
    session.rollback()
    password = generate_temporary_password()
    password_hash = hash_password(password)

    with change(session, actor, permiso, client_id) as current:
        provider = current.access.empresa_proveedora_id if client_id is None else None

        def create(nombre_usuario: str | None) -> Usuario:
            user = Usuario(
                rol=rol,
                empresa_proveedora_id=provider,
                cliente_empresarial_id=client_id,
                nombres=nombres,
                apellidos=apellidos,
                correo=correo,
                nombre_usuario=nombre_usuario,
                telefono=telefono,
                contrasena_hash=password_hash,
                debe_cambiar_contrasena=True,
            )
            session.add(user)
            current.save()
            return user

        if rol is Rol.TRABAJADOR and correo is None:
            user = _with_new_username(session, create)
        else:
            user = create(None)
        session.add(HistorialContrasena(usuario=user, contrasena_hash=password_hash))
        if client_id is not None:
            session.add(Conversacion(usuario=user))
        if rol is Rol.TRABAJADOR:
            _set_addresses(current, user, direccion_principal_id, set())
    return user, password


def _with_new_username(session: Session, create) -> Usuario:
    """Prueba con otro nombre en el caso, muy raro, de que ya exista."""
    for attempt in range(1, _USERNAME_ATTEMPTS + 1):
        try:
            with session.begin_nested():
                return create(_new_username())
        except DuplicateUsername:
            if attempt == _USERNAME_ATTEMPTS:
                raise


# --- Modificar ---


@contextmanager
def _change_user(
    session: Session, actor: CurrentSession, target_id: int, permisos: dict[Rol, Permiso]
) -> Iterator[tuple[Change, Usuario]]:
    """Abre un cambio sobre una cuenta y la reserva.

    permisos indica cuál hace falta según el rol de la cuenta; si no figura, nadie puede.
    """
    row = session.execute(
        select(
            Usuario.rol, Usuario.cliente_empresarial_id, Usuario.empresa_proveedora_id
        ).where(Usuario.id == target_id)
    ).one_or_none()
    if row is None or row.rol not in permisos:
        raise AccessDenied
    permiso, client_id = permisos[Rol(row.rol)], row.cliente_empresarial_id
    if client_id is None:
        # Antes de esperar nada: una cuenta ajena ocupada no debe distinguirse de una que
        # no existe. Si es de un cliente, change() hace lo mismo.
        access = require_permission(session, actor.access.usuario_id, permiso)
        if row.empresa_proveedora_id != access.empresa_proveedora_id:
            raise AccessDenied
        theirs = Usuario.empresa_proveedora_id == access.empresa_proveedora_id
    else:
        theirs = Usuario.cliente_empresarial_id == client_id
    session.rollback()
    with change(session, actor, permiso, client_id) as current:
        current.limit_wait()
        user = session.scalars(
            select(Usuario)
            .where(Usuario.id == target_id, Usuario.rol == row.rol, theirs)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        ).one_or_none()
        if user is None:
            raise AccessDenied
        yield current, user


def change_user(
    session: Session, actor: CurrentSession, target_id: int, values: dict[str, str | None]
) -> Usuario:
    """Cambia los datos indicados: nombres, apellidos o teléfono."""
    with _change_user(session, actor, target_id, _EDIT) as (_, user):
        for column, value in values.items():
            setattr(user, column, value)
    return user


def correct_email(
    session: Session,
    actor: CurrentSession,
    target_id: int,
    correo: str,
    *,
    confirma_identidad: bool,
) -> Usuario:
    """Corrige un correo mal escrito, con sesiones y enlaces cerrados.

    Si la cuenta ya se ha usado, solo puede hacerlo el administrador: si no, quien la
    gestiona podría apoderarse de ella.
    """
    with _change_user(session, actor, target_id, _EDIT) as (current, user):
        # Al recuperar la contraseña la cuenta también se usa, aunque nadie haya
        # iniciado sesión todavía.
        used = user.ultimo_acceso is not None or not user.debe_cambiar_contrasena
        if used and current.access.rol is not Rol.ADMINISTRADOR_SOPORTE:
            raise AccessDenied
        if user.correo is None:
            raise NoEmailToCorrect
        if not confirma_identidad:
            raise IdentityNotConfirmed
        if correo != user.correo:
            previous, user.correo = user.correo, correo
            current.save()
            close_access(
                current,
                [user.id],
                MotivoRevocacion.ADMINISTRATIVA,
                MotivoEnlace.CORREO_CORREGIDO,
            )
            current.record(
                Accion.CORREO_CORREGIDO,
                user,
                valor_anterior=previous,
                valor_nuevo=correo,
                declaracion_responsable=EMAIL_STATEMENT,
            )
    return user


# --- Desactivar y reactivar ---


def deactivate_user(session: Session, actor: CurrentSession, target_id: int) -> Usuario:
    """Suspende una cuenta, cierra sus sesiones y revoca sus enlaces.

    Sus direcciones asignadas se conservan. Lo que atendía un técnico vuelve a la
    bandeja. Si ya estaba inactiva, no hace nada.
    """
    with _change_user(session, actor, target_id, _CHANGE_STATE) as (current, user):
        if user.estado:
            user.estado = False
            if user.rol == Rol.TECNICO:
                release_technician(current, user.id)
            close_access(
                current,
                [user.id],
                MotivoRevocacion.CUENTA_DESACTIVADA,
                MotivoEnlace.CUENTA_DESACTIVADA,
            )
            current.record(Accion.CUENTA_DESACTIVADA, user)
    return user


def reactivate_user(
    session: Session,
    actor: CurrentSession,
    target_id: int,
    *,
    direccion_principal_id: int | None = None,
) -> Usuario:
    """Reactiva una cuenta. No recupera sus sesiones. Si ya estaba activa, no hace nada.

    Un trabajador necesita una dirección principal activa: la que tenía o, si se indica,
    otra, que la sustituye.
    """
    with _change_user(session, actor, target_id, _CHANGE_STATE) as (current, user):
        if not user.estado:
            if user.rol == Rol.TRABAJADOR:
                _ensure_main_address(current, user, direccion_principal_id)
            user.estado = True
            current.record(Accion.CUENTA_REACTIVADA, user)
    return user


def _ensure_main_address(
    current: Change, user: Usuario, direccion_principal_id: int | None
) -> None:
    rows = _assignments(current.session, user.id)
    main = next((row.direccion_ruc for row in rows if row.es_principal), None)
    if direccion_principal_id is not None and (
        main is None or main.id != direccion_principal_id
    ):
        others = {row.direccion_ruc_id for row in rows if not row.es_principal}
        others.discard(direccion_principal_id)
        _set_addresses(current, user, direccion_principal_id, others)
    elif main is None or not (main.estado and main.ruc.estado):
        raise MainAddressRequired


# --- Enlaces de recuperación ---

_RECOVER = dict.fromkeys(_EDIT, Permiso.ENLACES_RECUPERACION_GENERAR)


def generate_link(
    session: Session, actor: CurrentSession, target_id: int
) -> RecoveryLink:
    """Crea un enlace para esa persona y revoca el anterior. Solo el administrador."""
    with _change_user(session, actor, target_id, _RECOVER) as (current, user):
        if not user.estado:
            raise InactiveRecord
        return create_link(
            session,
            user.id,
            current.limit_wait,
            empresa_proveedora_id=current.access.empresa_proveedora_id,
            responsable_id=current.access.usuario_id,
        )


def revoke_link(session: Session, actor: CurrentSession, target_id: int) -> None:
    """Revoca el enlace pendiente, si lo hay. Solo el administrador."""
    with _change_user(session, actor, target_id, _RECOVER) as (current, user):
        revoke_links(
            session,
            [user.id],
            MotivoEnlace.MANUAL,
            current.limit_wait,
            empresa_proveedora_id=current.access.empresa_proveedora_id,
            responsable_id=current.access.usuario_id,
        )


# --- Direcciones asignadas ---


def set_assignments(
    session: Session,
    actor: CurrentSession,
    target_id: int,
    *,
    principal_id: int | None,
    adicionales: set[int],
) -> list[Asignacion]:
    """Sustituye las direcciones de un jefe o de un trabajador por las indicadas."""
    permisos = {Rol.TRABAJADOR: Permiso.ASIGNACIONES_GESTIONAR}
    # El jefe tiene el mismo permiso, pero solo para sus trabajadores. Se decide antes de
    # esperar: la cuenta de otro jefe no debe distinguirse de una que no existe.
    if actor.access.rol is not Rol.JEFE_MYPE:
        permisos[Rol.JEFE_MYPE] = Permiso.ASIGNACIONES_GESTIONAR
    with _change_user(session, actor, target_id, permisos) as (current, user):
        _set_addresses(current, user, principal_id, adicionales)
        current.save()
        rows = _assignments(session, user.id)
    return rows


def _set_addresses(
    current: Change, user: Usuario, principal_id: int | None, adicionales: set[int]
) -> None:
    """Deja vigentes solo esas direcciones, sin tocar las que ya lo estaban igual.

    Las nuevas deben estar activas. Una que ya tenía se conserva aunque su RUC esté
    inactivo: volverá a poder usarse cuando se reactive.
    """
    if principal_id is None and user.rol == Rol.TRABAJADOR:
        raise MainAddressRequired
    wanted = dict.fromkeys(adicionales, False)
    if principal_id is not None:
        wanted[principal_id] = True

    session = current.session
    for row in _assignments(session, user.id):
        if wanted.get(row.direccion_ruc_id) == row.es_principal:
            del wanted[row.direccion_ruc_id]
        else:
            row.fecha_fin = func.clock_timestamp()
    # Antes de crear las nuevas: PostgreSQL no admite dos principales a la vez.
    current.save()

    addresses = session.scalars(
        select(DireccionRuc)
        .join(Ruc)
        .where(
            DireccionRuc.id == func.any(list(wanted)),
            Ruc.cliente_empresarial_id == user.cliente_empresarial_id,
            ADDRESS_IS_ACTIVE,
        )
        .order_by(DireccionRuc.id)
    ).all()
    if len(addresses) != len(wanted):
        raise AddressNotAvailable
    session.add_all(
        Asignacion(usuario=user, direccion_ruc=address, es_principal=wanted[address.id])
        for address in addresses
    )
