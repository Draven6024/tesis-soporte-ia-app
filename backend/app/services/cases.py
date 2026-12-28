"""Conversaciones e incidencias: quién alcanza cada una, y cómo se reservan.

Todo lo que cambia una conversación o sus incidencias pasa por open_conversation() u
open_incident(). Comprueban el alcance, reservan en el orden acordado (proveedora,
cliente, usuario, conversación e incidencia), vuelven a comprobarlo y confirman todo
junto, o nada.

Atender o reportar es una función básica de cada rol: no depende de permisos que se
puedan deshabilitar. Lo ajeno recibe la misma respuesta que lo inexistente.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import ColumnElement, and_, false, or_, select, true
from sqlalchemy.orm import Session

from app.models import (
    ClienteEmpresarial,
    Conversacion,
    EventoIncidencia,
    Incidencia,
    Rol,
    Ruc,
    Usuario,
)
from app.models.incidents import EstadoIncidencia
from app.services.changes import InactiveRecord, save, saving
from app.services.permissions import (
    Access,
    AccessDenied,
    active_user,
    lock_for_attention,
)
from app.services.sessions import CurrentSession

STAFF = frozenset({Rol.ADMINISTRADOR_SOPORTE, Rol.TECNICO})


class Evento(StrEnum):
    """Lo que se anota en el historial de una incidencia."""

    REPORTADA = "REPORTADA"
    ATENCION_SOLICITADA = "ATENCION_SOLICITADA"
    TITULO_CORREGIDO = "TITULO_CORREGIDO"


class ClosedIncident(Exception):
    def __init__(self):
        super().__init__("La incidencia está cerrada.")


class SuspendedIncident(Exception):
    def __init__(self):
        super().__init__(
            "La incidencia está suspendida porque su RUC o su empresa están inactivos."
        )


class NotInAttention(Exception):
    def __init__(self):
        super().__init__("La incidencia todavía no tiene un técnico que la atienda.")


# --- Alcance ---

# A qué filas llega una persona. Cada operación puede exigir más que poder leerlas: así
# quien no puede hacerla recibe el rechazo sin esperar ni ocupar nada.
type Reach = Callable[[Access], ColumnElement[bool]]


def _worker_of(access: Access, user_id) -> ColumnElement[bool]:
    """Es un trabajador de la empresa de quien actúa."""
    return user_id.in_(
        select(Usuario.id).where(
            Usuario.cliente_empresarial_id == access.cliente_empresarial_id,
            Usuario.rol == Rol.TRABAJADOR,
        )
    )


def own_conversation(access: Access) -> ColumnElement[bool]:
    """Solo la suya."""
    return Conversacion.usuario_id == access.usuario_id


def conversations_of(access: Access) -> ColumnElement[bool]:
    """Conversaciones que puede leer enteras.

    Un jefe ve la suya y las de sus trabajadores, nunca la de otro jefe.
    Un técnico, ninguna: solo lee las incidencias que atiende.
    """
    mine = own_conversation(access)
    match access.rol:
        case Rol.TRABAJADOR:
            return mine
        case Rol.JEFE_MYPE:
            return or_(mine, _worker_of(access, Conversacion.usuario_id))
        case Rol.ADMINISTRADOR_SOPORTE:
            return Conversacion.cliente_empresarial_id.in_(
                select(ClienteEmpresarial.id).where(
                    ClienteEmpresarial.empresa_proveedora_id
                    == access.empresa_proveedora_id
                )
            )
    return false()


def incidents_of(access: Access) -> ColumnElement[bool]:
    """Incidencias que puede leer. Al cerrarse, siguen siendo de su último técnico."""
    same_provider = Incidencia.empresa_proveedora_id == access.empresa_proveedora_id
    mine = Incidencia.usuario_afectado_id == access.usuario_id
    match access.rol:
        case Rol.TRABAJADOR:
            reach = mine
        case Rol.JEFE_MYPE:
            reach = or_(mine, _worker_of(access, Incidencia.usuario_afectado_id))
        case Rol.TECNICO:
            reach = Incidencia.tecnico_responsable_id == access.usuario_id
        case Rol.ADMINISTRADOR_SOPORTE:
            reach = true()
    return and_(same_provider, reach)


def find_conversation(
    session: Session,
    access: Access,
    conversation_id: int,
    reach: Reach = conversations_of,
) -> Conversacion:
    row = session.scalar(
        select(Conversacion)
        .where(Conversacion.id == conversation_id, reach(access))
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise AccessDenied
    return row


def find_incident(session: Session, access: Access, incident_id: int) -> Incidencia:
    row = session.scalar(
        select(Incidencia)
        .where(Incidencia.id == incident_id, incidents_of(access))
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise AccessDenied
    return row


# --- Trabajar con ellas ---


@dataclass(frozen=True)
class Case:
    """Una conversación, y quizá una de sus incidencias, ya reservadas."""

    session: Session
    access: Access
    limit_wait: Callable[[], None]
    conversation: Conversacion
    incident: Incidencia | None = None

    def save(self) -> None:
        save(self.session, self.limit_wait)

    def note(self, tipo: Evento, incident: Incidencia | None = None, **detalle) -> None:
        """Lo anota en el historial, sin textos de los mensajes ni datos personales."""
        self.session.add(
            EventoIncidencia(
                incidencia_id=(incident or self.incident).id,
                usuario_id=self.access.usuario_id,
                tipo=tipo,
                detalle=detalle,
            )
        )

    def require_open(self) -> None:
        """Una incidencia cerrada o suspendida es de solo lectura."""
        if self.incident.estado == EstadoIncidencia.CERRADA:
            raise ClosedIncident
        ruc = self.session.get_one(Ruc, self.incident.ruc_id, populate_existing=True)
        if self.incident.fecha_suspension is not None or not ruc.estado:
            raise SuspendedIncident


def _reserve(
    session: Session,
    actor: CurrentSession,
    limit_wait: Callable[[], None],
    client_id: int,
    conversation_id: int,
) -> tuple[Access, Conversacion]:
    """El cliente queda compartido: no se detiene al resto de sus usuarios.

    Mientras tanto nadie puede desactivarlo, ni cambiar sus RUC ni sus cuentas, porque
    esas operaciones lo reservan en exclusiva.
    """
    access, active = lock_for_attention(
        session, actor.access.usuario_id, client_id, limit_wait
    )
    if not active:
        raise InactiveRecord
    limit_wait()
    # Los mensajes de una conversación se guardan de uno en uno: así, sus números siguen
    # el orden en que se confirmaron y nadie se salta uno al pedir los siguientes.
    conversation = session.scalars(
        select(Conversacion)
        .where(Conversacion.id == conversation_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ).one()
    return access, conversation


@contextmanager
def open_conversation(
    session: Session,
    actor: CurrentSession,
    conversation_id: int,
    reach: Reach = conversations_of,
) -> Iterator[Case]:
    """Reserva una conversación y confirma al terminar."""
    access = active_user(session, actor.access.usuario_id)
    found = find_conversation(session, access, conversation_id, reach)
    client_id = found.cliente_empresarial_id
    session.rollback()
    with saving(session, actor, ("conversacion", conversation_id)) as limit_wait:
        access, conversation = _reserve(
            session, actor, limit_wait, client_id, conversation_id
        )
        find_conversation(session, access, conversation_id, reach)
        yield Case(session, access, limit_wait, conversation)


@contextmanager
def open_incident(
    session: Session, actor: CurrentSession, incident_id: int
) -> Iterator[Case]:
    """Reserva una incidencia y su conversación, y confirma al terminar."""
    access = active_user(session, actor.access.usuario_id)
    found = find_incident(session, access, incident_id)
    client_id, conversation_id = found.cliente_empresarial_id, found.conversacion_id
    session.rollback()
    with saving(session, actor, ("conversacion", conversation_id)) as limit_wait:
        access, conversation = _reserve(
            session, actor, limit_wait, client_id, conversation_id
        )
        limit_wait()
        session.execute(
            select(Incidencia.id)
            .where(Incidencia.id == incident_id)
            .with_for_update(key_share=True)
        )
        # Pudo cambiar de responsable mientras se esperaba.
        incident = find_incident(session, access, incident_id)
        yield Case(session, access, limit_wait, conversation, incident)
