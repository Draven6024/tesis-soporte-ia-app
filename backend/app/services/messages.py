"""Mensajes de una conversación o de una incidencia. No se modifican ni se borran."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Incidencia, Mensaje, Usuario
from app.models.incidents import EstadoIncidencia, TipoMensaje
from app.services.cases import (
    STAFF,
    Case,
    NotInAttention,
    find_conversation,
    find_incident,
    open_conversation,
    open_incident,
    own_conversation,
)
from app.services.changes import DuplicateMessage
from app.services.permissions import active_user
from app.services.sessions import CurrentSession


@dataclass(frozen=True)
class MessageView:
    mensaje: Mensaje
    # Vacío si lo escribió la aplicación.
    remitente: Usuario | None


# --- Leer ---


def _list(
    session: Session,
    condition,
    *,
    antes_de: int | None,
    despues_de: int | None,
    limit: int,
) -> tuple[list[MessageView], bool]:
    """Un tramo en orden cronológico, y si quedan más en esa dirección.

    Sin límites, los últimos. Se usa el número del último mensaje visto y no el de una
    página: los que llegan mientras tanto no desplazan a los demás.
    """
    query = (
        select(Mensaje, Usuario)
        .outerjoin(Usuario, Usuario.id == Mensaje.remitente_usuario_id)
        .where(condition)
    )
    if antes_de is not None:
        query = query.where(Mensaje.id < antes_de)
    if despues_de is not None:
        query = query.where(Mensaje.id > despues_de)
    forward = despues_de is not None
    order = Mensaje.id.asc() if forward else Mensaje.id.desc()
    # Uno de más, para saber si quedan.
    rows = session.execute(query.order_by(order).limit(limit + 1)).all()
    found = [MessageView(*row) for row in rows[:limit]]
    return found if forward else found[::-1], len(rows) > limit


def list_conversation_messages(
    session: Session, usuario_id: int, conversation_id: int, **options
) -> tuple[list[MessageView], bool]:
    """Todos los de la conversación permanente, también los de sus incidencias."""
    find_conversation(session, active_user(session, usuario_id), conversation_id)
    return _list(session, Mensaje.conversacion_id == conversation_id, **options)


def list_incident_messages(
    session: Session, usuario_id: int, incident_id: int, **options
) -> tuple[list[MessageView], bool]:
    find_incident(session, active_user(session, usuario_id), incident_id)
    return _list(session, Mensaje.incidencia_id == incident_id, **options)


# --- Enviar ---


def sent_before(
    session: Session, usuario_id: int, identificador_envio: UUID
) -> Mensaje | None:
    """El mensaje que esa persona ya envió con ese identificador, si existe."""
    return session.scalar(
        select(Mensaje).filter_by(
            remitente_usuario_id=usuario_id,
            identificador_envio=identificador_envio,
        )
    )


def add_message(
    case: Case,
    contenido: str,
    identificador_envio: UUID,
    incidencia_id: int | None = None,
) -> Mensaje:
    message = Mensaje(
        conversacion_id=case.conversation.id,
        incidencia_id=incidencia_id,
        remitente_usuario_id=case.access.usuario_id,
        tipo=TipoMensaje.USUARIO,
        contenido=contenido,
        identificador_envio=identificador_envio,
    )
    case.session.add(message)
    case.conversation.fecha_actualizacion = func.clock_timestamp()
    case.save()
    return message


def add_system_message(case: Case, contenido: str, incident: Incidencia) -> None:
    """Lo escribe la aplicación: no tiene remitente."""
    case.session.add(
        Mensaje(
            conversacion_id=case.conversation.id,
            incidencia_id=incident.id,
            tipo=TipoMensaje.SISTEMA,
            contenido=contenido,
        )
    )
    case.conversation.fecha_actualizacion = func.clock_timestamp()


def is_description(session: Session, message: Mensaje) -> bool:
    """Es el primer mensaje de una incidencia: el que se guardó al reportarla."""
    if message.incidencia_id is None:
        return False
    first = select(func.min(Mensaje.id)).where(
        Mensaje.incidencia_id == message.incidencia_id
    )
    return session.scalar(first) == message.id


def _view(case: Case, message: Mensaje) -> MessageView:
    return MessageView(message, case.session.get(Usuario, message.remitente_usuario_id))


def _repeated(case: Case, contenido: str, identificador_envio: UUID) -> Mensaje | None:
    """Si es el mismo envío, el mensaje que ya se guardó. Si es otro, lo rechaza."""
    incident_id = case.incident.id if case.incident else None
    message = sent_before(case.session, case.access.usuario_id, identificador_envio)
    if message is None:
        return None
    sent = (message.conversacion_id, message.incidencia_id, message.contenido)
    # El identificador de un reporte tampoco sirve para un mensaje posterior.
    if sent != (case.conversation.id, incident_id, contenido) or is_description(
        case.session, message
    ):
        raise DuplicateMessage
    return message


def send_to_conversation(
    session: Session,
    actor: CurrentSession,
    conversation_id: int,
    contenido: str,
    identificador_envio: UUID,
) -> MessageView:
    """Un mensaje sin incidencia. Solo lo escribe la persona dueña de la conversación."""
    with open_conversation(session, actor, conversation_id, own_conversation) as case:
        message = _repeated(case, contenido, identificador_envio)
        if message is None:
            message = add_message(case, contenido, identificador_envio)
        return _view(case, message)


def send_to_incident(
    session: Session,
    actor: CurrentSession,
    incident_id: int,
    contenido: str,
    identificador_envio: UUID,
) -> MessageView:
    """Escriben el afectado, su jefe, el técnico responsable y el administrador.

    El personal de soporte, solo cuando alguien ya aceptó atenderla.
    """
    with open_incident(session, actor, incident_id) as case:
        message = _repeated(case, contenido, identificador_envio)
        if message is None:
            case.require_open()
            if (
                case.access.rol in STAFF
                and case.incident.estado == EstadoIncidencia.ABIERTA
            ):
                raise NotInAttention
            message = add_message(case, contenido, identificador_envio, incident_id)
            case.answered()
        return _view(case, message)
