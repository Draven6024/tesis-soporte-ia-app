"""Incidencias suspendidas y técnicos desactivados (6.9 y 6.10).

Suspender no cambia el estado: guarda la fecha y cancela los plazos, sin anotar cuánto
quedaba. Al recuperarla, los plazos empiezan completos. Una incidencia solo se recupera
si su RUC y su empresa están activos.

Quien llama ya reservó al cliente o al técnico. Aquí se reservan sus incidencias y se
tratan todas juntas, con la misma hora: o cambian todas, o ninguna.
"""

from collections.abc import Collection, Iterable
from datetime import datetime
from enum import StrEnum

from sqlalchemy import ColumnElement, and_, or_, select

from app.models import (
    AsignacionIncidencia,
    DerivacionIncidencia,
    DireccionRuc,
    Incidencia,
    Notificacion,
    Rol,
    Ruc,
    Usuario,
    UsuarioDireccion,
)
from app.models.incidents import (
    EstadoAsignacion,
    EstadoDerivacion,
    EstadoIncidencia,
    MotivoFin,
)
from app.services.audit import Accion, record_incidents
from app.services.batches import add_for_each, one_of, these, update_all
from app.services.changes import Change
from app.services.deadlines import (
    TO_ANSWER,
    TO_CONFIRM,
    apply_deadlines,
    cancel_pending_transfers,
    current_time,
    return_to_tray,
)
from app.services.history import Evento, note, note_all
from app.services.notifications import (
    Aviso,
    managers_of,
    notify,
    notify_team,
    support_team,
)
from app.services.reservations import lock_all


class Causa(StrEnum):
    RUC = "RUC"
    CLIENTE = "CLIENTE"


def _lock(current: Change, id_column, condition, *, read: bool = False) -> None:
    """Reserva esas filas. Solo gasta el límite lo que se espera a otras personas.

    Pueden ser miles, y tampoco cuenta lo que se tarde después en guardarlas: así, lo
    que se pudo suspender siempre se puede recuperar. Con ellas reservadas, nadie más
    ocupa lo que se escribe.
    """
    current.limit_wait.pause()
    lock_all(current.session, id_column, condition, current.limit_wait, read=read)
    current.limit_wait.pause()


def _reserve(current: Change, condition: ColumnElement[bool]) -> list[Incidencia]:
    """Las que cumplen la condición cuando ya nadie más puede cambiarlas."""
    _lock(current, Incidencia.id, condition)
    # Se leen otra vez: pudieron cambiar mientras se esperaba.
    return list(
        current.session.scalars(
            select(Incidencia)
            .where(condition)
            .order_by(Incidencia.id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    )


# --- Suspender y recuperar ---


def _of(current: Change, ruc_id: int | None) -> ColumnElement[bool]:
    """Las de ese RUC o, si no se indica, todas las del cliente."""
    if ruc_id is None:
        return Incidencia.cliente_empresarial_id == current.client.id
    return Incidencia.ruc_id == ruc_id


def suspend(current: Change, ruc_id: int | None = None) -> None:
    """Suspende las no cerradas del cliente o, si se indica, solo las de ese RUC.

    Hay que llamarla antes de desactivarlo. Con el cliente reservado, nadie puede
    trabajar en ellas ni reportar otras.
    """
    incidents = _reserve(
        current,
        and_(
            _of(current, ruc_id),
            Incidencia.estado != EstadoIncidencia.CERRADA,
            Incidencia.fecha_suspension.is_(None),
        ),
    )
    now = current_time(current.session)
    # Lo que venció antes de esa hora ya se había cumplido. Lo demás se cancela.
    apply_deadlines(current.session, incidents, now)
    incidents = [i for i in incidents if i.estado != EstadoIncidencia.CERRADA]
    update_all(
        current.session,
        incidents,
        fecha_suspension=now,
        fecha_limite_confirmacion=None,
        fecha_limite_respuesta=None,
    )
    _record(
        current,
        incidents,
        ruc_id,
        Evento.SUSPENDIDA,
        Accion.INCIDENCIA_SUSPENDIDA,
        now,
    )
    if ruc_id is not None:
        _tell_ruc(current, ruc_id, Aviso.RUC_DESACTIVADO, incidents)


def restore(current: Change, ruc_id: int | None = None) -> None:
    """Recupera las suspendidas, salvo las de un RUC que siga inactivo.

    Hay que llamarla después de reactivar el RUC o el cliente.
    """
    session = current.session
    suspended = and_(
        _of(current, ruc_id),
        Incidencia.fecha_suspension.is_not(None),
        Incidencia.ruc_id.in_(select(Ruc.id).where(Ruc.estado)),
    )
    # Sus técnicos, antes que ellas: nadie puede desactivarlos entretanto. Mientras están
    # suspendidas, su responsable no cambia.
    theirs = Usuario.id.in_(select(Incidencia.tecnico_responsable_id).where(suspended))
    _lock(current, Usuario.id, theirs, read=True)
    team = support_team(current.access.empresa_proveedora_id)
    active = set(session.scalars(team.where(theirs)))
    incidents = _reserve(current, suspended)
    # Se canceló su reserva mientras tanto, y entonces nadie podía aceptarlas.
    freed = set(
        session.scalars(
            select(Incidencia.id)
            .join(
                AsignacionIncidencia,
                AsignacionIncidencia.incidencia_id == Incidencia.id,
            )
            .where(
                suspended,
                AsignacionIncidencia.estado == EstadoAsignacion.CANCELADA,
                AsignacionIncidencia.fecha_fin >= Incidencia.fecha_suspension,
            )
        )
    )
    now = current_time(session)
    _record(
        current,
        incidents,
        ruc_id,
        Evento.RECUPERADA,
        Accion.INCIDENCIA_RECUPERADA,
        now,
    )
    without_technician = [
        incident
        for incident in incidents
        if incident.tecnico_responsable_id not in active | {None}
    ]
    if without_technician:
        ends = dict.fromkeys(without_technician, now)
        return_to_tray(session, ends, MotivoFin.TECNICO_DESACTIVADO)
    # Los plazos empiezan a la vez que dejan de estar suspendidas.
    solved = [i for i in incidents if i.estado == EstadoIncidencia.RESUELTA]
    reopened = [i for i in incidents if i.espera_respuesta]
    update_all(
        session,
        solved,
        fecha_suspension=None,
        fecha_limite_confirmacion=now + TO_CONFIRM,
    )
    update_all(
        session,
        reopened,
        fecha_suspension=None,
        fecha_limite_respuesta=now + TO_ANSWER,
    )
    others = [i for i in incidents if i.fecha_suspension is not None]
    update_all(session, others, fecha_suspension=None)
    # Las 2 horas se cuentan desde que se avisa a su técnico (7.2).
    add_for_each(
        session,
        reopened,
        Notificacion,
        usuario_id=Incidencia.tecnico_responsable_id,
        tipo=Aviso.INCIDENCIA_REABIERTA,
        incidencia_id=Incidencia.id,
        fecha_creacion=now,
    )
    _tell_team(current, [i for i in incidents if i.id in freed])
    if ruc_id is not None:
        _tell_ruc(current, ruc_id, Aviso.RUC_REACTIVADO, incidents)


def _record(
    current: Change,
    incidents: Collection[Incidencia],
    ruc_id: int | None,
    evento: Evento,
    accion: Accion,
    now: datetime,
) -> None:
    """En el historial de cada una y en la auditoría (11.1)."""
    session, me = current.session, current.access.usuario_id
    detalle = {"causa": Causa.CLIENTE if ruc_id is None else Causa.RUC}
    note_all(session, incidents, evento, me, detalle)
    record_incidents(
        session, incidents, usuario_id=me, accion=accion, detalle=detalle, when=now
    )


def _tell_ruc(
    current: Change, ruc_id: int, aviso: Aviso, incidents: Iterable[Incidencia]
) -> None:
    """A los jefes, a los trabajadores de ese RUC y a sus técnicos: a nadie más (11)."""
    workers = (
        select(UsuarioDireccion.usuario_id)
        .join(DireccionRuc, DireccionRuc.id == UsuarioDireccion.direccion_ruc_id)
        .where(DireccionRuc.ruc_id == ruc_id, UsuarioDireccion.fecha_fin.is_(None))
    )
    technicians = {incident.tecnico_responsable_id for incident in incidents} - {None}
    people = select(Usuario.id).where(
        Usuario.estado,
        or_(
            Usuario.id.in_(managers_of(current.client.id)),
            and_(Usuario.id.in_(workers), Usuario.rol == Rol.TRABAJADOR),
            one_of(Usuario.id, technicians),
        ),
    )
    notify(current.session, aviso, people, ruc_id=ruc_id)


def _tell_team(current: Change, incidents: Collection[Incidencia]) -> None:
    """Ya las puede aceptar cualquiera."""
    team = support_team(current.access.empresa_proveedora_id)
    notify_team(current.session, Aviso.INCIDENCIA_EN_BANDEJA, team, incidents)


# --- Desactivar a un técnico ---


def release_technician(current: Change, technician_id: int) -> None:
    """Lo que atendía vuelve a la bandeja, y lo que tenía sin responder se cancela.

    Lo resuelto conserva su plazo. Lo suspendido conserva a su responsable: se decide al
    recuperarlo. Hay que llamarla con su cuenta reservada y ya inactiva: nadie puede
    asignarle ni derivarle nada más, y no se le avisa de la bandeja.
    """
    session, provider_id = current.session, current.access.empresa_proveedora_id
    booked = select(AsignacionIncidencia.incidencia_id).where(
        AsignacionIncidencia.tecnico_usuario_id == technician_id,
        AsignacionIncidencia.estado == EstadoAsignacion.PENDIENTE,
    )
    offered = select(DerivacionIncidencia.incidencia_id).where(
        DerivacionIncidencia.destino_usuario_id == technician_id,
        DerivacionIncidencia.estado == EstadoDerivacion.PENDIENTE,
    )
    incidents = _reserve(
        current,
        or_(
            and_(
                Incidencia.tecnico_responsable_id == technician_id,
                Incidencia.estado == EstadoIncidencia.EN_ATENCION,
            ),
            Incidencia.id.in_(booked),
            Incidencia.id.in_(offered),
        ),
    )
    if not incidents:
        return
    now = current_time(session)
    apply_deadlines(session, incidents, now)
    # Las que siguen pendientes son todas suyas: de lo que atiende, o dirigidas a él.
    cancel_pending_transfers(session, incidents, current.access.usuario_id)
    _cancel_reservations(current, incidents, technician_id, now)
    attended = [
        incident
        for incident in incidents
        if incident.tecnico_responsable_id == technician_id
        and incident.fecha_suspension is None
    ]
    if attended:
        ends = dict.fromkeys(attended, now)
        return_to_tray(session, ends, MotivoFin.TECNICO_DESACTIVADO)
        administrators = support_team(provider_id, Rol.ADMINISTRADOR_SOPORTE)
        notify_team(session, Aviso.TECNICO_DESACTIVADO, administrators, attended)


def _cancel_reservations(
    current: Change, incidents: list[Incidencia], technician_id: int, now: datetime
) -> None:
    """Las que esperaban su respuesta siguen en la bandeja, ya para cualquiera."""
    session = current.session
    reservations = session.scalars(
        select(AsignacionIncidencia)
        .where(
            these(incidents, AsignacionIncidencia.incidencia_id),
            AsignacionIncidencia.tecnico_usuario_id == technician_id,
            AsignacionIncidencia.estado == EstadoAsignacion.PENDIENTE,
        )
        .order_by(AsignacionIncidencia.incidencia_id)
    ).all()
    for reservation in reservations:
        reservation.estado = EstadoAsignacion.CANCELADA
        reservation.fecha_fin = now
        note(
            session,
            reservation.incidencia_id,
            Evento.ASIGNACION_CANCELADA,
            current.access.usuario_id,
            tecnico_id=technician_id,
        )
    # De las suspendidas se avisa al recuperarlas: hasta entonces nadie las acepta.
    freed = {reservation.incidencia_id for reservation in reservations}
    _tell_team(
        current,
        [i for i in incidents if i.id in freed and i.fecha_suspension is None],
    )
