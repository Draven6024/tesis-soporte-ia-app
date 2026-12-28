"""Atención de las incidencias: bandeja común, reservas, derivaciones e intervenciones.

Una incidencia tiene como máximo un responsable. Quien todavía no la ha aceptado solo
conoce su número y desde cuándo espera. Todo se hace con la incidencia reservada: si dos
personas la aceptan a la vez, gana una y la otra recibe un aviso.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    ColumnElement,
    Select,
    and_,
    exists,
    func,
    literal,
    select,
    union_all,
)
from sqlalchemy.orm import Session, aliased

from app.models import (
    AsignacionIncidencia,
    ClienteEmpresarial,
    DerivacionIncidencia,
    DireccionRuc,
    Incidencia,
    Rol,
    Ruc,
    SolicitudAtencion,
    Usuario,
    UsuarioDireccion,
)
from app.models.incidents import (
    EstadoAsignacion,
    EstadoDerivacion,
    EstadoIncidencia,
    EstadoSolicitud,
    MotivoFin,
    OrigenAsignacion,
    OrigenSolicitud,
    Prioridad,
)
from app.services.cases import (
    STAFF,
    Case,
    Evento,
    NotInAttention,
    SuspendedIncident,
    TechnicianNotAvailable,
    find_incident,
    incidents_of_provider,
    open_incident,
)
from app.services.changes import InactiveRecord
from app.services.incidents import IncidentView, request_attention, view_of
from app.services.messages import add_system_message
from app.services.notifications import Aviso, notify, support_team
from app.services.permissions import Access, AccessDenied, active_user
from app.services.sessions import CurrentSession


class NotAvailable(Exception):
    def __init__(self):
        super().__init__(
            "Esta incidencia ya no está disponible: alguien la atiende, está reservada o"
            " se suspendió."
        )


class NoLongerPending(Exception):
    def __init__(self):
        super().__init__("Ya no está pendiente: se respondió o se canceló.")


class PendingTransfer(Exception):
    def __init__(self):
        super().__init__("Ya hay una derivación pendiente. Cancélala para pedir otra.")


class AwaitingConfirmation(Exception):
    def __init__(self):
        super().__init__(
            "Hay una solución por confirmar. Confírmala o indica que el problema"
            " continúa."
        )


def _staff(session: Session, usuario_id: int) -> Access:
    access = active_user(session, usuario_id)
    if access.rol not in STAFF:
        raise AccessDenied
    return access


# --- Consultar antes de aceptar ---


class TipoPendiente(StrEnum):
    ASIGNACION = "ASIGNACION"
    DERIVACION = "DERIVACION"


def _not_suspended() -> list:
    return [
        Incidencia.fecha_suspension.is_(None),
        exists().where(Ruc.id == Incidencia.ruc_id, Ruc.estado),
        exists().where(
            ClienteEmpresarial.id == Incidencia.cliente_empresarial_id,
            ClienteEmpresarial.estado,
        ),
    ]


def _is_waiting() -> ColumnElement[bool]:
    """Abierta, con una solicitud pendiente y sin suspender."""
    return and_(
        Incidencia.estado == EstadoIncidencia.ABIERTA,
        # La bandeja también las consulta: aquí solo viene de fuera la incidencia.
        exists()
        .where(
            SolicitudAtencion.incidencia_id == Incidencia.id,
            SolicitudAtencion.estado == EstadoSolicitud.PENDIENTE,
        )
        .correlate(Incidencia),
        *_not_suspended(),
    )


def list_tray(
    session: Session, usuario_id: int, *, limit: int, offset: int
) -> tuple[list[tuple[int, datetime]], int]:
    """Lo que espera a un técnico: número y desde cuándo. Primero, lo más antiguo."""
    access = _staff(session, usuario_id)
    reserved = exists().where(
        AsignacionIncidencia.incidencia_id == Incidencia.id,
        AsignacionIncidencia.estado == EstadoAsignacion.PENDIENTE,
    )
    query = (
        select(Incidencia.id, SolicitudAtencion.fecha_creacion)
        .join(SolicitudAtencion, SolicitudAtencion.incidencia_id == Incidencia.id)
        .where(
            incidents_of_provider(access),
            SolicitudAtencion.estado == EstadoSolicitud.PENDIENTE,
            ~reserved,
            _is_waiting(),
        )
    )
    total = session.scalar(select(func.count()).select_from(query.subquery()))
    rows = session.execute(
        query.order_by(SolicitudAtencion.fecha_creacion, Incidencia.id)
        .limit(limit)
        .offset(offset)
    )
    return [tuple(row) for row in rows], total


def list_pending_for(
    session: Session, usuario_id: int, *, limit: int, offset: int
) -> tuple[list[tuple[str, int, int, datetime]], int]:
    """Las reservas y las derivaciones que esperan la respuesta de quien consulta.

    De cada una: tipo, número de la oferta, número de la incidencia y fecha.
    """
    access = _staff(session, usuario_id)

    def waiting(kind, table, person, state):
        return (
            select(
                literal(kind.value).label("tipo"),
                table.id.label("oferta_id"),
                Incidencia.id.label("incidencia_id"),
                table.fecha_creacion.label("fecha"),
            )
            .join(Incidencia, Incidencia.id == table.incidencia_id)
            .where(
                incidents_of_provider(access),
                person == access.usuario_id,
                table.estado == state,
                *_not_suspended(),
            )
        )

    found = union_all(
        waiting(
            TipoPendiente.ASIGNACION,
            AsignacionIncidencia,
            AsignacionIncidencia.tecnico_usuario_id,
            EstadoAsignacion.PENDIENTE,
        ),
        waiting(
            TipoPendiente.DERIVACION,
            DerivacionIncidencia,
            DerivacionIncidencia.destino_usuario_id,
            EstadoDerivacion.PENDIENTE,
        ),
    ).subquery()
    total = session.scalar(select(func.count()).select_from(found))
    rows = session.execute(
        select(found)
        .order_by(found.c.fecha, found.c.incidencia_id)
        .limit(limit)
        .offset(offset)
    )
    return [tuple(row) for row in rows], total


def list_colleagues(session: Session, usuario_id: int) -> list[Usuario]:
    """A quién se puede derivar o asignar: los demás técnicos activos (M9)."""
    access = _staff(session, usuario_id)
    return list(
        session.scalars(
            support_team(access.empresa_proveedora_id, Rol.TECNICO)
            .with_only_columns(Usuario)
            .where(Usuario.id != access.usuario_id)
            .order_by(Usuario.apellidos, Usuario.nombres, Usuario.id)
        )
    )


# --- Consultar una incidencia que se atiende ---


@dataclass(frozen=True)
class AffectedPerson:
    """Los datos del panel lateral (8.1)."""

    usuario: Usuario
    # Cada una, con su RUC. La principal va primero.
    direcciones: list[tuple[UsuarioDireccion, DireccionRuc, Ruc]]


def get_affected_person(
    session: Session, usuario_id: int, incident_id: int
) -> AffectedPerson:
    access = _staff(session, usuario_id)
    incident = find_incident(session, access, incident_id)
    rows = session.execute(
        select(UsuarioDireccion, DireccionRuc, Ruc)
        .join(DireccionRuc, DireccionRuc.id == UsuarioDireccion.direccion_ruc_id)
        .join(Ruc, Ruc.id == DireccionRuc.ruc_id)
        .where(
            UsuarioDireccion.usuario_id == incident.usuario_afectado_id,
            UsuarioDireccion.fecha_fin.is_(None),
        )
        .order_by(UsuarioDireccion.es_principal.desc(), UsuarioDireccion.id)
    )
    return AffectedPerson(
        session.get_one(Usuario, incident.usuario_afectado_id),
        [tuple(row) for row in rows],
    )


@dataclass(frozen=True)
class AttentionHistory:
    # Cada una, con su técnico.
    asignaciones: list[tuple[AsignacionIncidencia, Usuario]]
    # Cada una, con el técnico de origen y el de destino.
    derivaciones: list[tuple[DerivacionIncidencia, Usuario, Usuario]]


def get_attention_history(
    session: Session, usuario_id: int, incident_id: int
) -> AttentionHistory:
    """Quién la atendió, las reservas y las derivaciones. En orden."""
    find_incident(session, _staff(session, usuario_id), incident_id)
    assignments = session.execute(
        select(AsignacionIncidencia, Usuario)
        .join(Usuario, Usuario.id == AsignacionIncidencia.tecnico_usuario_id)
        .where(AsignacionIncidencia.incidencia_id == incident_id)
        .order_by(AsignacionIncidencia.id)
    )
    origin, destination = aliased(Usuario), aliased(Usuario)
    transfers = session.execute(
        select(DerivacionIncidencia, origin, destination)
        .join(origin, origin.id == DerivacionIncidencia.origen_usuario_id)
        .join(destination, destination.id == DerivacionIncidencia.destino_usuario_id)
        .where(DerivacionIncidencia.incidencia_id == incident_id)
        .order_by(DerivacionIncidencia.id)
    )
    return AttentionHistory(
        [tuple(row) for row in assignments], [tuple(row) for row in transfers]
    )


# --- Pedir un técnico ---


def ask_for_technician(
    session: Session, actor: CurrentSession, incident_id: int
) -> IncidentView:
    """«Hablar con un técnico» desde una incidencia. Si ya se pidió, no hace nada."""
    if actor.access.rol in STAFF:
        raise AccessDenied
    with open_incident(session, actor, incident_id) as case:
        case.require_open()
        incident = case.incident
        if incident.estado == EstadoIncidencia.RESUELTA:
            raise AwaitingConfirmation
        if incident.estado == EstadoIncidencia.ABIERTA and not _request(case):
            request_attention(case, incident, OrigenSolicitud.CLIENTE)
        return view_of(case, incident)


def _request(case: Case) -> SolicitudAtencion | None:
    """La solicitud que espera a un técnico."""
    return case.session.scalar(
        select(SolicitudAtencion).filter_by(
            incidencia_id=case.incident.id, estado=EstadoSolicitud.PENDIENTE
        )
    )


# --- Aceptar ---


def _assignment(case: Case, estado: EstadoAsignacion) -> AsignacionIncidencia | None:
    return case.session.scalar(
        select(AsignacionIncidencia).filter_by(
            incidencia_id=case.incident.id, estado=estado
        )
    )


def _now(case: Case) -> datetime:
    """La hora de PostgreSQL, ya con todo reservado: la misma para todo el cambio."""
    return case.session.scalar(select(func.clock_timestamp()))


def _start(
    case: Case,
    now: datetime,
    origen: OrigenAsignacion,
    reservation: AsignacionIncidencia | None = None,
) -> None:
    """Quien actúa pasa a ser el responsable y saluda al cliente."""
    incident, me = case.incident, case.access.usuario_id
    if reservation is None:
        case.session.add(
            AsignacionIncidencia(
                incidencia_id=incident.id,
                empresa_proveedora_id=incident.empresa_proveedora_id,
                tecnico_usuario_id=me,
                asignada_por_usuario_id=me,
                origen=origen,
                estado=EstadoAsignacion.VIGENTE,
                fecha_creacion=now,
                fecha_inicio=now,
            )
        )
    else:
        reservation.estado = EstadoAsignacion.VIGENTE
        reservation.fecha_inicio = now
    incident.estado = EstadoIncidencia.EN_ATENCION
    incident.tecnico_responsable_id = me
    # Saludar ya es responder: si había un plazo por reapertura, termina.
    incident.espera_respuesta = False
    incident.fecha_limite_respuesta = None
    person = case.session.get_one(Usuario, me)
    add_system_message(
        case, f"Hola, soy {person.nombres} {person.apellidos}. Voy a ayudarte.", incident
    )


def _refuse_unavailable(
    session: Session, access: Access, incident: Incidencia
) -> None:
    """Espera a un técnico y no está reservada para otro, o ya es de quien la pide."""
    if incident.tecnico_responsable_id == access.usuario_id:
        return
    for_someone_else = exists().where(
        AsignacionIncidencia.incidencia_id == Incidencia.id,
        AsignacionIncidencia.estado == EstadoAsignacion.PENDIENTE,
        AsignacionIncidencia.tecnico_usuario_id != access.usuario_id,
    )
    available = select(Incidencia.id).where(
        Incidencia.id == incident.id, _is_waiting(), ~for_someone_else
    )
    if session.scalar(available) is None:
        raise NotAvailable


@contextmanager
def _inactive_client_is_unavailable() -> Iterator[None]:
    """El mismo aviso si el cliente se desactiva mientras se espera el turno."""
    try:
        yield
    except InactiveRecord as error:
        raise NotAvailable from error


@_inactive_client_is_unavailable()
def accept_incident(
    session: Session, actor: CurrentSession, incident_id: int
) -> IncidentView:
    """Acepta una de la bandeja, o la que el administrador le reservó."""
    with open_incident(
        session,
        actor,
        incident_id,
        reach=incidents_of_provider,
        before_waiting=lambda *found: _refuse_unavailable(session, *found),
    ) as case:
        incident, me = case.incident, case.access.usuario_id
        if (
            incident.estado == EstadoIncidencia.EN_ATENCION
            and incident.tecnico_responsable_id == me
        ):
            # Repitió la petición por un corte de red.
            return view_of(case, incident)
        reservation = _assignment(case, EstadoAsignacion.PENDIENTE)
        if (
            incident.estado != EstadoIncidencia.ABIERTA
            or case.suspended()
            or (reservation and reservation.tecnico_usuario_id != me)
        ):
            raise NotAvailable
        now = _now(case)
        request = _request(case)
        if request is None:
            raise NotAvailable
        request.estado = EstadoSolicitud.ATENDIDA
        request.atendida_por_usuario_id = me
        request.fecha_atencion = now
        origen = (
            OrigenAsignacion.ADMINISTRADOR if reservation else OrigenAsignacion.BANDEJA
        )
        _start(case, now, origen, reservation)
        case.note(Evento.ATENCION_ACEPTADA, origen=origen)
        notify(
            session,
            Aviso.INCIDENCIA_ATENDIDA,
            [incident.usuario_afectado_id, incident.creado_por_usuario_id],
            incidencia_id=incident.id,
        )
        return view_of(case, incident)


# --- Reservar para un técnico ---


def reserve_for(
    session: Session, actor: CurrentSession, incident_id: int, tecnico_id: int
) -> IncidentView:
    """El administrador la asigna. Hasta que el técnico acepte, sigue sin responsable."""
    if actor.access.rol is not Rol.ADMINISTRADOR_SOPORTE:
        raise AccessDenied
    with open_incident(session, actor, incident_id, technician_id=tecnico_id) as case:
        case.require_open()
        incident = case.incident
        # Sin una solicitud, el técnico no podría aceptar la reserva.
        if (
            incident.estado != EstadoIncidencia.ABIERTA
            or _request(case) is None
            or _assignment(case, EstadoAsignacion.PENDIENTE)
        ):
            raise NotAvailable
        session.add(
            AsignacionIncidencia(
                incidencia_id=incident.id,
                empresa_proveedora_id=incident.empresa_proveedora_id,
                tecnico_usuario_id=tecnico_id,
                asignada_por_usuario_id=case.access.usuario_id,
                origen=OrigenAsignacion.ADMINISTRADOR,
                estado=EstadoAsignacion.PENDIENTE,
            )
        )
        case.note(Evento.ASIGNACION_RESERVADA, tecnico_id=tecnico_id)
        notify(
            session, Aviso.ASIGNACION_PENDIENTE, [tecnico_id], incidencia_id=incident.id
        )
        return view_of(case, incident)


def _pending_reservation(case: Case, reservation_id: int) -> AsignacionIncidencia:
    """Esa misma: una respuesta atrasada no vale para otra posterior."""
    reservation = _assignment(case, EstadoAsignacion.PENDIENTE)
    if reservation is None or reservation.id != reservation_id:
        raise NoLongerPending
    return reservation


def _require_pending_offer(
    session: Session, actor: CurrentSession, query: Select
) -> None:
    """La oferta es para quien actúa y sigue pendiente.

    Se mira antes de esperar: una que ya terminó no permite ocupar la incidencia. query
    devuelve su estado, y nada si es de otra persona. Después se comprueba otra vez.
    """
    _staff(session, actor.access.usuario_id)
    state = session.scalar(query)
    session.rollback()
    if state is None:
        raise AccessDenied
    _require_pending(state)


def _refuse_suspended(session: Session, incident: Incidencia) -> None:
    """Una oferta de una incidencia suspendida no se responde ni se cancela.

    Se mira antes de esperar, con los mismos avisos que después.
    """
    client = session.get_one(ClienteEmpresarial, incident.cliente_empresarial_id)
    if not client.estado:
        raise InactiveRecord
    active = select(Incidencia.id).where(Incidencia.id == incident.id, *_not_suspended())
    if session.scalar(active) is None:
        raise SuspendedIncident


def _require_pending(state: str | None) -> None:
    """Vale para reservas y derivaciones: las dos empiezan en PENDIENTE."""
    if state != EstadoAsignacion.PENDIENTE:
        raise NoLongerPending


def cancel_reservation(
    session: Session, actor: CurrentSession, incident_id: int, reservation_id: int
) -> IncidentView:
    """El administrador la retira y la incidencia vuelve a la bandeja."""
    if actor.access.rol is not Rol.ADMINISTRADOR_SOPORTE:
        raise AccessDenied
    query = select(AsignacionIncidencia.estado).where(
        AsignacionIncidencia.id == reservation_id,
        AsignacionIncidencia.incidencia_id == incident_id,
    )

    def still_pending(_, incident):
        _require_pending(session.scalar(query))
        _refuse_suspended(session, incident)

    with open_incident(
        session, actor, incident_id, before_waiting=still_pending
    ) as case:
        case.require_open()
        reservation = _pending_reservation(case, reservation_id)
        technician = reservation.tecnico_usuario_id
        _close_reservation(case, reservation, EstadoAsignacion.CANCELADA)
        notify(
            session,
            Aviso.ASIGNACION_CANCELADA,
            [technician],
            incidencia_id=incident_id,
        )
        notify(
            session,
            Aviso.INCIDENCIA_EN_BANDEJA,
            support_team(case.incident.empresa_proveedora_id),
            incidencia_id=incident_id,
        )
        return view_of(case, case.incident)


def reject_reservation(
    session: Session, actor: CurrentSession, incident_id: int, reservation_id: int
) -> None:
    """El técnico no la acepta: vuelve a la bandeja y se avisa al administrador."""
    _require_pending_offer(
        session,
        actor,
        select(AsignacionIncidencia.estado).where(
            AsignacionIncidencia.id == reservation_id,
            AsignacionIncidencia.incidencia_id == incident_id,
            AsignacionIncidencia.tecnico_usuario_id == actor.access.usuario_id,
            AsignacionIncidencia.origen == OrigenAsignacion.ADMINISTRADOR,
        ),
    )
    with open_incident(
        session,
        actor,
        incident_id,
        reach=incidents_of_provider,
        before_waiting=lambda _, incident: _refuse_suspended(session, incident),
    ) as case:
        case.require_open()
        reservation = _pending_reservation(case, reservation_id)
        _close_reservation(case, reservation, EstadoAsignacion.RECHAZADA)
        provider_id = case.incident.empresa_proveedora_id
        notify(
            session,
            Aviso.ASIGNACION_RECHAZADA,
            support_team(provider_id, Rol.ADMINISTRADOR_SOPORTE),
            incidencia_id=incident_id,
        )
        notify(
            session,
            Aviso.INCIDENCIA_EN_BANDEJA,
            support_team(provider_id),
            incidencia_id=incident_id,
        )


def _close_reservation(
    case: Case, reservation: AsignacionIncidencia, estado: EstadoAsignacion
) -> None:
    reservation.estado = estado
    reservation.fecha_fin = _now(case)
    evento = {
        EstadoAsignacion.CANCELADA: Evento.ASIGNACION_CANCELADA,
        EstadoAsignacion.RECHAZADA: Evento.ASIGNACION_RECHAZADA,
    }[estado]
    case.note(evento, tecnico_id=reservation.tecnico_usuario_id)


# --- Derivar ---


def _transfer(case: Case) -> DerivacionIncidencia | None:
    return case.session.scalar(
        select(DerivacionIncidencia).filter_by(
            incidencia_id=case.incident.id, estado=EstadoDerivacion.PENDIENTE
        )
    )


def _answer_transfer(
    case: Case,
    transfer: DerivacionIncidencia,
    estado: EstadoDerivacion,
    now: datetime | None = None,
) -> None:
    transfer.estado = estado
    transfer.fecha_respuesta = now or _now(case)
    evento = {
        EstadoDerivacion.ACEPTADA: Evento.DERIVACION_ACEPTADA,
        EstadoDerivacion.RECHAZADA: Evento.DERIVACION_RECHAZADA,
        EstadoDerivacion.CANCELADA: Evento.DERIVACION_CANCELADA,
    }[estado]
    case.note(
        evento,
        origen_id=transfer.origen_usuario_id,
        destino_id=transfer.destino_usuario_id,
    )


def request_transfer(
    session: Session,
    actor: CurrentSession,
    incident_id: int,
    *,
    tecnico_id: int,
    motivo: str,
) -> IncidentView:
    """La propone el responsable o el administrador. Hasta que acepten, no cambia nada."""
    if actor.access.rol not in STAFF:
        raise AccessDenied
    with open_incident(session, actor, incident_id, technician_id=tecnico_id) as case:
        case.require_open()
        incident = case.incident
        if incident.estado != EstadoIncidencia.EN_ATENCION:
            raise NotInAttention
        if incident.tecnico_responsable_id == tecnico_id:
            raise TechnicianNotAvailable
        if _transfer(case):
            raise PendingTransfer
        session.add(
            DerivacionIncidencia(
                incidencia_id=incident.id,
                empresa_proveedora_id=incident.empresa_proveedora_id,
                origen_usuario_id=incident.tecnico_responsable_id,
                destino_usuario_id=tecnico_id,
                solicitada_por_usuario_id=case.access.usuario_id,
                motivo=motivo,
            )
        )
        case.note(
            Evento.DERIVACION_SOLICITADA,
            origen_id=incident.tecnico_responsable_id,
            destino_id=tecnico_id,
        )
        notify(
            session, Aviso.DERIVACION_PENDIENTE, [tecnico_id], incidencia_id=incident.id
        )
        return view_of(case, incident)


@contextmanager
def _answering_transfer(
    session: Session, actor: CurrentSession, incident_id: int, transfer_id: int
) -> Iterator[tuple[Case, DerivacionIncidencia]]:
    """Reserva la incidencia para responder a esa derivación, si es para quien actúa."""
    _require_pending_offer(
        session,
        actor,
        select(DerivacionIncidencia.estado).where(
            DerivacionIncidencia.id == transfer_id,
            DerivacionIncidencia.incidencia_id == incident_id,
            DerivacionIncidencia.destino_usuario_id == actor.access.usuario_id,
        ),
    )
    with open_incident(
        session,
        actor,
        incident_id,
        reach=incidents_of_provider,
        before_waiting=lambda _, incident: _refuse_suspended(session, incident),
    ) as case:
        case.require_open()
        yield case, _pending_transfer(case, transfer_id)


def _pending_transfer(case: Case, transfer_id: int) -> DerivacionIncidencia:
    """Esa misma: una respuesta atrasada no vale para otra posterior."""
    transfer = _transfer(case)
    if transfer is None or transfer.id != transfer_id:
        raise NoLongerPending
    return transfer


def _tell_transfer(case: Case, transfer: DerivacionIncidencia, aviso: Aviso) -> None:
    """Avisa de la respuesta a quien deriva y a quien lo pidió."""
    notify(
        case.session,
        aviso,
        [transfer.origen_usuario_id, transfer.solicitada_por_usuario_id],
        incidencia_id=case.incident.id,
        except_for={case.access.usuario_id},
    )


def accept_transfer(
    session: Session, actor: CurrentSession, incident_id: int, transfer_id: int
) -> IncidentView:
    """La responsabilidad pasa a quien acepta. El anterior pierde el acceso."""
    with _answering_transfer(session, actor, incident_id, transfer_id) as found:
        case, transfer = found
        now = _now(case)
        current = _assignment(case, EstadoAsignacion.VIGENTE)
        current.estado = EstadoAsignacion.FINALIZADA
        current.fecha_fin = now
        current.motivo_fin = MotivoFin.DERIVACION
        _answer_transfer(case, transfer, EstadoDerivacion.ACEPTADA, now)
        # Antes de crear la nueva: solo puede haber una vigente.
        case.save()
        _start(case, now, OrigenAsignacion.DERIVACION)
        _tell_transfer(case, transfer, Aviso.DERIVACION_ACEPTADA)
        return view_of(case, case.incident)


def reject_transfer(
    session: Session, actor: CurrentSession, incident_id: int, transfer_id: int
) -> None:
    """El técnico de origen sigue siendo el responsable."""
    with _answering_transfer(session, actor, incident_id, transfer_id) as found:
        case, transfer = found
        _answer_transfer(case, transfer, EstadoDerivacion.RECHAZADA)
        _tell_transfer(case, transfer, Aviso.DERIVACION_RECHAZADA)


def cancel_transfer(
    session: Session, actor: CurrentSession, incident_id: int, transfer_id: int
) -> IncidentView:
    """La cancela el técnico de origen o el administrador."""
    if actor.access.rol not in STAFF:
        raise AccessDenied
    query = select(DerivacionIncidencia.estado).where(
        DerivacionIncidencia.id == transfer_id,
        DerivacionIncidencia.incidencia_id == incident_id,
    )

    def still_pending(_, incident):
        _require_pending(session.scalar(query))
        _refuse_suspended(session, incident)

    with open_incident(
        session, actor, incident_id, before_waiting=still_pending
    ) as case:
        case.require_open()
        transfer = _pending_transfer(case, transfer_id)
        _answer_transfer(case, transfer, EstadoDerivacion.CANCELADA)
        notify(
            session,
            Aviso.DERIVACION_CANCELADA,
            [transfer.origen_usuario_id, transfer.destino_usuario_id],
            incidencia_id=incident_id,
            except_for={case.access.usuario_id},
        )
        return view_of(case, case.incident)


# --- Trabajar en ella ---


def record_intervention(
    session: Session, actor: CurrentSession, incident_id: int, descripcion: str
) -> IncidentView:
    """Anota un trabajo hecho fuera del chat, como una llamada. El cliente no lo ve."""
    if actor.access.rol not in STAFF:
        raise AccessDenied
    with open_incident(session, actor, incident_id) as case:
        case.require_open()
        if case.incident.estado == EstadoIncidencia.ABIERTA:
            raise NotInAttention
        case.note(Evento.INTERVENCION, descripcion=descripcion)
        return view_of(case, case.incident)


def change_priority(
    session: Session,
    actor: CurrentSession,
    incident_id: int,
    *,
    prioridad: Prioridad,
    motivo: str,
) -> IncidentView:
    """La fijan el responsable o el administrador. El historial guarda cada cambio."""
    if actor.access.rol not in STAFF:
        raise AccessDenied
    with open_incident(session, actor, incident_id) as case:
        case.require_open()
        incident = case.incident
        previous = incident.prioridad_actual
        if (previous, incident.motivo_prioridad) != (prioridad, motivo):
            incident.prioridad_actual, incident.motivo_prioridad = prioridad, motivo
            case.note(
                Evento.PRIORIDAD_CAMBIADA,
                valor_anterior=previous,
                valor_nuevo=prioridad,
                motivo=motivo,
            )
        return view_of(case, incident)
