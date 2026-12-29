"""Avisos dentro de la aplicación: crearlos, consultarlos y marcarlos como leídos.

Un aviso solo guarda su tipo y a qué incidencia o RUC se refiere: nunca textos ni datos
personales. Cada persona solo alcanza los suyos.
"""

from collections.abc import Collection, Iterable
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Select, func, insert, literal, select, update
from sqlalchemy.orm import Session

from app.models import Incidencia, Notificacion, Rol, Usuario
from app.services.batches import these
from app.services.changes import saving
from app.services.permissions import (
    AccessDenied,
    active_user,
    lock_active_organizations,
)
from app.services.sessions import CurrentSession


class Aviso(StrEnum):
    # Un trabajador reportó un problema: a los jefes de su empresa.
    INCIDENCIA_DE_TRABAJADOR = "INCIDENCIA_DE_TRABAJADOR"
    # Un jefe lo reportó en su nombre: al trabajador.
    INCIDENCIA_EN_TU_NOMBRE = "INCIDENCIA_EN_TU_NOMBRE"
    # Hay una incidencia que atender: a los técnicos y a los administradores.
    INCIDENCIA_EN_BANDEJA = "INCIDENCIA_EN_BANDEJA"
    # Un técnico la aceptó: a la persona afectada y a quien la reportó.
    INCIDENCIA_ATENDIDA = "INCIDENCIA_ATENDIDA"
    # Reservas del administrador: al técnico; el rechazo, a los administradores.
    ASIGNACION_PENDIENTE = "ASIGNACION_PENDIENTE"
    ASIGNACION_CANCELADA = "ASIGNACION_CANCELADA"
    ASIGNACION_RECHAZADA = "ASIGNACION_RECHAZADA"
    # Derivaciones: al otro técnico y, si no es la misma persona, a quien la pidió.
    DERIVACION_PENDIENTE = "DERIVACION_PENDIENTE"
    DERIVACION_ACEPTADA = "DERIVACION_ACEPTADA"
    DERIVACION_RECHAZADA = "DERIVACION_RECHAZADA"
    DERIVACION_CANCELADA = "DERIVACION_CANCELADA"
    # Hay una solución por confirmar: a la persona afectada y a quien la reportó.
    INCIDENCIA_RESUELTA = "INCIDENCIA_RESUELTA"
    # Respuestas del cliente: al responsable.
    INCIDENCIA_CONFIRMADA = "INCIDENCIA_CONFIRMADA"
    PROBLEMA_CONTINUA = "PROBLEMA_CONTINUA"
    # Empieza el plazo de 2 horas.
    INCIDENCIA_REABIERTA = "INCIDENCIA_REABIERTA"
    # Pasaron 48 horas: a los tres.
    INCIDENCIA_CERRADA_SIN_CONFIRMAR = "INCIDENCIA_CERRADA_SIN_CONFIRMAR"
    # Se desactivó a su técnico mientras la atendía: a los administradores.
    TECNICO_DESACTIVADO = "TECNICO_DESACTIVADO"
    # A los jefes, a los trabajadores de ese RUC y a los técnicos afectados.
    RUC_DESACTIVADO = "RUC_DESACTIVADO"
    RUC_REACTIVADO = "RUC_REACTIVADO"


# --- Crear ---


def support_team(provider_id: int, *roles: Rol) -> Select:
    """Personal de soporte activo de una proveedora: todo o solo el de esos roles."""
    query = select(Usuario.id).where(
        Usuario.empresa_proveedora_id == provider_id, Usuario.estado
    )
    return query.where(Usuario.rol.in_(roles)) if roles else query


def managers_of(client_id: int) -> Select:
    """Jefes activos de un cliente."""
    return select(Usuario.id).where(
        Usuario.cliente_empresarial_id == client_id,
        Usuario.rol == Rol.JEFE_MYPE,
        Usuario.estado,
    )


def notify(
    session: Session,
    tipo: Aviso,
    people: Select | Iterable[int],
    *,
    incidencia_id: int | None = None,
    ruc_id: int | None = None,
    except_for: Collection[int | None] = (),
    when: datetime | None = None,
) -> None:
    """Añade un aviso para cada persona, salvo las indicadas en except_for.

    when es su hora, si un plazo cuenta desde ella. Por defecto, la de PostgreSQL.
    """
    date = {} if when is None else {"fecha_creacion": when}
    ids = session.scalars(people) if isinstance(people, Select) else people
    session.add_all(
        Notificacion(
            usuario_id=id,
            tipo=tipo,
            incidencia_id=incidencia_id,
            ruc_id=ruc_id,
            **date,
        )
        for id in sorted(set(ids).difference(except_for))
    )


def notify_team(
    session: Session, tipo: Aviso, team: Select, incidents: Collection[Incidencia]
) -> None:
    """Avisa de cada incidencia a todo ese personal, con una sola consulta.

    Son tantos avisos como incidencias por personas: los crea PostgreSQL.
    """
    session.execute(
        insert(Notificacion).from_select(
            ["usuario_id", "tipo", "incidencia_id"],
            select(Usuario.id, literal(tipo), Incidencia.id)
            .join(Incidencia, these(incidents))
            .where(Usuario.id.in_(team))
            .order_by(Incidencia.id, Usuario.id),
        )
    )


# --- Consultar y marcar ---


def list_notifications(
    session: Session, usuario_id: int, *, no_leidas: bool, limit: int, offset: int
) -> tuple[list[Notificacion], int]:
    """Los avisos propios, del más reciente al más antiguo."""
    access = active_user(session, usuario_id)
    query = select(Notificacion).where(Notificacion.usuario_id == access.usuario_id)
    if no_leidas:
        query = query.where(Notificacion.fecha_lectura.is_(None))
    total = session.scalar(select(func.count()).select_from(query.subquery()))
    query = query.order_by(Notificacion.id.desc()).limit(limit).offset(offset)
    return list(session.scalars(query)), total


def count_unread(session: Session, usuario_id: int) -> int:
    access = active_user(session, usuario_id)
    return session.scalar(
        select(func.count()).where(
            Notificacion.usuario_id == access.usuario_id,
            Notificacion.fecha_lectura.is_(None),
        )
    )


def mark_as_read(
    session: Session, actor: CurrentSession, notification_id: int | None = None
) -> None:
    """Marca uno, o todos si no se indica. Repetirlo conserva la primera lectura."""
    usuario_id = actor.access.usuario_id
    own = Notificacion.usuario_id == usuario_id
    if notification_id is not None:
        own = own & (Notificacion.id == notification_id)
        if session.scalar(select(Notificacion.id).where(own)) is None:
            raise AccessDenied
    session.rollback()
    with saving(session, actor, ("avisos", usuario_id)) as limit_wait:
        lock_active_organizations(session, actor.access, limit_wait)
        limit_wait()
        active_user(session, usuario_id, lock=True)
        limit_wait()
        session.execute(
            update(Notificacion)
            .where(own, Notificacion.fecha_lectura.is_(None))
            .values(fecha_lectura=func.clock_timestamp())
        )
