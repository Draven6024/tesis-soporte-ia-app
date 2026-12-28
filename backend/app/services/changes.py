"""Cambios de clientes, cuentas y lo que contienen: permiso, reserva y confirmación.

Para ellos, change() es la única entrada. Comprueba el permiso, reserva lo necesario en
el orden acordado, vuelve a comprobarlo y lo confirma todo junto, o nada. Antes de
confirmar comprueba también que la sesión de quien actúa siga abierta. Esa última parte,
saving(), la usan también las conversaciones y las incidencias.
"""

from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import ClienteEmpresarial
from app.services.audit import Accion, record_activity
from app.services.permissions import (
    Access,
    Permiso,
    lock_for_change,
    require_permission,
)
from app.services.reservations import reserved
from app.services.sessions import CurrentSession, ensure_current

# Segundos que se espera, como máximo, a que termine otro cambio del mismo cliente.
CHANGE_WAIT = 2


class InactiveRecord(Exception):
    def __init__(self):
        super().__init__("El registro está inactivo y no se puede modificar.")


class DuplicateClient(Exception):
    def __init__(self):
        super().__init__("Ya existe un cliente con ese nombre.")


class DuplicateRuc(Exception):
    def __init__(self):
        super().__init__("Ese número de RUC ya está registrado.")


class DuplicateEmail(Exception):
    def __init__(self):
        super().__init__("Ese correo ya pertenece a una cuenta.")


class DuplicateUsername(Exception):
    def __init__(self):
        super().__init__("Ese nombre de usuario ya está en uso.")


class DuplicateMessage(Exception):
    """El identificador del envío ya se usó para otra cosa."""

    def __init__(self):
        super().__init__("Ese identificador de envío ya se usó con otro contenido.")


# Lo decide PostgreSQL al guardar: comprobarlo antes no bastaría si dos personas
# registran lo mismo a la vez.
_DUPLICATES = {
    "uq_cliente_empresarial_empresa_proveedora_id_nombre": DuplicateClient,
    "uq_ruc_empresa_proveedora_id_numero_ruc": DuplicateRuc,
    "uq_usuario_correo": DuplicateEmail,
    "uq_usuario_nombre_usuario": DuplicateUsername,
    "uq_mensaje_remitente_usuario_id_identificador_envio": DuplicateMessage,
}


@dataclass(frozen=True)
class Change:
    """Un cambio en curso, con todo ya reservado."""

    session: Session
    access: Access
    # None si no se actúa sobre un cliente concreto.
    client: ClienteEmpresarial | None
    limit_wait: Callable[[], None]

    def save(self) -> None:
        save(self.session, self.limit_wait)

    def record(self, accion: Accion, row, **detalle) -> None:
        """Anota en la auditoría lo que se hace con ese registro."""
        record_activity(
            self.session,
            empresa_proveedora_id=self.access.empresa_proveedora_id,
            usuario_id=self.access.usuario_id,
            accion=accion,
            entidad=row.__tablename__,
            entidad_id=row.id,
            detalle=detalle,
        )


def save(session: Session, limit_wait: Callable[[], None]) -> None:
    """Envía los cambios. Si otra persona guarda lo mismo a la vez, espera."""
    limit_wait()
    try:
        session.flush()
    except IntegrityError as error:
        duplicate = _DUPLICATES.get(error.orig.diag.constraint_name)
        if duplicate is None:
            raise
        raise duplicate from None


@contextmanager
def saving(
    session: Session,
    actor: CurrentSession,
    turn: Hashable,
    until: float | None = None,
) -> Iterator[Callable[[], None]]:
    """Espera turno y, al terminar, lo confirma todo junto, o nada.

    Quien llama comprueba el acceso antes, para no ocupar turnos ajenos, y otra vez
    dentro, con todo reservado. Entrega la función que limita las esperas. until es la
    hora límite (de monotonic), si la operación ya empezó a esperar antes.
    """
    seconds = CHANGE_WAIT if until is None else max(0, until - monotonic())
    with reserved(session, turn, seconds) as limit_wait:
        try:
            yield limit_wait
            save(session, limit_wait)
            # Lo último, porque pudo cerrarse o vencer durante cualquiera de las esperas.
            ensure_current(session, actor, limit_wait)
            # La respuesta usa estos datos: así no hace falta volver a leerlos.
            session.expire_on_commit = False
            session.commit()
        except Exception:
            # Libera las filas antes que el turno.
            session.rollback()
            raise


@contextmanager
def change(
    session: Session,
    actor: CurrentSession,
    permiso: Permiso,
    client_id: int | None = None,
    *,
    even_if_inactive: bool = False,
) -> Iterator[Change]:
    """Abre un cambio y lo confirma al terminar. Debe llamarse sin otros pendientes.

    Un cliente inactivo es de solo lectura; even_if_inactive es para reactivarlo.
    """
    usuario_id = actor.access.usuario_id
    # Antes de esperar turno, para que nadie ocupe los de un cliente ajeno.
    access = require_permission(
        session, usuario_id, permiso, cliente_empresarial_id=client_id
    )
    session.rollback()
    if client_id is None:
        turn = ("proveedora", access.empresa_proveedora_id)
    else:
        turn = ("cliente", client_id)

    with saving(session, actor, turn) as limit_wait:
        access, client = lock_for_change(
            session,
            usuario_id,
            permiso,
            limit_wait,
            cliente_empresarial_id=client_id,
        )
        if client is not None and not client.estado and not even_if_inactive:
            raise InactiveRecord
        yield Change(session, access, client, limit_wait)
