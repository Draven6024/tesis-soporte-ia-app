"""Conversaciones e incidencias: consultarlas, reportar un problema y su historial."""

from dataclasses import dataclass
from enum import StrEnum
from time import monotonic
from uuid import UUID

from sqlalchemy import ColumnElement, Select, and_, exists, false, func, or_, select, true
from sqlalchemy.orm import Session, aliased

from app.models import (
    ClienteEmpresarial,
    Conversacion,
    EventoIncidencia,
    Incidencia,
    Rol,
    Ruc,
    Usuario,
    UsuarioDireccion,
)
from app.models.incidents import EstadoIncidencia, OrigenSolicitud
from app.services import changes
from app.services.cases import (
    STAFF,
    Case,
    conversations_of,
    find_incident,
    incidents_of,
    open_conversation,
    open_incident,
)
from app.services.changes import DuplicateMessage, InactiveRecord
from app.services.deadlines import (
    MOST_AT_ONCE,
    process_deadlines,
    request_attention,
    require_on_time,
)
from app.services.fields import unify
from app.services.history import Evento
from app.services.messages import add_message, is_description, sent_before
from app.services.notifications import Aviso, managers_of, notify
from app.services.permissions import Access, AccessDenied, active_user
from app.services.reservations import limited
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
    # Su RUC y su empresa están activos.
    activa: bool

    @property
    def suspendida(self) -> bool:
        """Por ahora es de solo lectura. Una cerrada no se suspende."""
        row = self.incidencia
        return row.estado != EstadoIncidencia.CERRADA and not (
            self.activa and row.fecha_suspension is None
        )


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
            activa=active and row[3].estado,
        )
        for *row, active in rows
    ]


def view_of(case: Case, incident: Incidencia) -> IncidentView:
    """Para responder después de un cambio, con sus datos ya enviados."""
    case.save()
    query = select(Incidencia).where(Incidencia.id == incident.id)
    (view,) = _views(case.session, case.access, query)
    return view


def matching(
    access: Access, de: DeQuien, ruc_id: int | None, cliente_id: int | None
) -> ColumnElement[bool]:
    """Las que puede leer y cumplen esos filtros. Que venza un plazo no los cambia."""
    conditions = [
        incidents_of(access),
        *_whose(access, de, Incidencia.usuario_afectado_id),
    ]
    if ruc_id is not None:
        conditions.append(Incidencia.ruc_id == ruc_id)
    if cliente_id is not None:
        conditions.append(Incidencia.cliente_empresarial_id == cliente_id)
    return and_(*conditions)


def _in_states(estados: list[EstadoIncidencia]) -> ColumnElement[bool]:
    """Vacío: todos."""
    return Incidencia.estado.in_(estados) if estados else true()


def changes_the_page(
    access: Access,
    reading: ColumnElement[bool],
    estados: list[EstadoIncidencia],
    *,
    limit: int,
    offset: int,
) -> ColumnElement[bool]:
    """Las de reading que, al vencer su plazo, cambiarían esa página del listado.

    Si entran o salen de lo pedido, cambian también el total y las demás páginas. Si
    siguen dentro con otro estado, solo importan las que se muestran.
    """
    asked = set(estados or EstadoIncidencia)
    shown = (
        select(Incidencia.id)
        .where(reading, _in_states(estados))
        .order_by(Incidencia.id.desc())
        .limit(limit)
        .offset(offset)
        .correlate(None)
    )
    # Cada plazo, con el estado que deja y el que pone.
    deadlines = [
        (
            Incidencia.fecha_limite_confirmacion,
            EstadoIncidencia.RESUELTA in asked,
            EstadoIncidencia.CERRADA in asked,
        ),
        (
            Incidencia.fecha_limite_respuesta,
            EstadoIncidencia.EN_ATENCION in asked,
            # El técnico deja de ser su responsable: ya no la ve en ningún estado.
            EstadoIncidencia.ABIERTA in asked and access.rol is not Rol.TECNICO,
        ),
    ]
    affected = []
    for deadline, before, after in deadlines:
        if before and after:
            affected.append(and_(deadline.is_not(None), Incidencia.id.in_(shown)))
        elif before or after:
            affected.append(deadline.is_not(None))
    return and_(reading, or_(false(), *affected))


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
    conditions = [matching(access, de, ruc_id, cliente_id), _in_states(estados)]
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
    atención, que la lleva a la bandeja. Repetir el mismo envío no crea otra: también
    sirve si se corta la conexión al confirmar y no se sabe si se guardó.
    """
    # Uno solo para todas las esperas: conexiones, consultas, plazos vencidos y reserva.
    # La confirmación que ya empezó puede terminar después.
    until = monotonic() + changes.CHANGE_WAIT
    with limited(session, until):
        return _report(
            session,
            actor,
            ruc_id,
            descripcion,
            identificador_envio,
            usuario_afectado_id,
            confirma_nueva,
            until,
        )


def _report(
    session: Session,
    actor: CurrentSession,
    ruc_id: int,
    descripcion: str,
    identificador_envio: UUID,
    usuario_afectado_id: int | None,
    confirma_nueva: bool,
    until: float,
) -> IncidentView:
    access = active_user(session, actor.access.usuario_id)
    found = _conversation_to_report(session, access, usuario_afectado_id)
    conversation_id = found.id
    # Antes de esperar, para que un RUC ajeno no ocupe la conversación.
    if not _is_ruc_of(session, found.cliente_empresarial_id, ruc_id):
        raise RucNotAvailable
    sent = sent_before(session, access.usuario_id, identificador_envio)
    repeated_id = sent and sent.incidencia_id
    session.rollback()
    same_problem = and_(
        Incidencia.conversacion_id == conversation_id, Incidencia.ruc_id == ruc_id
    )
    # Lo que se cerró al vencer no es un duplicado. Quedarse sin respuesta no la cierra.
    may_close = and_(same_problem, Incidencia.fecha_limite_confirmacion.is_not(None))
    if repeated_id is not None:
        # Se responde con esa incidencia y su estado: importan sus dos plazos.
        expiring = and_(same_problem, Incidencia.id == repeated_id)
    else:
        expiring = None if confirma_nueva else may_close
    if expiring is not None:
        # Se guardan aparte: corresponden aunque después haya que repetir el reporte.
        process_deadlines(session, expiring, limit=MOST_AT_ONCE, until=until)
    with open_conversation(session, actor, conversation_id, until=until) as case:
        if (repeated := _reported_before(case, ruc_id, descripcion, identificador_envio)):
            same = Incidencia.id == repeated.id
            require_on_time(session, same, case.now)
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
            require_on_time(session, may_close, case.now)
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
        request_attention(
            session, [incident], OrigenSolicitud.REPORTE, access.usuario_id
        )
        return view_of(case, incident)


def _reported_before(
    case: Case, ruc_id: int, descripcion: str, identificador_envio: UUID
) -> Incidencia | None:
    """La incidencia que ya creó ese mismo envío. Si era para otra cosa, lo rechaza."""
    message = sent_before(case.session, case.access.usuario_id, identificador_envio)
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
