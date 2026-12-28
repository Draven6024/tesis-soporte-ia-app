"""Conversaciones e incidencias: quién alcanza cada una, y cómo se reservan.

Todo lo que cambia una conversación o sus incidencias pasa por open_conversation() u
open_incident(). Comprueban el alcance, reservan en el orden acordado (proveedora,
cliente, usuarios, conversación e incidencia), vuelven a comprobarlo y confirman todo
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
    ATENCION_ACEPTADA = "ATENCION_ACEPTADA"
    ASIGNACION_RESERVADA = "ASIGNACION_RESERVADA"
    ASIGNACION_RECHAZADA = "ASIGNACION_RECHAZADA"
    ASIGNACION_CANCELADA = "ASIGNACION_CANCELADA"
    DERIVACION_SOLICITADA = "DERIVACION_SOLICITADA"
    DERIVACION_ACEPTADA = "DERIVACION_ACEPTADA"
    DERIVACION_RECHAZADA = "DERIVACION_RECHAZADA"
    DERIVACION_CANCELADA = "DERIVACION_CANCELADA"
    INTERVENCION = "INTERVENCION"
    PRIORIDAD_CAMBIADA = "PRIORIDAD_CAMBIADA"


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
        super().__init__("La incidencia no está en atención.")


class TechnicianNotAvailable(Exception):
    """No existe, está inactivo, no es técnico o es de otra proveedora: no se distingue."""

    def __init__(self):
        super().__init__("No se puede elegir a ese técnico.")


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


def incidents_of_provider(access: Access) -> ColumnElement[bool]:
    """Todas las de la proveedora, para quien responde antes de ser responsable.

    Solo sirve para aceptar o rechazar: no autoriza a leerlas.
    """
    if access.rol not in STAFF:
        return false()
    return Incidencia.empresa_proveedora_id == access.empresa_proveedora_id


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


def find_incident(
    session: Session, access: Access, incident_id: int, reach: Reach = incidents_of
) -> Incidencia:
    row = session.scalar(
        select(Incidencia)
        .where(Incidencia.id == incident_id, reach(access))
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
        if self.suspended():
            raise SuspendedIncident

    def suspended(self) -> bool:
        """El cliente ya se comprobó al reservarlo."""
        ruc = self.session.get_one(Ruc, self.incident.ruc_id, populate_existing=True)
        return self.incident.fecha_suspension is not None or not ruc.estado


def _require_technician(
    session: Session, access: Access, technician_id: int, *, lock: bool = False
) -> None:
    query = select(Usuario.id).where(
        Usuario.id == technician_id,
        Usuario.empresa_proveedora_id == access.empresa_proveedora_id,
        Usuario.rol == Rol.TECNICO,
        Usuario.estado,
    )
    if lock:
        # Nadie puede desactivarlo hasta que termine la transacción.
        query = query.with_for_update(read=True)
    if session.scalar(query) is None:
        raise TechnicianNotAvailable


def _reserve(
    session: Session,
    actor: CurrentSession,
    limit_wait: Callable[[], None],
    client_id: int,
    conversation_id: int,
    technician_id: int | None = None,
) -> tuple[Access, Conversacion]:
    """El cliente queda compartido: no se detiene al resto de sus usuarios.

    Mientras tanto nadie puede desactivarlo, ni cambiar sus RUC ni sus cuentas, porque
    esas operaciones lo reservan en exclusiva. Tampoco se puede desactivar al técnico
    elegido, si se indica uno.
    """
    access, active = lock_for_attention(
        session, actor.access.usuario_id, client_id, limit_wait
    )
    if not active:
        raise InactiveRecord
    limit_wait()
    if technician_id is not None:
        _require_technician(session, access, technician_id, lock=True)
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
    session: Session,
    actor: CurrentSession,
    incident_id: int,
    *,
    reach: Reach = incidents_of,
    technician_id: int | None = None,
    before_waiting: Callable[[Access, Incidencia], None] = lambda *_: None,
) -> Iterator[Case]:
    """Reserva una incidencia y su conversación, y confirma al terminar.

    technician_id es el técnico al que se asigna o se deriva. before_waiting rechaza lo
    que ya se sabe que no se puede, sin ocupar la incidencia. Como todavía puede cambiar,
    quien llama lo comprueba otra vez dentro.
    """
    access = active_user(session, actor.access.usuario_id)
    found = find_incident(session, access, incident_id, reach)
    if technician_id is not None:
        _require_technician(session, access, technician_id)
    before_waiting(access, found)
    client_id, conversation_id = found.cliente_empresarial_id, found.conversacion_id
    session.rollback()
    with saving(session, actor, ("conversacion", conversation_id)) as limit_wait:
        access, conversation = _reserve(
            session, actor, limit_wait, client_id, conversation_id, technician_id
        )
        limit_wait()
        session.execute(
            select(Incidencia.id)
            .where(Incidencia.id == incident_id)
            .with_for_update(key_share=True)
        )
        # Pudo cambiar de responsable mientras se esperaba.
        incident = find_incident(session, access, incident_id, reach)
        yield Case(session, access, limit_wait, conversation, incident)
