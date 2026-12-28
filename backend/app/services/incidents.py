"""Conversaciones e incidencias: consultarlas, reportar un problema y su historial."""

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from sqlalchemy import Select, and_, exists, func, select
from sqlalchemy.orm import Session, aliased

from app.models import (
    ClienteEmpresarial,
    Conversacion,
    EventoIncidencia,
    Incidencia,
    Rol,
    Ruc,
    SolicitudAtencion,
    Usuario,
    UsuarioDireccion,
)
from app.models.incidents import EstadoIncidencia, OrigenSolicitud
from app.services.cases import (
    STAFF,
    Case,
    Evento,
    conversations_of,
    find_incident,
    incidents_of,
    open_conversation,
    open_incident,
)
from app.services.changes import DuplicateMessage, InactiveRecord
from app.services.fields import unify
from app.services.messages import add_message, is_description, sent_before
from app.services.notifications import Aviso, managers_of, notify, support_team
from app.services.permissions import Access, AccessDenied, active_user
from app.services.sessions import CurrentSession

# Título provisional: el comienzo de la descripción.
TITLE_LENGTH = 80


class DeQuien(StrEnum):
    """Qué parte de lo que alcanza quiere ver."""

    TODAS = "TODAS"
    MIAS = "MIAS"
    TRABAJADORES = "TRABAJADORES"


class RucNotAvailable(Exception):
    """No existe, está inactivo o es de otro cliente: no se distingue."""

    def __init__(self):
        super().__init__("Ese RUC no existe o no está activo en tu empresa.")


class PossibleDuplicates(Exception):
    """Aviso: puede ser un problema ya reportado. Decide la persona, nunca el sistema."""

    def __init__(self, incidencias: list[Incidencia]):
        self.incidencias = incidencias
        super().__init__(
            "Ya hay incidencias sin cerrar de la misma persona y RUC. Continúa en una de"
            " ellas o confirma que es un problema nuevo."
        )


@dataclass(frozen=True)
class IncidentView:
    """Una incidencia con las personas y el RUC que se muestran con ella."""

    incidencia: Incidencia
    afectado: Usuario
    creado_por: Usuario
    ruc: Ruc
    responsable: Usuario | None
    # Quien la consulta es personal de soporte: ve también los datos internos.
    para_soporte: bool
    # Por ahora es de solo lectura: su RUC o su empresa están inactivos.
    suspendida: bool


# --- Consultar ---


def _whose(access: Access, de: DeQuien, owner) -> list:
    """Condición sobre el dueño de la conversación, que es también el afectado."""
    if de is DeQuien.MIAS:
        return [owner == access.usuario_id]
    if de is DeQuien.TRABAJADORES:
        workers = select(Usuario.id).where(Usuario.rol == Rol.TRABAJADOR)
        return [owner.in_(workers)]
    return []


def list_conversations(
    session: Session,
    usuario_id: int,
    *,
    de: DeQuien,
    cliente_id: int | None,
    limit: int,
    offset: int,
) -> tuple[list[tuple[Conversacion, Usuario]], int]:
    """Las que puede leer, con la última actividad primero. Un técnico, ninguna."""
    access = active_user(session, usuario_id)
    if access.rol is Rol.TECNICO:
        raise AccessDenied
    conditions = [
        conversations_of(access),
        *_whose(access, de, Conversacion.usuario_id),
    ]
    if cliente_id is not None:
        conditions.append(Conversacion.cliente_empresarial_id == cliente_id)
    total = session.scalar(select(func.count(Conversacion.id)).where(*conditions))
    rows = session.execute(
        select(Conversacion, Usuario)
        .join(Usuario, Usuario.id == Conversacion.usuario_id)
        .where(*conditions)
        .order_by(Conversacion.fecha_actualizacion.desc(), Conversacion.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return [tuple(row) for row in rows], total


def _views(session: Session, access: Access, query: Select) -> list[IncidentView]:
    """query selecciona las incidencias, ya ordenadas."""
    affected, author, responsible = (aliased(Usuario) for _ in range(3))
    rows = session.execute(
        query.join(affected, affected.id == Incidencia.usuario_afectado_id)
        .join(author, author.id == Incidencia.creado_por_usuario_id)
        .join(Ruc, Ruc.id == Incidencia.ruc_id)
        .join(
            ClienteEmpresarial,
            ClienteEmpresarial.id == Incidencia.cliente_empresarial_id,
        )
        .outerjoin(responsible, responsible.id == Incidencia.tecnico_responsable_id)
        .add_columns(affected, author, Ruc, responsible, ClienteEmpresarial.estado)
    )
    return [
        IncidentView(
            *row,
            para_soporte=access.rol in STAFF,
            suspendida=row[0].estado != EstadoIncidencia.CERRADA
            and not (active and row[3].estado and row[0].fecha_suspension is None),
        )
        for *row, active in rows
    ]


def view_of(case: Case, incident: Incidencia) -> IncidentView:
    """Para responder después de un cambio, con sus datos ya enviados."""
    case.save()
    query = select(Incidencia).where(Incidencia.id == incident.id)
    (view,) = _views(case.session, case.access, query)
    return view


def list_incidents(
    session: Session,
    usuario_id: int,
    *,
    de: DeQuien,
    estados: list[EstadoIncidencia],
    ruc_id: int | None,
    cliente_id: int | None,
    limit: int,
    offset: int,
) -> tuple[list[IncidentView], int]:
    """Las que puede leer, de la más reciente a la más antigua."""
    access = active_user(session, usuario_id)
    conditions = [
        incidents_of(access),
        *_whose(access, de, Incidencia.usuario_afectado_id),
    ]
    if estados:
        conditions.append(Incidencia.estado.in_(estados))
    if ruc_id is not None:
        conditions.append(Incidencia.ruc_id == ruc_id)
    if cliente_id is not None:
        conditions.append(Incidencia.cliente_empresarial_id == cliente_id)
    total = session.scalar(select(func.count(Incidencia.id)).where(*conditions))
    query = (
        select(Incidencia)
        .where(*conditions)
        .order_by(Incidencia.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return _views(session, access, query), total


def get_incident(session: Session, usuario_id: int, incident_id: int) -> IncidentView:
    access = active_user(session, usuario_id)
    query = select(Incidencia).where(Incidencia.id == incident_id, incidents_of(access))
    views = _views(session, access, query)
    if not views:
        raise AccessDenied
    return views[0]


def list_events(
    session: Session, usuario_id: int, incident_id: int, *, limit: int, offset: int
) -> tuple[list[tuple[EventoIncidencia, Usuario | None]], int]:
    """Historial interno, en orden. El cliente no lo ve: contiene las asignaciones."""
    access = active_user(session, usuario_id)
    if access.rol not in STAFF:
        raise AccessDenied
    find_incident(session, access, incident_id)
    condition = EventoIncidencia.incidencia_id == incident_id
    total = session.scalar(select(func.count(EventoIncidencia.id)).where(condition))
    rows = session.execute(
        select(EventoIncidencia, Usuario)
        .outerjoin(Usuario, Usuario.id == EventoIncidencia.usuario_id)
        .where(condition)
        .order_by(EventoIncidencia.id)
        .limit(limit)
        .offset(offset)
    )
    return [tuple(row) for row in rows], total


# --- Reportar ---


def _conversation_to_report(
    session: Session, access: Access, usuario_afectado_id: int | None
) -> Conversacion:
    """La de la persona afectada: uno mismo o, si es jefe, uno de sus trabajadores."""
    if access.rol in STAFF:
        raise AccessDenied
    conversation = session.scalar(
        select(Conversacion).where(
            Conversacion.usuario_id == (usuario_afectado_id or access.usuario_id),
            conversations_of(access),
        )
    )
    if conversation is None:
        raise AccessDenied
    return conversation


def list_rucs_to_report(
    session: Session, usuario_id: int, usuario_afectado_id: int | None
) -> list[tuple[Ruc, bool]]:
    """RUC activos de su empresa. Primero, el de la dirección principal del afectado."""
    access = active_user(session, usuario_id)
    conversation = _conversation_to_report(session, access, usuario_afectado_id)
    suggested = exists().where(
        and_(
            UsuarioDireccion.ruc_id == Ruc.id,
            UsuarioDireccion.usuario_id == conversation.usuario_id,
            UsuarioDireccion.es_principal,
            UsuarioDireccion.fecha_fin.is_(None),
        )
    )
    rows = session.execute(
        select(Ruc, suggested)
        .where(
            Ruc.cliente_empresarial_id == conversation.cliente_empresarial_id, Ruc.estado
        )
        .order_by(suggested.desc(), func.lower(Ruc.razon_social), Ruc.id)
    )
    return [tuple(row) for row in rows]


def provisional_title(descripcion: str) -> str:
    """El comienzo de la descripción, en una línea y sin cortar una palabra."""
    text = " ".join(unify(descripcion).split())
    if len(text) <= TITLE_LENGTH:
        return text
    start = text[: TITLE_LENGTH - 1]
    if text[TITLE_LENGTH - 1] != " " and " " in start:
        start = start.rsplit(" ", 1)[0]
    return start.rstrip() + "…"


def _is_ruc_of(session: Session, client_id: int, ruc_id: int, *conditions) -> bool:
    query = select(Ruc.id).where(
        Ruc.id == ruc_id, Ruc.cliente_empresarial_id == client_id, *conditions
    )
    return session.scalar(query) is not None


def report_incident(
    session: Session,
    actor: CurrentSession,
    *,
    ruc_id: int,
    descripcion: str,
    identificador_envio: UUID,
    usuario_afectado_id: int | None = None,
    confirma_nueva: bool = False,
) -> IncidentView:
    """Registra un problema propio o, si es jefe, de uno de sus trabajadores.

    La descripción queda íntegra como primer mensaje. Se crea también la solicitud de
    atención, que la lleva a la bandeja. Repetir el mismo envío no crea otra.
    """
    access = active_user(session, actor.access.usuario_id)
    found = _conversation_to_report(session, access, usuario_afectado_id)
    conversation_id = found.id
    # Antes de esperar, para que un RUC ajeno no ocupe la conversación.
    if not _is_ruc_of(session, found.cliente_empresarial_id, ruc_id):
        raise RucNotAvailable
    with open_conversation(session, actor, conversation_id) as case:
        if (repeated := _reported_before(case, ruc_id, descripcion, identificador_envio)):
            return view_of(case, repeated)

        conversation = case.conversation
        affected_id = conversation.usuario_id
        # Con el cliente reservado, ni la cuenta ni el RUC pueden cambiar de estado.
        affected = session.get_one(Usuario, affected_id, populate_existing=True)
        if not affected.estado:
            raise InactiveRecord
        if not _is_ruc_of(
            session, conversation.cliente_empresarial_id, ruc_id, Ruc.estado
        ):
            raise RucNotAvailable
        if not confirma_nueva:
            _refuse_possible_duplicates(session, affected_id, ruc_id)

        access = case.access
        incident = Incidencia(
            empresa_proveedora_id=access.empresa_proveedora_id,
            cliente_empresarial_id=conversation.cliente_empresarial_id,
            conversacion_id=conversation.id,
            ruc_id=ruc_id,
            usuario_afectado_id=affected_id,
            creado_por_usuario_id=access.usuario_id,
            titulo=provisional_title(descripcion),
        )
        session.add(incident)
        case.save()
        add_message(case, descripcion, identificador_envio, incident.id)
        case.note(Evento.REPORTADA, incident)
        if access.rol is Rol.JEFE_MYPE:
            if affected_id != access.usuario_id:
                notify(
                    session,
                    Aviso.INCIDENCIA_EN_TU_NOMBRE,
                    [affected_id],
                    incidencia_id=incident.id,
                )
        else:
            notify(
                session,
                Aviso.INCIDENCIA_DE_TRABAJADOR,
                managers_of(conversation.cliente_empresarial_id),
                incidencia_id=incident.id,
            )
        request_attention(case, incident, OrigenSolicitud.REPORTE)
        return view_of(case, incident)


def _reported_before(
    case: Case, ruc_id: int, descripcion: str, identificador_envio: UUID
) -> Incidencia | None:
    """La incidencia que ya creó ese mismo envío. Si era para otra cosa, lo rechaza."""
    message = sent_before(case, identificador_envio)
    if message is None:
        return None
    if (
        message.conversacion_id != case.conversation.id
        or message.contenido != descripcion
        or not is_description(case.session, message)
    ):
        raise DuplicateMessage
    incident = case.session.get_one(Incidencia, message.incidencia_id)
    if incident.ruc_id != ruc_id:
        raise DuplicateMessage
    return incident


def _refuse_possible_duplicates(session: Session, affected_id: int, ruc_id: int) -> None:
    found = session.scalars(
        select(Incidencia)
        .where(
            Incidencia.usuario_afectado_id == affected_id,
            Incidencia.ruc_id == ruc_id,
            Incidencia.estado != EstadoIncidencia.CERRADA,
        )
        .order_by(Incidencia.id.desc())
    ).all()
    if found:
        # Fuera de la sesión, para poder mostrarlas después de deshacer el cambio.
        session.expunge_all()
        raise PossibleDuplicates(list(found))


def request_attention(case: Case, incident: Incidencia, origen: OrigenSolicitud) -> None:
    """Pide un técnico: deja la incidencia en la bandeja y avisa al equipo de soporte."""
    # La que devuelve el sistema no tiene solicitante.
    author = None if origen is OrigenSolicitud.DEVOLUCION else case.access.usuario_id
    case.session.add(
        SolicitudAtencion(
            incidencia_id=incident.id,
            empresa_proveedora_id=incident.empresa_proveedora_id,
            solicitada_por_usuario_id=author,
            origen=origen,
        )
    )
    case.note(Evento.ATENCION_SOLICITADA, incident, origen=origen)
    notify(
        case.session,
        Aviso.INCIDENCIA_EN_BANDEJA,
        support_team(incident.empresa_proveedora_id),
        incidencia_id=incident.id,
    )


# --- Corregir ---


def change_title(
    session: Session, actor: CurrentSession, incident_id: int, titulo: str
) -> IncidentView:
    """Lo corrigen el técnico responsable o el administrador. La descripción no cambia."""
    if actor.access.rol not in STAFF:
        raise AccessDenied
    with open_incident(session, actor, incident_id) as case:
        case.require_open()
        if case.incident.titulo != titulo:
            case.incident.titulo = titulo
            case.note(Evento.TITULO_CORREGIDO)
        return view_of(case, case.incident)
