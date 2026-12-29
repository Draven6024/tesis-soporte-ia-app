"""Enlaces para recuperar la contraseña: crearlos, comprobarlos y revocarlos.

Quien tiene un enlace puede fijar la contraseña de esa cuenta. Se entrega una sola vez y
aquí solo se guarda su hash. Sirve una vez y durante 24 horas, y cada cuenta tiene como
máximo uno pendiente.

Ninguna función confirma los cambios.
"""

import hashlib
import secrets

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from pydantic import SecretStr
from sqlalchemy import func, literal, select, text
from sqlalchemy.orm import Session

from app.models import Rol, TokenRecuperacion, Usuario
from app.services.audit import Accion, record_activity
from app.services.batches import one_of
from app.services.changes import Change
from app.services.permissions import (
    AccessDenied,
    active_user,
    lock_active_organizations,
)
from app.services.sessions import MotivoRevocacion, close_sessions_of, current_time

LINK_LIFETIME = timedelta(hours=24)
# Como máximo, 3 enlaces por cuenta en cada periodo de 15 minutos.
MAX_LINKS = 3
LINKS_PERIOD = timedelta(minutes=15)


class InvalidLink(Exception):
    """No existe, venció, ya se usó, se revocó o la cuenta no está activa.

    El mensaje es siempre el mismo: no revela cuál de esas cosas ocurre.
    """

    def __init__(self):
        super().__init__("El enlace no es válido o ya venció. Solicita uno nuevo.")


class TooManyLinks(Exception):
    def __init__(self):
        super().__init__(
            f"Ya se generaron {MAX_LINKS} enlaces para esta cuenta en los últimos"
            f" {LINKS_PERIOD.seconds // 60} minutos. Inténtalo más tarde."
        )


class AdminNotFound(Exception):
    def __init__(self):
        super().__init__("No hay un administrador activo con ese correo.")


@dataclass(frozen=True)
class RecoveryLink:
    """Lo que se entrega. La web formará el enlace completo con el token."""

    token: SecretStr
    fecha_expiracion: datetime


class MotivoEnlace(StrEnum):
    """Por qué se revoca un enlace. Se guarda en la auditoría."""

    MANUAL = "MANUAL"
    NUEVO_ENLACE = "NUEVO_ENLACE"
    CORREO_CORREGIDO = "CORREO_CORREGIDO"
    CAMBIO_CONTRASENA = "CAMBIO_CONTRASENA"
    CUENTA_DESACTIVADA = "CUENTA_DESACTIVADA"
    CLIENTE_DESACTIVADO = "CLIENTE_DESACTIVADO"


def _hash(token: SecretStr) -> str:
    # SHA-256 basta porque el token es aleatorio y largo, a diferencia de una contraseña.
    return hashlib.sha256(token.get_secret_value().encode()).hexdigest()


def create_link(
    session: Session,
    usuario_id: int,
    limit_wait: Callable[[], None],
    *,
    empresa_proveedora_id: int,
    responsable_id: int | None,
) -> RecoveryLink:
    """Crea un enlace y revoca el anterior. El usuario debe estar reservado."""
    now = current_time(session)
    recent = session.scalar(
        select(func.count()).where(
            TokenRecuperacion.usuario_id == usuario_id,
            TokenRecuperacion.fecha_creacion > now - LINKS_PERIOD,
        )
    )
    if recent >= MAX_LINKS:
        raise TooManyLinks
    revoke_links(
        session,
        [usuario_id],
        MotivoEnlace.NUEVO_ENLACE,
        limit_wait,
        empresa_proveedora_id=empresa_proveedora_id,
        responsable_id=responsable_id,
    )
    token = SecretStr(secrets.token_urlsafe(32))
    link = TokenRecuperacion(
        usuario_id=usuario_id,
        token_hash=_hash(token),
        fecha_creacion=now,
        fecha_expiracion=now + LINK_LIFETIME,
    )
    session.add(link)
    session.flush()
    record_activity(
        session,
        empresa_proveedora_id=empresa_proveedora_id,
        usuario_id=responsable_id,
        accion=Accion.ENLACE_GENERADO,
        entidad=TokenRecuperacion.__tablename__,
        entidad_id=link.id,
        detalle={"usuario_afectado_id": usuario_id},
    )
    return RecoveryLink(token, now + LINK_LIFETIME)


def create_admin_link(session: Session, correo: str) -> RecoveryLink:
    """Crea un enlace para un administrador. Solo la usa el script local.

    Nadie dentro del sistema puede hacerlo: por eso no consta un responsable.
    """

    def limit_wait() -> None:
        session.execute(text("SET LOCAL lock_timeout = '10s'"))

    limit_wait()
    usuario_id = session.scalar(
        select(Usuario.id).where(
            Usuario.rol == Rol.ADMINISTRADOR_SOPORTE,
            func.lower(Usuario.correo.collate("pg_c_utf8"))
            == func.lower(literal(correo).collate("pg_c_utf8")),
        )
    )
    try:
        access = active_user(session, usuario_id)
        lock_active_organizations(session, access, limit_wait)
        session.execute(
            select(Usuario.id)
            .where(Usuario.id == usuario_id)
            .with_for_update(key_share=True)
        )
        # Se comprueba otra vez: pudo desactivarse mientras se esperaba.
        active_user(session, usuario_id)
    except AccessDenied:
        raise AdminNotFound from None
    return create_link(
        session,
        usuario_id,
        limit_wait,
        empresa_proveedora_id=access.empresa_proveedora_id,
        responsable_id=None,
    )


def find_link(
    session: Session, token: SecretStr, *, lock: bool = False
) -> TokenRecuperacion:
    """Enlace pendiente con ese token; si no lo hay, InvalidLink.

    Con lock, nadie más puede usarlo ni revocarlo hasta que termine la transacción.
    """
    query = select(TokenRecuperacion).where(
        TokenRecuperacion.token_hash == _hash(token),
        TokenRecuperacion.fecha_uso.is_(None),
        TokenRecuperacion.fecha_revocacion.is_(None),
        TokenRecuperacion.fecha_expiracion > func.clock_timestamp(),
    )
    if lock:
        query = query.with_for_update(key_share=True)
    link = session.scalars(query).one_or_none()
    if link is None:
        raise InvalidLink
    if lock:
        # La consulta mira la hora antes de esperar la fila: hay que mirarla otra vez.
        ensure_not_expired(session, link)
    return link


def ensure_not_expired(session: Session, link: TokenRecuperacion) -> None:
    """Compara el vencimiento con la hora de este momento; si venció, InvalidLink."""
    if link.fecha_expiracion <= current_time(session):
        raise InvalidLink


def revoke_links(
    session: Session,
    usuario_ids: list[int],
    motivo: MotivoEnlace,
    limit_wait: Callable[[], None],
    *,
    empresa_proveedora_id: int,
    responsable_id: int | None,
) -> int:
    """Revoca los enlaces pendientes y anota cada uno. Devuelve cuántos eran.

    Los usuarios deben estar reservados: así nadie genera ni usa un enlace entretanto.
    """
    limit_wait()
    pending = session.scalars(
        select(TokenRecuperacion)
        .where(
            one_of(TokenRecuperacion.usuario_id, usuario_ids),
            TokenRecuperacion.fecha_uso.is_(None),
            TokenRecuperacion.fecha_revocacion.is_(None),
            TokenRecuperacion.fecha_expiracion > func.clock_timestamp(),
        )
        .order_by(TokenRecuperacion.id)
    ).all()
    for link in pending:
        link.fecha_revocacion = func.clock_timestamp()
        record_activity(
            session,
            empresa_proveedora_id=empresa_proveedora_id,
            usuario_id=responsable_id,
            accion=Accion.ENLACE_REVOCADO,
            entidad=TokenRecuperacion.__tablename__,
            entidad_id=link.id,
            detalle={"usuario_afectado_id": link.usuario_id, "motivo": motivo},
        )
    return len(pending)


def close_access(
    current: Change,
    usuario_ids: list[int],
    motivo: MotivoRevocacion,
    enlaces: MotivoEnlace,
) -> None:
    """Cierra todas las sesiones de esas personas y revoca sus enlaces pendientes."""
    close_sessions_of(current.session, usuario_ids, motivo, current.limit_wait)
    revoke_links(
        current.session,
        usuario_ids,
        enlaces,
        current.limit_wait,
        empresa_proveedora_id=current.access.empresa_proveedora_id,
        responsable_id=current.access.usuario_id,
    )
