"""Resolver, confirmar y evaluar, «El problema continúa» y reabrir (6.7 y 12)."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, or_, select, union
from sqlalchemy.orm import Session

from app.models import (
    AsignacionIncidencia,
    EvaluacionIncidencia,
    EvaluacionTecnico,
    EventoIncidencia,
    Incidencia,
    Mensaje,
    Usuario,
)
from app.models.incidents import (
    EstadoAsignacion,
    EstadoIncidencia,
    MotivoCierre,
    MotivoFin,
    OrigenAsignacion,
    OrigenSolicitud,
)
from app.services.cases import STAFF, Case, NotInAttention, incidents_of, open_incident
from app.services.changes import InactiveRecord
from app.services.deadlines import (
    TO_ANSWER,
    TO_CONFIRM,
    cancel_pending_transfer,
    finish_assignment,
    open_again,
    request_attention,
    return_to_tray,
)
from app.services.history import Evento
from app.services.incidents import IncidentView, view_of
from app.services.notifications import Aviso, notify
from app.services.permissions import Access, AccessDenied
from app.services.sessions import CurrentSession


class NotResolved(Exception):
    def __init__(self):
        super().__init__("Esa solución ya no está por confirmar.")


class AnswerFirst(Exception):
    def __init__(self):
        super().__init__(
            "El cliente la reabrió y espera tu respuesta. Antes de resolverla, escríbele"
            " o registra una intervención."
        )


class CannotReopen(Exception):
    def __init__(self):
        super().__init__(
            "Solo se puede reabrir si se cerró por falta de confirmación. Si el problema"
            " volvió, repórtalo como uno nuevo."
        )


def _attended_by(access: Access) -> ColumnElement[bool]:
    """Las suyas y, para un administrador, las que todavía no tienen responsable."""
    responsible = Incidencia.tecnico_responsable_id
    return incidents_of(access) & or_(
        responsible.is_(None), responsible == access.usuario_id
    )


def resolve_incident(
    session: Session,
    actor: CurrentSession,
    incident_id: int,
    identificador_envio: UUID,
) -> IncidentView:
    """La marca su responsable. El cliente tiene 48 horas exactas para confirmar.

    Repetir el mismo envío no la resuelve otra vez, aunque el cliente ya haya dicho que
    el problema continúa.
    """
    if actor.access.rol not in STAFF:
        raise AccessDenied
    with open_incident(session, actor, incident_id, reach=_attended_by) as case:
        incident = case.incident
        sent = select(EventoIncidencia.id).where(
            EventoIncidencia.incidencia_id == incident.id,
            EventoIncidencia.usuario_id == case.access.usuario_id,
            EventoIncidencia.tipo == Evento.RESUELTA,
            EventoIncidencia.detalle["identificador_envio"].astext
            == str(identificador_envio),
        )
        if session.scalar(sent) is not None:
            return view_of(case, incident)
        case.require_open()
        if incident.estado != EstadoIncidencia.EN_ATENCION:
            raise NotInAttention
        if incident.espera_respuesta:
            raise AnswerFirst
        cancel_pending_transfer(session, incident, case.access.usuario_id)
        incident.estado = EstadoIncidencia.RESUELTA
        incident.fecha_resolucion = case.now
        incident.fecha_limite_confirmacion = incident.fecha_resolucion + TO_CONFIRM
        case.note(Evento.RESUELTA, identificador_envio=str(identificador_envio))
        notify(
            session,
            Aviso.INCIDENCIA_RESUELTA,
            [incident.usuario_afectado_id, incident.creado_por_usuario_id],
            incidencia_id=incident.id,
        )
        return view_of(case, incident)


def _require_resolved(case: Case, fecha_resolucion: datetime) -> None:
    """Hay una solución por confirmar, y es la que vio quien responde."""
    case.require_open()
    if (
        case.incident.estado != EstadoIncidencia.RESUELTA
        or case.incident.fecha_resolucion != fecha_resolucion
    ):
        raise NotResolved


def confirm_incident(
    session: Session,
    actor: CurrentSession,
    incident_id: int,
    calificacion: int,
    *,
    fecha_resolucion: datetime,
) -> IncidentView:
    """La cierra y guarda las estrellas. Basta con el afectado o con su jefe."""
    if actor.access.rol in STAFF:
        raise AccessDenied
    with open_incident(session, actor, incident_id) as case:
        incident, me = case.incident, case.access.usuario_id
        previous = session.scalar(
            select(EvaluacionIncidencia).filter_by(incidencia_id=incident.id)
        )
        if (
            previous
            and (previous.usuario_id, previous.calificacion) == (me, calificacion)
            and incident.fecha_resolucion == fecha_resolucion
        ):
            # Repitió la petición por un corte de red.
            return view_of(case, incident)
        _require_resolved(case, fecha_resolucion)
        now = case.now
        incident.estado = EstadoIncidencia.CERRADA
        incident.motivo_cierre = MotivoCierre.CONFIRMADA
        incident.fecha_cierre = now
        incident.fecha_limite_confirmacion = None
        finish_assignment(session, incident, MotivoFin.CIERRE, now)
        rating = EvaluacionIncidencia(
            incidencia_id=incident.id,
            empresa_proveedora_id=incident.empresa_proveedora_id,
            usuario_id=me,
            calificacion=calificacion,
        )
        session.add(rating)
        case.save()
        session.add_all(
            EvaluacionTecnico(
                evaluacion_incidencia_id=rating.id,
                empresa_proveedora_id=incident.empresa_proveedora_id,
                tecnico_usuario_id=id,
            )
            for id in _participants(session, incident)
        )
        case.note(Evento.CONFIRMADA)
        notify(
            session,
            Aviso.INCIDENCIA_CONFIRMADA,
            [incident.tecnico_responsable_id],
            incidencia_id=incident.id,
        )
        return view_of(case, incident)


def _participants(session: Session, incident: Incidencia) -> list[int]:
    """El personal de soporte que escribió o registró una intervención (12).

    Aceptarla no basta, y el saludo automático no lo escribe una persona.
    """
    wrote = select(Mensaje.remitente_usuario_id).where(
        Mensaje.incidencia_id == incident.id
    )
    intervened = select(EventoIncidencia.usuario_id).where(
        EventoIncidencia.incidencia_id == incident.id,
        EventoIncidencia.tipo == Evento.INTERVENCION,
    )
    return list(
        session.scalars(
            select(Usuario.id)
            .where(
                Usuario.id.in_(union(wrote, intervened)),
                Usuario.empresa_proveedora_id == incident.empresa_proveedora_id,
            )
            .order_by(Usuario.id)
        )
    )


def _is_active(session: Session, technician_id: int) -> bool:
    return session.scalar(select(Usuario.estado).where(Usuario.id == technician_id))


def continue_incident(
    session: Session,
    actor: CurrentSession,
    incident_id: int,
    *,
    fecha_resolucion: datetime,
) -> IncidentView:
    """«El problema continúa»: sigue con su técnico o, si no está activo, a la bandeja."""
    if actor.access.rol in STAFF:
        raise AccessDenied
    with open_incident(session, actor, incident_id, keep_responsible=True) as case:
        _require_resolved(case, fecha_resolucion)
        incident = case.incident
        case.note(Evento.PROBLEMA_CONTINUA)
        technician = incident.tecnico_responsable_id
        if _is_active(session, technician):
            open_again(incident, technician)
            notify(
                session,
                Aviso.PROBLEMA_CONTINUA,
                [technician],
                incidencia_id=incident.id,
            )
        else:
            return_to_tray(
                session,
                incident,
                MotivoFin.TECNICO_DESACTIVADO,
                case.now,
            )
        return view_of(case, incident)


def reopen_incident(
    session: Session,
    actor: CurrentSession,
    incident_id: int,
    *,
    fecha_cierre: datetime,
) -> IncidentView:
    """La pide el cliente si se cerró sola. Su técnico tiene 2 horas para responder.

    fecha_cierre es la del cierre que vio: una petición atrasada no vale para otro.
    """
    if actor.access.rol in STAFF:
        raise AccessDenied
    with open_incident(session, actor, incident_id, keep_responsible=True) as case:
        incident = case.incident
        if (
            incident.motivo_cierre != MotivoCierre.FALTA_DE_CONFIRMACION
            or incident.fecha_cierre != fecha_cierre
        ):
            raise CannotReopen
        case.require_active_ruc()
        if not _is_active(session, incident.usuario_afectado_id):
            raise InactiveRecord
        technician = incident.tecnico_responsable_id
        if not _is_active(session, technician):
            technician = None
        open_again(incident, technician)
        case.note(Evento.REABIERTA)
        if technician is None:
            request_attention(
                session, incident, OrigenSolicitud.REAPERTURA, case.access.usuario_id
            )
            return view_of(case, incident)
        now = case.now
        session.add(
            AsignacionIncidencia(
                incidencia_id=incident.id,
                empresa_proveedora_id=incident.empresa_proveedora_id,
                tecnico_usuario_id=technician,
                origen=OrigenAsignacion.REAPERTURA,
                estado=EstadoAsignacion.VIGENTE,
                fecha_creacion=now,
                fecha_inicio=now,
            )
        )
        incident.espera_respuesta = True
        incident.fecha_limite_respuesta = now + TO_ANSWER
        notify(
            session,
            Aviso.INCIDENCIA_REABIERTA,
            [technician],
            incidencia_id=incident.id,
            when=now,
        )
        return view_of(case, incident)
