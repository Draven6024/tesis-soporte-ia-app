"""Permisos por rol: cuáles existen, comprobarlos y cambiarlos.

Los permisos vigentes se leen de PostgreSQL en cada operación. No se guardan en
memoria ni viajarán en el token de acceso: un cambio afecta a la operación siguiente.
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import (
    ClienteEmpresarial,
    EmpresaProveedora,
    PermisoRol,
    Rol,
    Usuario,
)
from app.services.audit import Accion, record_activity


class Permiso(StrEnum):
    """Permisos que comprueba el backend. Se guardan con este nombre."""

    CLIENTES_CONSULTAR = "CLIENTES_CONSULTAR"
    CLIENTES_REGISTRAR = "CLIENTES_REGISTRAR"
    CLIENTES_MODIFICAR = "CLIENTES_MODIFICAR"
    CLIENTES_CAMBIAR_ESTADO = "CLIENTES_CAMBIAR_ESTADO"
    RUC_REGISTRAR_MODIFICAR = "RUC_REGISTRAR_MODIFICAR"
    # Además del anterior, para corregir el número de un RUC que ya tiene incidencias.
    RUC_CORREGIR_CON_INCIDENCIAS = "RUC_CORREGIR_CON_INCIDENCIAS"
    RUC_CAMBIAR_ESTADO = "RUC_CAMBIAR_ESTADO"
    DIRECCIONES_REGISTRAR_MODIFICAR = "DIRECCIONES_REGISTRAR_MODIFICAR"
    DIRECCIONES_CAMBIAR_ESTADO = "DIRECCIONES_CAMBIAR_ESTADO"
    JEFES_REGISTRAR_MODIFICAR = "JEFES_REGISTRAR_MODIFICAR"
    JEFES_CAMBIAR_ESTADO = "JEFES_CAMBIAR_ESTADO"
    TRABAJADORES_REGISTRAR_MODIFICAR = "TRABAJADORES_REGISTRAR_MODIFICAR"
    TRABAJADORES_CAMBIAR_ESTADO = "TRABAJADORES_CAMBIAR_ESTADO"
    ASIGNACIONES_GESTIONAR = "ASIGNACIONES_GESTIONAR"

    # Exclusivos del administrador: ningún otro rol puede recibirlos.
    PERMISOS_GESTIONAR = "PERMISOS_GESTIONAR"
    TECNICOS_GESTIONAR = "TECNICOS_GESTIONAR"
    ENLACES_RECUPERACION_GENERAR = "ENLACES_RECUPERACION_GENERAR"


ADMIN_ONLY = frozenset(
    {
        Permiso.PERMISOS_GESTIONAR,
        Permiso.TECNICOS_GESTIONAR,
        Permiso.ENLACES_RECUPERACION_GENERAR,
    }
)

# Lo que el administrador puede habilitar o no. Al crear una proveedora quedan
# habilitados, salvo DISABLED_BY_DEFAULT. Lo que no figura aquí no se puede cambiar: ni
# los límites de un rol, ni sus funciones básicas, ni nada del administrador, que tiene
# siempre todos.
CONFIGURABLE: dict[Rol, frozenset[Permiso]] = {
    Rol.TECNICO: frozenset(Permiso) - ADMIN_ONLY,
    Rol.JEFE_MYPE: frozenset(
        {
            Permiso.TRABAJADORES_REGISTRAR_MODIFICAR,
            Permiso.TRABAJADORES_CAMBIAR_ESTADO,
            Permiso.ASIGNACIONES_GESTIONAR,
        }
    ),
    Rol.TRABAJADOR: frozenset(),
}

DISABLED_BY_DEFAULT = frozenset({Permiso.RUC_CORREGIR_CON_INCIDENCIAS})

# Se ejercen sobre toda la proveedora. Los demás actúan sobre un cliente concreto.
PROVIDER_WIDE = ADMIN_ONLY | {Permiso.CLIENTES_CONSULTAR, Permiso.CLIENTES_REGISTRAR}


class AccessDenied(Exception):
    """Operación no autorizada.

    El mensaje es siempre el mismo: no revela si la cuenta está inactiva, si falta el
    permiso o si el cliente existe en otra proveedora.
    """

    def __init__(self):
        super().__init__("No tienes autorización para realizar esta operación.")


class PermissionNotConfigurable(ValueError):
    """El permiso no se puede cambiar para ese rol."""

    def __init__(self, rol: Rol, permiso: Permiso):
        super().__init__(f"El permiso {permiso} no es configurable para {rol}.")


class PermissionsNotInitialized(RuntimeError):
    """Falta la fila de un permiso configurable: la proveedora se creó incompleta."""


@dataclass(frozen=True)
class Access:
    """Quién actúa y hasta dónde llega. Las consultas deben limitarse a esto."""

    usuario_id: int
    rol: Rol
    empresa_proveedora_id: int
    # Vacío para el personal de soporte, que alcanza a todos los clientes de su
    # proveedora.
    cliente_empresarial_id: int | None
    # Con una contraseña temporal pendiente, la API solo permite cambiarla.
    debe_cambiar_contrasena: bool


# Proveedora de un usuario: la suya o, si es de un cliente, la de ese cliente.
_PROVIDER_ID = func.coalesce(
    Usuario.empresa_proveedora_id, ClienteEmpresarial.empresa_proveedora_id
)


def provider_of(session: Session, usuario_id: int) -> int:
    """Proveedora de un usuario, aunque alguno de los dos esté inactivo."""
    return session.scalars(
        select(_PROVIDER_ID)
        .select_from(Usuario)
        .outerjoin(Usuario.cliente_empresarial)
        .where(Usuario.id == usuario_id)
    ).one()


def active_user(session: Session, usuario_id: int, *, lock: bool = False) -> Access:
    """Datos actuales del usuario. Rechaza a los inexistentes y a los inactivos.

    También a los de un cliente o una proveedora inactivos, cuyo acceso está suspendido.
    Con lock, nadie puede desactivar al usuario hasta que termine la transacción.
    """
    # Se piden columnas y no el objeto Usuario: la sesión podría devolver uno que ya
    # tuviera en memoria, con datos anteriores.
    query = (
        select(
            Usuario.rol,
            _PROVIDER_ID,
            Usuario.cliente_empresarial_id,
            Usuario.debe_cambiar_contrasena,
        )
        .outerjoin(Usuario.cliente_empresarial)
        .join(EmpresaProveedora, EmpresaProveedora.id == _PROVIDER_ID)
        .where(
            Usuario.id == usuario_id,
            Usuario.estado,
            EmpresaProveedora.estado,
            or_(Usuario.cliente_empresarial_id.is_(None), ClienteEmpresarial.estado),
        )
    )
    if lock:
        query = query.with_for_update(read=True, of=Usuario)
    row = session.execute(query).one_or_none()
    if row is None:
        raise AccessDenied
    rol, provider, client, temporary = row
    return Access(usuario_id, Rol(rol), provider, client, temporary)


def _lock_active_provider(session: Session, provider_id: int) -> None:
    """Impide que la proveedora se suspenda hasta que termine la transacción.

    Si se está suspendiendo en ese momento, espera y después rechaza la operación.
    """
    query = (
        select(EmpresaProveedora.id)
        .where(EmpresaProveedora.id == provider_id, EmpresaProveedora.estado)
        .with_for_update(read=True)
    )
    if session.scalar(query) is None:
        raise AccessDenied


def lock_active_organizations(
    session: Session, access: Access, limit_wait: Callable[[], None]
) -> None:
    """Impide suspender a la proveedora y al cliente hasta que termine la transacción.

    Si alguno se está suspendiendo, espera y después rechaza la operación. Hay que
    llamarla antes de reservar al usuario, y comprobarlo a él después. limit_wait es la
    función de reserved().
    """
    limit_wait()
    _lock_active_provider(session, access.empresa_proveedora_id)
    if access.cliente_empresarial_id is not None:
        limit_wait()
        query = (
            select(ClienteEmpresarial.id)
            .where(
                ClienteEmpresarial.id == access.cliente_empresarial_id,
                ClienteEmpresarial.estado,
            )
            .with_for_update(read=True)
        )
        if session.scalar(query) is None:
            raise AccessDenied


def _is_granted(
    session: Session, access: Access, permiso: Permiso, *, lock: bool = False
) -> bool:
    """Con lock, nadie puede retirar el permiso hasta que termine la transacción."""
    if access.rol is Rol.ADMINISTRADOR_SOPORTE:
        return True
    # También descarta una fila escrita por error en la tabla.
    if permiso not in CONFIGURABLE[access.rol]:
        return False

    needed = {permiso}
    if access.rol is Rol.TECNICO:
        # Sin poder consultar los clientes, sus demás permisos no tienen efecto.
        needed.add(Permiso.CLIENTES_CONSULTAR)
    query = select(PermisoRol.permiso).where(
        PermisoRol.empresa_proveedora_id == access.empresa_proveedora_id,
        PermisoRol.rol == access.rol,
        PermisoRol.permiso.in_(needed),
        PermisoRol.habilitado,
    )
    if lock:
        query = query.with_for_update(read=True)
    # Si falta una fila, el permiso está denegado.
    return needed <= set(session.scalars(query))


def require_also(
    session: Session,
    access: Access,
    permiso: Permiso,
    limit_wait: Callable[[], None] | None = None,
) -> None:
    """Exige otro permiso además del general; si no, AccessDenied.

    Con limit_wait, dentro de un cambio ya reservado: nadie puede retirarlo hasta que
    termine. Sin ella solo se consulta, para no esperar en vano.
    """
    if limit_wait is not None:
        limit_wait()
    if not _is_granted(session, access, permiso, lock=limit_wait is not None):
        raise AccessDenied


def _can_reach_client(session: Session, access: Access, client_id: int) -> bool:
    if access.cliente_empresarial_id is not None:
        return client_id == access.cliente_empresarial_id
    query = select(ClienteEmpresarial.id).where(
        ClienteEmpresarial.id == client_id,
        ClienteEmpresarial.empresa_proveedora_id == access.empresa_proveedora_id,
    )
    return session.scalar(query) is not None


def require_permission(
    session: Session,
    usuario_id: int,
    permiso: Permiso,
    *,
    cliente_empresarial_id: int | None = None,
) -> Access:
    """Exige que el usuario pueda hacer algo ahora mismo; si no, AccessDenied.

    Si el permiso se ejerce sobre un cliente, hay que indicar cuál: así no se puede
    olvidar comprobar que sea de su proveedora o, para un jefe, su propia empresa.
    """
    if cliente_empresarial_id is None and permiso not in PROVIDER_WIDE:
        raise ValueError(f"{permiso} exige indicar el cliente.")

    access = active_user(session, usuario_id)
    if not _is_granted(session, access, permiso):
        raise AccessDenied
    if cliente_empresarial_id is not None and not _can_reach_client(
        session, access, cliente_empresarial_id
    ):
        raise AccessDenied
    return access


def require_client_access(
    session: Session, usuario_id: int, *, cliente_empresarial_id: int | None = None
) -> Access:
    """Exige poder consultar los datos de los clientes o, si se indica, los de uno.

    El jefe siempre puede ver los de su empresa: no es un permiso configurable.
    """
    access = active_user(session, usuario_id)
    if access.rol is not Rol.JEFE_MYPE and not _is_granted(
        session, access, Permiso.CLIENTES_CONSULTAR
    ):
        raise AccessDenied
    if cliente_empresarial_id is not None and not _can_reach_client(
        session, access, cliente_empresarial_id
    ):
        raise AccessDenied
    return access


def lock_for_change(
    session: Session,
    usuario_id: int,
    permiso: Permiso,
    limit_wait: Callable[[], None],
    *,
    cliente_empresarial_id: int | None = None,
) -> tuple[Access, ClienteEmpresarial | None]:
    """Reserva lo necesario para un cambio y comprueba el permiso después de esperar.

    Orden de los bloqueos: proveedora, cliente, usuario y sus permisos. Quien llama
    bloquea lo demás después. Con otro orden, dos operaciones podrían esperarse la una a
    la otra. Retirar un permiso espera a las operaciones que ya lo están usando.

    Al reservar el cliente, los cambios de todo lo suyo se hacen de uno en uno.
    limit_wait es la función de reserved().
    """
    provider_id = active_user(session, usuario_id).empresa_proveedora_id
    limit_wait()
    _lock_active_provider(session, provider_id)
    client = None
    if cliente_empresarial_id is not None:
        limit_wait()
        client = session.scalar(
            select(ClienteEmpresarial)
            .where(
                ClienteEmpresarial.id == cliente_empresarial_id,
                ClienteEmpresarial.empresa_proveedora_id == provider_id,
            )
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    # Se lee otra vez: pudo cambiar mientras se esperaba.
    limit_wait()
    access = active_user(session, usuario_id, lock=True)
    limit_wait()
    if access.empresa_proveedora_id != provider_id or not _is_granted(
        session, access, permiso, lock=True
    ):
        raise AccessDenied
    if cliente_empresarial_id is not None and (
        client is None or not _can_reach_client(session, access, client.id)
    ):
        raise AccessDenied
    return access, client


def lock_for_attention(
    session: Session, usuario_id: int, client_id: int, limit_wait: Callable[[], None]
) -> tuple[Access, bool]:
    """Reserva lo necesario para trabajar con las incidencias de un cliente.

    Mismo orden que lock_for_change, pero el cliente queda compartido: sus usuarios no se
    esperan entre sí. No comprueba permisos: atender es una función básica. Devuelve
    también si el cliente está activo; lo que alcanza cada persona lo decide quien llama.
    """
    provider_id = active_user(session, usuario_id).empresa_proveedora_id
    limit_wait()
    _lock_active_provider(session, provider_id)
    limit_wait()
    active = session.scalar(
        select(ClienteEmpresarial.estado)
        .where(
            ClienteEmpresarial.id == client_id,
            ClienteEmpresarial.empresa_proveedora_id == provider_id,
        )
        .with_for_update(read=True)
    )
    limit_wait()
    # Se lee otra vez: pudo cambiar mientras se esperaba.
    access = active_user(session, usuario_id, lock=True)
    if access.empresa_proveedora_id != provider_id or active is None:
        raise AccessDenied
    return access, active


def create_default_permissions(session: Session, empresa_proveedora_id: int) -> None:
    """Crea los permisos de una proveedora nueva, con su valor inicial."""
    session.add_all(
        PermisoRol(
            empresa_proveedora_id=empresa_proveedora_id,
            rol=rol,
            permiso=permiso,
            habilitado=permiso not in DISABLED_BY_DEFAULT,
        )
        for rol, permisos in CONFIGURABLE.items()
        for permiso in sorted(permisos)
    )
    session.flush()


def list_role_permissions(
    session: Session, usuario_id: int
) -> list[tuple[Rol, Permiso, bool]]:
    """Permisos configurables de la proveedora del administrador, y si están habilitados.

    Muestra lo que se aplica de verdad: si falta una fila, el permiso está denegado.
    """
    admin = require_permission(session, usuario_id, Permiso.PERMISOS_GESTIONAR)
    rows = session.execute(
        select(PermisoRol.rol, PermisoRol.permiso).where(
            PermisoRol.empresa_proveedora_id == admin.empresa_proveedora_id,
            PermisoRol.habilitado,
        )
    )
    enabled = {tuple(row) for row in rows}
    return [
        (rol, permiso, (rol, permiso) in enabled)
        for rol in CONFIGURABLE
        for permiso in Permiso
        if permiso in CONFIGURABLE[rol]
    ]


def change_role_permission(
    session: Session,
    usuario_id: int,
    *,
    rol: Rol,
    permiso: Permiso,
    habilitado: bool,
    limit_wait: Callable[[], None] = lambda: None,
) -> bool:
    """Habilita o deshabilita un permiso de un rol y lo anota en la auditoría.

    La proveedora es siempre la del administrador que actúa: no se puede indicar otra.
    Devuelve False, sin anotar nada, si el permiso ya tenía ese valor.

    No confirma los cambios: el cambio y su anotación pertenecen a la transacción de
    quien llama, y se guardan o se descartan juntos. limit_wait es la función de
    reserved(): sin ella, las esperas no tienen límite.
    """
    # Si algo falla entre el cambio y su anotación, se deshacen ambos, aunque quien
    # llama capture el error y confirme el resto de su trabajo.
    with session.begin_nested():
        admin, _ = lock_for_change(
            session, usuario_id, Permiso.PERMISOS_GESTIONAR, limit_wait
        )
        if permiso not in CONFIGURABLE.get(rol, frozenset()):
            raise PermissionNotConfigurable(rol, permiso)

        # Con la fila bloqueada, el valor anterior es el real aunque otro administrador
        # la cambie a la vez. populate_existing descarta lo que hubiera en memoria.
        limit_wait()
        row = session.scalar(
            select(PermisoRol)
            .where(
                PermisoRol.empresa_proveedora_id == admin.empresa_proveedora_id,
                PermisoRol.rol == rol,
                PermisoRol.permiso == permiso,
            )
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise PermissionsNotInitialized(f"Falta el permiso {permiso} de {rol}.")
        if row.habilitado == habilitado:
            return False

        previous, row.habilitado = row.habilitado, habilitado
        record_activity(
            session,
            empresa_proveedora_id=admin.empresa_proveedora_id,
            usuario_id=admin.usuario_id,
            accion=Accion.PERMISO_MODIFICADO,
            entidad=PermisoRol.__tablename__,
            entidad_id=row.id,
            detalle={
                "rol": rol,
                "permiso": permiso,
                "valor_anterior": previous,
                "valor_nuevo": habilitado,
            },
        )
        return True
