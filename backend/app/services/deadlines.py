"""Plazos de 48 y 2 horas, y vuelta a la bandeja común (6.7, 6.10 y 7.2).

El plazo se cumple a su hora exacta, aunque el programa automático se retrase: se aplica
también antes de consultar esas incidencias y dentro de cada operación, con la incidencia
reservada. Aplicarlo dos veces no cambia nada más.
"""

from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from time import monotonic

from sqlalchemy import (
    ARRAY,
    BigInteger,
    ColumnElement,
    DateTime,
    Row,
    Select,
    String,
    func,
    literal,
    select,
    union_all,
    update,
)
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
from app.services.batches import (
    SYNCHRONIZED,
    add_for_each,
    one_of,
    these,
    update_all,
)
from app.services.history import Evento, note, note_all
from app.services.notifications import Aviso, notify, notify_team, support_team
from app.services.reservations import AccountBusy, reserved

TO_CONFIRM = timedelta(hours=48)
TO_ANSWER = timedelta(hours=2)
# Plazos vencidos que aplica una sola petición. Los demás, la siguiente o el programa.
MOST_AT_ONCE = 100


def current_time(session: Session) -> datetime:
    """La hora de PostgreSQL. Con todo reservado, la misma para todo el cambio."""
    return session.scalar(select(func.clock_timestamp()))


# --- Cambios de responsable, con las incidencias ya reservadas ---
#
# Pueden ser muchas, de la misma proveedora: se tratan juntas, sin hacer consultas
# por cada una. ends dice cuándo dejó de tener responsable cada una.


def finish_assignments(
    session: Session, ends: Mapping[Incidencia, datetime], motivo: MotivoFin
) -> None:
    """Termina la asignación vigente de cada una, a su hora."""
    # Una tabla con el número y la hora de cada una.
    ended = (
        func.unnest(
            literal([incident.id for incident in ends], ARRAY(BigInteger)),
            literal([*ends.values()], ARRAY(DateTime(timezone=True))),
        )
        .table_valued("id", "fecha")
        .render_derived()
    )
    session.execute(
        update(AsignacionIncidencia)
        .where(
            AsignacionIncidencia.incidencia_id == ended.c.id,
            AsignacionIncidencia.estado == EstadoAsignacion.VIGENTE,
        )
        .values(
            estado=EstadoAsignacion.FINALIZADA,
            fecha_fin=ended.c.fecha,
            motivo_fin=motivo,
        ),
        execution_options=SYNCHRONIZED,
    )


def pending_transfer(session: Session, incident: Incidencia) -> DerivacionIncidencia | None:
    return session.scalar(
        select(DerivacionIncidencia).filter_by(
            incidencia_id=incident.id, estado=EstadoDerivacion.PENDIENTE
        )
    )


def cancel_pending_transfers(
    session: Session, incidents: Collection[Incidencia], usuario_id: int | None = None
) -> None:
    """Si hay derivaciones sin responder, las cancela y avisa a sus dos técnicos."""
    query = (
        select(DerivacionIncidencia)
        .where(
            these(incidents, DerivacionIncidencia.incidencia_id),
            DerivacionIncidencia.estado == EstadoDerivacion.PENDIENTE,
        )
        .order_by(DerivacionIncidencia.incidencia_id)
    )
    transfers = session.scalars(query).all()
    now = current_time(session) if transfers else None
    for transfer in transfers:
        transfer.estado = EstadoDerivacion.CANCELADA
        transfer.fecha_respuesta = now
        note(
            session,
            transfer.incidencia_id,
            Evento.DERIVACION_CANCELADA,
            usuario_id,
            origen_id=transfer.origen_usuario_id,
            destino_id=transfer.destino_usuario_id,
        )
        notify(
            session,
            Aviso.DERIVACION_CANCELADA,
            [transfer.origen_usuario_id, transfer.destino_usuario_id],
            incidencia_id=transfer.incidencia_id,
            except_for={usuario_id},
        )


def request_attention(
    session: Session,
    incidents: Collection[Incidencia],
    origen: OrigenSolicitud,
    usuario_id: int | None = None,
) -> None:
    """Pide un técnico: las deja en la bandeja y avisa al equipo de soporte.

    Las que devuelve el sistema no tienen solicitante.
    """
    add_for_each(
        session,
        incidents,
        SolicitudAtencion,
        incidencia_id=Incidencia.id,
        empresa_proveedora_id=Incidencia.empresa_proveedora_id,
        solicitada_por_usuario_id=usuario_id,
        origen=origen,
    )
    detalle = {"origen": origen}
    note_all(session, incidents, Evento.ATENCION_SOLICITADA, usuario_id, detalle)
    team = support_team(next(iter(incidents)).empresa_proveedora_id)
    notify_team(session, Aviso.INCIDENCIA_EN_BANDEJA, team, incidents)


def open_again(
    session: Session, incidents: Collection[Incidencia], technician_id: int | None
) -> None:
    """Sin cierre, resolución, plazos ni suspensión. El historial guarda lo anterior."""
    update_all(
        session,
        incidents,
        estado=(
            EstadoIncidencia.ABIERTA
            if technician_id is None
            else EstadoIncidencia.EN_ATENCION
        ),
        tecnico_responsable_id=technician_id,
        espera_respuesta=False,
        fecha_limite_respuesta=None,
        fecha_limite_confirmacion=None,
        fecha_resolucion=None,
        fecha_suspension=None,
        fecha_cierre=None,
        motivo_cierre=None,
    )


def return_to_tray(
    session: Session, ends: Mapping[Incidencia, datetime], motivo: MotivoFin
) -> None:
    """Retira al responsable. Cualquiera las puede aceptar, con todo su historial."""
    cancel_pending_transfers(session, ends)
    # Antes de quitarlo, para anotar quién era.
    detalle = func.jsonb_build_object(
        "tecnico_id",
        Incidencia.tecnico_responsable_id,
        "motivo",
        literal(motivo, String),
    )
    note_all(session, ends, Evento.DEVUELTA_A_BANDEJA, None, detalle)
    open_again(session, ends, None)
    finish_assignments(session, ends, motivo)
    request_attention(session, ends, OrigenSolicitud.DEVOLUCION)


# --- Plazos ---


def apply_deadlines(
    session: Session, incidents: Collection[Incidencia], now: datetime | None = None
) -> bool:
    """Aplica los plazos vencidos y dice si había alguno.

    Las incidencias ya están reservadas. Una suspendida no tiene plazos.
    """
    now = now or current_time(session)
    unconfirmed = _expired(incidents, "fecha_limite_confirmacion", now)
    unanswered = _expired(incidents, "fecha_limite_respuesta", now)
    if not (unconfirmed or unanswered):
        return False
    rucs = {incident.ruc_id for incident in [*unconfirmed, *unanswered]}
    query = select(Ruc.id).where(one_of(Ruc.id, rucs), Ruc.estado)
    active = set(session.scalars(query))
    unconfirmed = {i: end for i, end in unconfirmed.items() if i.ruc_id in active}
    unanswered = {i: end for i, end in unanswered.items() if i.ruc_id in active}
    if unconfirmed:
        _close_unconfirmed(session, unconfirmed)
    if unanswered:
        return_to_tray(session, unanswered, MotivoFin.SIN_RESPUESTA)
    return bool(unconfirmed or unanswered)


def _expired(
    incidents: Collection[Incidencia], column: str, now: datetime
) -> dict[Incidencia, datetime]:
    limits = {incident: getattr(incident, column) for incident in incidents}
    return {i: limit for i, limit in limits.items() if limit and limit <= now}


def _close_unconfirmed(session: Session, ends: Mapping[Incidencia, datetime]) -> None:
    for incident, limit in ends.items():
        incident.estado = EstadoIncidencia.CERRADA
        incident.motivo_cierre = MotivoCierre.FALTA_DE_CONFIRMACION
        # Se cerró al vencer, aunque se anote después.
        incident.fecha_cierre = limit
        incident.fecha_limite_confirmacion = None
    finish_assignments(session, ends, MotivoFin.CIERRE)
    for incident in ends:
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
            applied = active and apply_deadlines(session, [incident])
            session.commit()
            return bool(applied)
        except Exception:
            session.rollback()
            raise
