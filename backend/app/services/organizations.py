"""Clientes, RUC y direcciones: registrar, consultar, modificar y cambiar su estado.

Las funciones que registran o modifican confirman ellas mismas, todo o nada, y deben
llamarse sin otros cambios pendientes. Reciben textos ya validados con fields.py.

Un cliente siempre nace con un RUC, y un RUC, con una dirección. Un registro inactivo es
de solo lectura, igual que todo lo que contiene.

Un cliente, un RUC o una dirección ajenos reciben la misma respuesta que uno inexistente.
"""

from dataclasses import dataclass

from sqlalchemy import Select, and_, func, not_, select
from sqlalchemy.orm import Session

from app.models import (
    ClienteEmpresarial,
    DireccionRuc,
    EmpresaProveedora,
    Incidencia,
    Ruc,
    Usuario,
    UsuarioDireccion,
)
from app.services.audit import Accion
from app.services.changes import Change, InactiveRecord, change
from app.services.permissions import (
    Access,
    AccessDenied,
    Permiso,
    active_user,
    require_also,
    require_client_access,
)
from app.services.recovery import MotivoEnlace, close_access
from app.services.sessions import CurrentSession, MotivoRevocacion
from app.services.suspension import restore, suspend

# Lo que declara el responsable al corregir un número de RUC. El sistema no puede
# comprobarlo: queda en la auditoría como declaración suya.
CORRECTION_STATEMENT = (
    "El número anterior tenía un error y el RUC sigue siendo de la misma entidad."
)

# Una dirección está activa si lo están ella y su RUC. Al desactivar el RUC no se
# modifican las suyas: así, al reactivarlo, cada una recupera su estado.
ADDRESS_IS_ACTIVE = and_(DireccionRuc.estado, Ruc.estado)


class OwnRuc(Exception):
    """Una proveedora no puede ser cliente de sí misma."""

    def __init__(self):
        super().__init__("Ese número es el RUC de tu propia empresa.")


class CorrectionNotConfirmed(Exception):
    """Falta declarar que el cambio de número corrige un error."""

    def __init__(self):
        super().__init__(f"Para cambiar el número, confirma: «{CORRECTION_STATEMENT}»")


class UsersAffected(Exception):
    """Es la dirección principal de personas activas. Lleva quiénes son."""

    def __init__(self, usuarios: list[Usuario]):
        self.usuarios = usuarios
        super().__init__(
            "Es la dirección principal de usuarios activos. Antes hay que asignarles"
            " otra o desactivarlos."
        )


class LastAddress(Exception):
    def __init__(self):
        super().__init__("Es la última dirección activa de un RUC activo.")


class LastRucNotConfirmed(Exception):
    """Aviso: hay que confirmarlo para continuar."""

    def __init__(self):
        super().__init__(
            "Es el último RUC activo del cliente, que no podrá registrar nuevas"
            " incidencias. Confírmalo para continuar."
        )


@dataclass(frozen=True)
class NewRuc:
    """Un RUC con su primera dirección."""

    numero_ruc: str
    razon_social: str
    direccion: str


# --- Consultar ---


def _page(
    session: Session, query: Select, limit: int, offset: int
) -> tuple[list, int]:
    total = session.scalar(select(func.count()).select_from(query.subquery()))
    return list(session.scalars(query.limit(limit).offset(offset))), total


def _only(query: Select, condition, activo: bool | None) -> Select:
    """Filtra por estado, si se pide."""
    if activo is None:
        return query
    return query.where(condition if activo else not_(condition))


def list_clients(
    session: Session, usuario_id: int, *, activo: bool | None, limit: int, offset: int
) -> tuple[list[ClienteEmpresarial], int]:
    """Clientes de la proveedora, por nombre. El jefe solo ve el suyo."""
    access = require_client_access(session, usuario_id)
    query = select(ClienteEmpresarial).where(
        ClienteEmpresarial.empresa_proveedora_id == access.empresa_proveedora_id
    )
    if access.cliente_empresarial_id is not None:
        query = query.where(ClienteEmpresarial.id == access.cliente_empresarial_id)
    query = _only(query, ClienteEmpresarial.estado, activo).order_by(
        func.lower(ClienteEmpresarial.nombre), ClienteEmpresarial.id
    )
    return _page(session, query, limit, offset)


def get_client(
    session: Session, usuario_id: int, client_id: int
) -> ClienteEmpresarial:
    require_client_access(session, usuario_id, cliente_empresarial_id=client_id)
    return session.get_one(ClienteEmpresarial, client_id)


def list_rucs(
    session: Session,
    usuario_id: int,
    client_id: int,
    *,
    activo: bool | None,
    limit: int,
    offset: int,
) -> tuple[list[Ruc], int]:
    """RUC de un cliente, en el orden en que se registraron."""
    require_client_access(session, usuario_id, cliente_empresarial_id=client_id)
    query = select(Ruc).where(Ruc.cliente_empresarial_id == client_id)
    query = _only(query, Ruc.estado, activo).order_by(Ruc.id)
    return _page(session, query, limit, offset)


def list_addresses(
    session: Session,
    usuario_id: int,
    ruc_id: int,
    *,
    activo: bool | None,
    limit: int,
    offset: int,
) -> tuple[list[DireccionRuc], bool, int]:
    """Direcciones de un RUC, si ese RUC está activo, y cuántas son en total."""
    ruc = session.get(Ruc, ruc_id)
    if ruc is None:
        raise AccessDenied
    require_client_access(
        session, usuario_id, cliente_empresarial_id=ruc.cliente_empresarial_id
    )
    query = select(DireccionRuc).join(Ruc).where(DireccionRuc.ruc_id == ruc_id)
    query = _only(query, ADDRESS_IS_ACTIVE, activo).order_by(DireccionRuc.id)
    rows, total = _page(session, query, limit, offset)
    return rows, ruc.estado, total


# --- Registrar y modificar ---


def _refuse_own_ruc(session: Session, access: Access, number: str) -> None:
    own = select(EmpresaProveedora.ruc).where(
        EmpresaProveedora.id == access.empresa_proveedora_id
    )
    if session.scalar(own) == number:
        raise OwnRuc


def _add_ruc(
    current: Change, client: ClienteEmpresarial, data: NewRuc
) -> tuple[Ruc, DireccionRuc]:
    session = current.session
    _refuse_own_ruc(session, current.access, data.numero_ruc)
    ruc = Ruc(
        cliente_empresarial=client,
        numero_ruc=data.numero_ruc,
        razon_social=data.razon_social,
    )
    session.add(ruc)
    current.save()
    address = DireccionRuc(ruc=ruc, direccion=data.direccion)
    session.add(address)
    return ruc, address


def register_client(
    session: Session,
    actor: CurrentSession,
    *,
    nombre: str,
    correo: str,
    telefono: str | None,
    ruc: NewRuc,
) -> tuple[ClienteEmpresarial, Ruc, DireccionRuc]:
    """Crea un cliente con su primer RUC y la primera dirección de este."""
    with change(session, actor, Permiso.CLIENTES_REGISTRAR) as current:
        client = ClienteEmpresarial(
            empresa_proveedora_id=current.access.empresa_proveedora_id,
            nombre=nombre,
            correo=correo,
            telefono=telefono,
        )
        session.add(client)
        current.save()
        first_ruc, address = _add_ruc(current, client, ruc)
    return client, first_ruc, address


def change_client(
    session: Session, actor: CurrentSession, client_id: int, values: dict[str, str | None]
) -> ClienteEmpresarial:
    """Cambia los datos indicados: nombre, correo o teléfono."""
    with change(session, actor, Permiso.CLIENTES_MODIFICAR, client_id) as current:
        for column, value in values.items():
            setattr(current.client, column, value)
    return current.client


def register_ruc(
    session: Session, actor: CurrentSession, client_id: int, data: NewRuc
) -> tuple[Ruc, DireccionRuc]:
    """Añade a un cliente un RUC con su primera dirección."""
    permiso = Permiso.RUC_REGISTRAR_MODIFICAR
    with change(session, actor, permiso, client_id) as current:
        return _add_ruc(current, current.client, data)


def _client_of(session: Session, query: Select) -> int:
    """Cliente de un RUC o de una dirección. Quien llama comprueba si le corresponde."""
    client_id = session.scalar(query)
    session.rollback()
    if client_id is None:
        raise AccessDenied
    return client_id


def _client_of_ruc(session: Session, ruc_id: int) -> int:
    return _client_of(
        session, select(Ruc.cliente_empresarial_id).where(Ruc.id == ruc_id)
    )


def _client_of_address(session: Session, address_id: int) -> int:
    return _client_of(
        session,
        select(Ruc.cliente_empresarial_id)
        .join(DireccionRuc)
        .where(DireccionRuc.id == address_id),
    )


def _has_incidents(session: Session, ruc_id: int) -> bool:
    query = select(Incidencia.id).where(Incidencia.ruc_id == ruc_id).limit(1)
    return session.scalar(query) is not None


def change_ruc(
    session: Session,
    actor: CurrentSession,
    ruc_id: int,
    *,
    razon_social: str | None = None,
    numero_ruc: str | None = None,
    confirma_correccion: bool = False,
) -> Ruc:
    """Cambia la razón social o corrige el número, si estaba mal escrito.

    Corregir el número exige declarar CORRECTION_STATEMENT y se anota en la auditoría.
    Si el RUC ya tiene incidencias, un técnico necesita además un permiso específico. Las
    incidencias y sus mensajes no cambian.
    None significa que ese dato no cambia.
    """
    client_id = _client_of_ruc(session, ruc_id)
    extra = Permiso.RUC_CORREGIR_CON_INCIDENCIAS
    if (
        numero_ruc is not None
        and numero_ruc != session.get_one(Ruc, ruc_id).numero_ruc
        and _has_incidents(session, ruc_id)
    ):
        # Antes de esperar, para que nadie ocupe al cliente sin poder terminar.
        require_also(session, active_user(session, actor.access.usuario_id), extra)
    session.rollback()
    permiso = Permiso.RUC_REGISTRAR_MODIFICAR
    with change(session, actor, permiso, client_id) as current:
        # Con el cliente reservado, nadie más puede cambiar sus RUC.
        ruc = session.get_one(Ruc, ruc_id, populate_existing=True)
        if not ruc.estado:
            raise InactiveRecord
        if razon_social is not None:
            ruc.razon_social = razon_social
        if numero_ruc is not None and numero_ruc != ruc.numero_ruc:
            # Con el cliente reservado, tampoco puede registrarse otra entretanto.
            used = _has_incidents(session, ruc_id)
            if used:
                require_also(session, current.access, extra, current.limit_wait)
            if not confirma_correccion:
                raise CorrectionNotConfirmed
            _refuse_own_ruc(session, current.access, numero_ruc)
            previous, ruc.numero_ruc = ruc.numero_ruc, numero_ruc
            current.save()
            current.record(
                Accion.RUC_CORREGIDO,
                ruc,
                valor_anterior=previous,
                valor_nuevo=numero_ruc,
                **({"tenia_incidencias": True} if used else {}),
                declaracion_responsable=CORRECTION_STATEMENT,
            )
    return ruc


def register_address(
    session: Session, actor: CurrentSession, ruc_id: int, direccion: str
) -> DireccionRuc:
    client_id = _client_of_ruc(session, ruc_id)
    permiso = Permiso.DIRECCIONES_REGISTRAR_MODIFICAR
    with change(session, actor, permiso, client_id):
        ruc = session.get_one(Ruc, ruc_id, populate_existing=True)
        if not ruc.estado:
            raise InactiveRecord
        address = DireccionRuc(ruc=ruc, direccion=direccion)
        session.add(address)
    return address


def change_address(
    session: Session, actor: CurrentSession, address_id: int, direccion: str
) -> DireccionRuc:
    """Corrige el texto. Un local nuevo se registra como otra dirección."""
    client_id = _client_of_address(session, address_id)
    permiso = Permiso.DIRECCIONES_REGISTRAR_MODIFICAR
    with change(session, actor, permiso, client_id):
        address = session.scalars(
            select(DireccionRuc)
            .join(Ruc)
            .where(DireccionRuc.id == address_id, ADDRESS_IS_ACTIVE)
            .execution_options(populate_existing=True)
        ).one_or_none()
        if address is None:
            raise InactiveRecord
        address.direccion = direccion
    return address


# --- Desactivar y reactivar ---
#
# Repetir una operación no hace nada ni se vuelve a anotar.


def change_client_state(
    session: Session, actor: CurrentSession, client_id: int, *, activo: bool
) -> ClienteEmpresarial:
    """Suspende o reactiva a un cliente.

    Al suspenderlo se cierran todas las sesiones de sus usuarios y se revocan sus
    enlaces. Sus cuentas, RUC y direcciones conservan su estado. Sus incidencias se
    suspenden y se recuperan con él.
    """
    with change(
        session,
        actor,
        Permiso.CLIENTES_CAMBIAR_ESTADO,
        client_id,
        even_if_inactive=True,
    ) as current:
        client = current.client
        if client.estado != activo:
            if not activo:
                suspend(current)
            client.estado = activo
            if activo:
                restore(current)
            else:
                users = select(Usuario.id).filter_by(cliente_empresarial_id=client.id)
                close_access(
                    current,
                    list(session.scalars(users)),
                    MotivoRevocacion.ADMINISTRATIVA,
                    MotivoEnlace.CLIENTE_DESACTIVADO,
                )
            current.record(
                Accion.CLIENTE_REACTIVADO if activo else Accion.CLIENTE_DESACTIVADO,
                client,
            )
    return client


def change_ruc_state(
    session: Session,
    actor: CurrentSession,
    ruc_id: int,
    *,
    activo: bool,
    confirma_ultimo_ruc: bool = False,
) -> Ruc:
    """Desactiva o reactiva un RUC, y con él sus direcciones y sus incidencias."""
    client_id = _client_of_ruc(session, ruc_id)
    permiso = Permiso.RUC_CAMBIAR_ESTADO
    with change(session, actor, permiso, client_id) as current:
        ruc = session.get_one(Ruc, ruc_id, populate_existing=True)
        if ruc.estado != activo:
            if not activo:
                _refuse_if_main_address(session, DireccionRuc.ruc_id == ruc_id)
                others = select(Ruc.id).where(
                    Ruc.cliente_empresarial_id == client_id, Ruc.estado, Ruc.id != ruc_id
                )
                if not confirma_ultimo_ruc and session.scalar(others.limit(1)) is None:
                    raise LastRucNotConfirmed
                suspend(current, ruc_id)
            ruc.estado = activo
            if activo:
                restore(current, ruc_id)
            current.record(
                Accion.RUC_REACTIVADO if activo else Accion.RUC_DESACTIVADO, ruc
            )
    return ruc


def change_address_state(
    session: Session, actor: CurrentSession, address_id: int, *, activo: bool
) -> DireccionRuc:
    """Desactiva o reactiva una dirección. Las asignaciones se conservan."""
    client_id = _client_of_address(session, address_id)
    permiso = Permiso.DIRECCIONES_CAMBIAR_ESTADO
    with change(session, actor, permiso, client_id) as current:
        address = session.get_one(DireccionRuc, address_id, populate_existing=True)
        ruc = session.get_one(Ruc, address.ruc_id, populate_existing=True)
        if not ruc.estado:
            raise InactiveRecord
        if address.estado != activo:
            if not activo:
                others = select(DireccionRuc.id).where(
                    DireccionRuc.ruc_id == ruc.id,
                    DireccionRuc.estado,
                    DireccionRuc.id != address_id,
                )
                if session.scalar(others.limit(1)) is None:
                    raise LastAddress
                _refuse_if_main_address(session, DireccionRuc.id == address_id)
            address.estado = activo
            current.record(
                Accion.DIRECCION_REACTIVADA if activo else Accion.DIRECCION_DESACTIVADA,
                address,
            )
    return address


def _refuse_if_main_address(session: Session, condition) -> None:
    """Rechaza si alguna de esas direcciones es la principal de un usuario activo.

    Con el cliente reservado, nadie puede asignarla ni reactivar a nadie entretanto.
    """
    affected = session.scalars(
        select(Usuario)
        .join(UsuarioDireccion, UsuarioDireccion.usuario_id == Usuario.id)
        .join(DireccionRuc, DireccionRuc.id == UsuarioDireccion.direccion_ruc_id)
        .where(
            condition,
            UsuarioDireccion.es_principal,
            UsuarioDireccion.fecha_fin.is_(None),
            Usuario.estado,
        )
        .order_by(func.lower(Usuario.apellidos), Usuario.id)
    ).all()
    if affected:
        # Fuera de la sesión, para poder mostrarlos después de deshacer el cambio.
        session.expunge_all()
        raise UsersAffected(list(affected))
