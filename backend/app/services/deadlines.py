"""Plazos de 48 y 2 horas, y vuelta a la bandeja común (6.7, 6.10 y 7.2).

El plazo se cumple a su hora exacta, aunque el programa automático se retrase: se aplica
también antes de consultar esas incidencias y dentro de cada operación, con la incidencia
reservada. Aplicarlo dos veces no cambia nada más.
"""

from datetime import datetime, timedelta
from time import monotonic

from sqlalchemy import ColumnElement, Row, Select, func, select, union_all
from sqlalchemy.orm import Session

from app.models import (
    AsignacionIncidencia,
    ClienteEmpresarial,
    DerivacionIncidencia,
    Incidencia,
    Ruc,
    SolicitudAtencion,
)
from app.models.incidents import (
    EstadoAsignacion,
    EstadoDerivacion,
    EstadoIncidencia,
    MotivoCierre,
    MotivoFin,
    OrigenSolicitud,
)
from app.services import changes
from app.services.history import Evento, note
from app.services.notifications import Aviso, notify, support_team
from app.services.reservations import AccountBusy, reserved

TO_CONFIRM = timedelta(hours=48)
TO_ANSWER = timedelta(hours=2)
# Plazos vencidos que aplica una sola petición. Los demás, la siguiente o el programa.
MOST_AT_ONCE = 100


def current_time(session: Session) -> datetime:
    """La hora de PostgreSQL. Con todo reservado, la misma para todo el cambio."""
    return session.scalar(select(func.clock_timestamp()))


# --- Cambios de responsable, con la incidencia ya reservada ---


def finish_assignment(
    session: Session, incident: Incidencia, motivo: MotivoFin, when: datetime
) -> None:
    current = session.scalar(
        select(AsignacionIncidencia).filter_by(
            incidencia_id=incident.id, estado=EstadoAsignacion.VIGENTE
        )
    )
    current.estado = EstadoAsignacion.FINALIZADA
    current.fecha_fin = when
    current.motivo_fin = motivo
    # Antes de crear otra: solo puede haber una vigente.
    session.flush()


def pending_transfer(session: Session, incident: Incidencia) -> DerivacionIncidencia | None:
    return session.scalar(
        select(DerivacionIncidencia).filter_by(
            incidencia_id=incident.id, estado=EstadoDerivacion.PENDIENTE
        )
    )


def cancel_pending_transfer(
    session: Session, incident: Incidencia, usuario_id: int | None = None
) -> bool:
    """Si hay una derivación sin responder, la cancela y avisa a los dos técnicos."""
    transfer = pending_transfer(session, incident)
    if transfer is None:
        return False
    transfer.estado = EstadoDerivacion.CANCELADA
    transfer.fecha_respuesta = current_time(session)
    note(
        session,
        incident.id,
        Evento.DERIVACION_CANCELADA,
        usuario_id,
        origen_id=transfer.origen_usuario_id,
        destino_id=transfer.destino_usuario_id,
    )
    notify(
        session,
        Aviso.DERIVACION_CANCELADA,
        [transfer.origen_usuario_id, transfer.destino_usuario_id],
        incidencia_id=incident.id,
        except_for={usuario_id},
    )
    return True


def request_attention(
    session: Session,
    incident: Incidencia,
    origen: OrigenSolicitud,
    usuario_id: int | None = None,
) -> None:
    """Pide un técnico: la deja en la bandeja y avisa al equipo de soporte.

    La que devuelve el sistema no tiene solicitante.
    """
    session.add(
        SolicitudAtencion(
            incidencia_id=incident.id,
            empresa_proveedora_id=incident.empresa_proveedora_id,
            solicitada_por_usuario_id=usuario_id,
            origen=origen,
        )
    )
    note(session, incident.id, Evento.ATENCION_SOLICITADA, usuario_id, origen=origen)
    notify(
        session,
        Aviso.INCIDENCIA_EN_BANDEJA,
        support_team(incident.empresa_proveedora_id),
        incidencia_id=incident.id,
    )


def open_again(incident: Incidencia, technician_id: int | None) -> None:
    """Sin cierre, resolución ni plazos. El historial conserva lo anterior."""
    incident.estado = (
        EstadoIncidencia.ABIERTA
        if technician_id is None
        else EstadoIncidencia.EN_ATENCION
    )
    incident.tecnico_responsable_id = technician_id
    incident.espera_respuesta = False
    incident.fecha_limite_respuesta = None
    incident.fecha_limite_confirmacion = None
    incident.fecha_resolucion = None
    incident.fecha_cierre = None
    incident.motivo_cierre = None


def return_to_tray(
    session: Session, incident: Incidencia, motivo: MotivoFin, when: datetime
) -> None:
    """Retira al responsable. Cualquiera la puede aceptar, con todo su historial."""
    technician = incident.tecnico_responsable_id
    finish_assignment(session, incident, motivo, when)
    cancel_pending_transfer(session, incident)
    open_again(incident, None)
    note(
        session,
        incident.id,
        Evento.DEVUELTA_A_BANDEJA,
        tecnico_id=technician,
        motivo=motivo,
    )
    request_attention(session, incident, OrigenSolicitud.DEVOLUCION)


# --- Plazos ---


def apply_deadline(
    session: Session, incident: Incidencia, now: datetime | None = None
) -> bool:
    """Si su plazo venció, lo aplica. La incidencia y su cliente ya están reservados."""
    now = now or current_time(session)
    if incident.fecha_suspension is not None or not session.scalar(
        select(Ruc.estado).where(Ruc.id == incident.ruc_id)
    ):
        return False
    confirm, answer = incident.fecha_limite_confirmacion, incident.fecha_limite_respuesta
    if confirm is not None and confirm <= now:
        incident.estado = EstadoIncidencia.CERRADA
        incident.motivo_cierre = MotivoCierre.FALTA_DE_CONFIRMACION
        # Se cerró al vencer, aunque se anote después.
        incident.fecha_cierre = confirm
        incident.fecha_limite_confirmacion = None
        finish_assignment(session, incident, MotivoFin.CIERRE, confirm)
        note(session, incident.id, Evento.CERRADA_SIN_CONFIRMAR)
        notify(
            session,
            Aviso.INCIDENCIA_CERRADA_SIN_CONFIRMAR,
            [
                incident.usuario_afectado_id,
                incident.creado_por_usuario_id,
                incident.tecnico_responsable_id,
            ],
            incidencia_id=incident.id,
        )
        return True
    if answer is not None and answer <= now:
        return_to_tray(session, incident, MotivoFin.SIN_RESPUESTA, answer)
        return True
    return False


def _overdue(
    session: Session,
    scope: ColumnElement[bool] | None,
    limit: int | None,
    now: datetime | None = None,
) -> list[Row[tuple[int, int, int]]]:
    """Las que tienen un plazo vencido: entre las de scope o, sin indicarlo, todas.

    De cada una: su número, su cliente y su conversación.

    La hora se fija antes de buscar: si PostgreSQL tuviera que calcularla, la compararía
    con cada fila en vez de usar los índices de los plazos. Primero reúne las vencidas que
    interesan, y solo después las ordena y las limita: con todo junto podría recorrer la
    tabla en orden hasta encontrarlas. Lo ajeno y lo inactivo se descarta allí mismo.
    """
    now = now or current_time(session)

    def expired(deadline: ColumnElement[datetime]) -> Select:
        query = (
            select(
                Incidencia.id,
                Incidencia.cliente_empresarial_id,
                Incidencia.conversacion_id,
            )
            .join(Ruc, Ruc.id == Incidencia.ruc_id)
            .join(
                ClienteEmpresarial,
                ClienteEmpresarial.id == Incidencia.cliente_empresarial_id,
            )
            .where(deadline <= now, Ruc.estado, ClienteEmpresarial.estado)
        )
        return query if scope is None else query.where(scope)

    found = (
        union_all(
            expired(Incidencia.fecha_limite_confirmacion),
            expired(Incidencia.fecha_limite_respuesta),
        )
        .cte("vencida")
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )
    return list(session.execute(select(found).order_by(found.c.id).limit(limit)))


def require_on_time(
    session: Session, scope: ColumnElement[bool], now: datetime | None = None
) -> None:
    """Rechaza, para que se repita, lo que mostraría un estado que ya venció.

    now es la hora con la que se comparan los plazos, si la operación ya tiene la suya.
    """
    if _overdue(session, scope, 1, now):
        raise AccountBusy


def process_deadlines(
    session: Session,
    scope: ColumnElement[bool] | None = None,
    *,
    limit: int | None = None,
    until: float | None = None,
) -> tuple[int, int]:
    """Aplica los plazos vencidos, cada uno por separado.

    Devuelve cuántos aplicó y cuántos no pudo, porque otra operación usaba esa incidencia
    o porque llegó la hora until (de monotonic). Esos no se pierden: se aplican en la
    siguiente ocasión.
    """
    found = _overdue(session, scope, limit)
    session.rollback()
    applied = busy = 0
    for row in found:
        seconds = changes.CHANGE_WAIT
        if until is not None:
            seconds = min(seconds, until - monotonic())
        try:
            if seconds <= 0:
                raise AccountBusy
            applied += _process(session, *row, seconds)
        except AccountBusy:
            busy += 1
    return applied, busy


def _process(
    session: Session,
    incident_id: int,
    client_id: int,
    conversation_id: int,
    seconds: float,
) -> bool:
    """Mismo orden de reservas que las operaciones de las personas."""
    turn = ("conversacion", conversation_id)
    with reserved(session, turn, seconds) as limit_wait:
        try:
            active = session.scalar(
                select(ClienteEmpresarial.estado)
                .where(ClienteEmpresarial.id == client_id)
                .with_for_update(read=True)
            )
            limit_wait()
            incident = session.scalars(
                select(Incidencia)
                .where(Incidencia.id == incident_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            ).one()
            limit_wait()
            applied = active and apply_deadline(session, incident)
            session.commit()
            return bool(applied)
        except Exception:
            session.rollback()
            raise
