"""Sesiones: abrirlas, comprobarlas, renovarlas y cerrarlas.

Hay una por dispositivo y son independientes: cerrar una no afecta a las demás. La
sesión se consulta en PostgreSQL en cada petición, así que cerrarla tiene efecto
inmediato aunque su token de acceso todavía no haya vencido.

validate_session(), renew_session(), log_out(), close_own_session() y
close_other_sessions() confirman los cambios ellas mismas, también cuando rechazan. Si
dependiera de quien llama, un olvido desharía el cierre de una sesión comprometida. Deben
llamarse sin otros cambios pendientes. Las demás no confirman, como el resto de los
servicios.

Orden de los bloqueos: primero el usuario y después la sesión.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from ipaddress import ip_address
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from app.core.tokens import (
    AccessToken,
    InvalidToken,
    RefreshToken,
    create_access_token,
    create_refresh_token,
    read_access_token,
    read_refresh_token,
)
from app.models import SesionUsuario, Usuario
from app.services.audit import Accion, record_activity
from app.services.permissions import Access, AccessDenied, active_user, provider_of
from app.services.reservations import reserved

MAX_DURATION = timedelta(days=30)
INACTIVITY_LIMIT = timedelta(hours=2)

# Segundos que se espera, como máximo, a que otra operación libere la sesión. Si vence,
# AccountBusy: la sesión y sus tokens siguen siendo válidos.
SESSION_WAIT = 2


class TipoDispositivo(StrEnum):
    MOVIL = "MOVIL"
    PC = "PC"


class MotivoRevocacion(StrEnum):
    LOGOUT = "LOGOUT"
    CAMBIO_CONTRASENA = "CAMBIO_CONTRASENA"
    RECUPERACION_CONTRASENA = "RECUPERACION_CONTRASENA"
    ADMINISTRATIVA = "ADMINISTRATIVA"
    EXPIRADA = "EXPIRADA"
    TOKEN_REUTILIZADO = "TOKEN_REUTILIZADO"
    CUENTA_DESACTIVADA = "CUENTA_DESACTIVADA"


class InvalidSession(Exception):
    """Hay que iniciar sesión de nuevo.

    El mensaje es siempre el mismo: no revela si el token es falso, si la sesión se
    cerró o si la cuenta está inactiva.
    """

    def __init__(self):
        super().__init__("La sesión no es válida. Inicia sesión de nuevo.")


class SessionNotFound(Exception):
    """La persona no tiene abierta esa sesión. No revela si es de otra."""

    def __init__(self):
        super().__init__("Esa sesión no existe o ya está cerrada.")


class CloseCurrentSession(Exception):
    """La sesión actual se cierra con log_out(), que además borra la cookie."""

    def __init__(self):
        super().__init__("Es tu sesión actual. Para cerrarla, usa «Cerrar sesión».")


@dataclass(frozen=True)
class SessionTokens:
    """Lo que recibe el dispositivo al abrir o renovar una sesión."""

    access_token: SecretStr
    refresh_token: SecretStr
    sesion: UUID
    mantener_sesion: bool
    fecha_expiracion: datetime


@dataclass(frozen=True)
class CurrentSession:
    """Quién hace la petición y desde qué sesión."""

    access: Access
    token: AccessToken
    tipo_dispositivo: TipoDispositivo

    @property
    def sesion(self) -> UUID:
        return self.token.sesion


def current_time(session: Session) -> datetime:
    """Hora real de PostgreSQL, la misma para todos los servidores.

    Se pide después de obtener los bloqueos: antes no incluiría el tiempo de espera.
    """
    return session.scalar(select(func.clock_timestamp()))


def _locked(session: Session, identificador: UUID) -> SesionUsuario | None:
    """Lee la sesión y la reserva hasta que termine la transacción.

    Dos operaciones sobre la misma se hacen de una en una. populate_existing descarta lo
    que hubiera en memoria.
    """
    return session.scalar(
        select(SesionUsuario)
        .where(SesionUsuario.identificador == identificador)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )


def _has_expired(row: SesionUsuario, now: datetime) -> bool:
    if now >= row.fecha_expiracion:
        return True
    if row.mantener_sesion:
        return False
    return now - row.fecha_ultima_actividad >= INACTIVITY_LIMIT


def _reject(
    session: Session, row: SesionUsuario, motivo: MotivoRevocacion, now: datetime
) -> InvalidSession:
    """Cierra la sesión, lo guarda y devuelve el error que se debe lanzar."""
    row.fecha_revocacion, row.motivo_revocacion = now, motivo
    session.commit()
    return InvalidSession()


def _clean_device(text: str | None) -> str | None:
    """Descripción del dispositivo, sin caracteres invisibles y recortada."""
    limit = SesionUsuario.__table__.c.dispositivo_info.type.length
    visible = "".join(c for c in text or "" if c.isprintable())
    return visible.strip()[:limit] or None


def _clean_ip(text: str | None) -> str | None:
    """La IP es informativa: si no es válida se omite, sin impedir el acceso."""
    try:
        address = ip_address(text or "")
    except ValueError:
        return None
    # PostgreSQL no admite el sufijo de red local de IPv6, como en fe80::1%eth0.
    return None if getattr(address, "scope_id", None) else str(address)


def open_session(
    session: Session,
    key: SecretStr,
    usuario_id: int,
    *,
    tipo_dispositivo: TipoDispositivo,
    mantener_sesion: bool = False,
    dispositivo_info: str | None = None,
    ip_creacion: str | None = None,
) -> SessionTokens:
    """Abre una sesión en un dispositivo. No comprueba la contraseña ni confirma.

    Los tokens no se deben entregar hasta que quien llama ejecute commit(). Si la cuenta
    o su organización no están activas, AccessDenied.
    """
    if mantener_sesion and tipo_dispositivo is not TipoDispositivo.PC:
        raise ValueError("Mantener la sesión iniciada solo está disponible en PC.")

    # Reserva al usuario: si se están cerrando todas sus sesiones o desactivando su
    # cuenta, espera a que termine. Así no queda abierta una sesión que nadie vio.
    active_user(session, usuario_id, lock=True)

    now = current_time(session)
    identificador = uuid4()
    expires = now + MAX_DURATION
    refresh = create_refresh_token(key, identificador, expires)
    session.add(
        SesionUsuario(
            usuario_id=usuario_id,
            identificador=identificador,
            refresh_token_hash=refresh.secret_hash,
            tipo_dispositivo=tipo_dispositivo,
            dispositivo_info=_clean_device(dispositivo_info),
            ip_creacion=_clean_ip(ip_creacion),
            mantener_sesion=mantener_sesion,
            fecha_creacion=now,
            fecha_expiracion=expires,
            fecha_ultima_actividad=now,
        )
    )
    session.flush()
    return SessionTokens(
        access_token=create_access_token(key, usuario_id, identificador),
        refresh_token=refresh.token,
        sesion=identificador,
        mantener_sesion=mantener_sesion,
        fecha_expiracion=expires,
    )


def validate_session(
    session: Session, key: SecretStr, access_token: SecretStr, *, activity: bool = True
) -> CurrentSession:
    """Identifica a quien hace una petición; si no puede continuar, InvalidSession.

    activity indica si la petición procede de una acción de la persona. Las automáticas,
    como recibir mensajes en segundo plano, deben usar False: no alargan la sesión.
    """
    try:
        token = read_access_token(key, access_token)
    except InvalidToken:
        raise InvalidSession from None

    with reserved(session, token.sesion, SESSION_WAIT):
        row = _open_row(session, token)
        now = current_time(session)
        if _has_expired(row, now):
            raise _reject(session, row, MotivoRevocacion.EXPIRADA, now)
        access = _active_access(session, row.usuario_id)

        if activity:
            row.fecha_ultima_actividad = now
        tipo_dispositivo = TipoDispositivo(row.tipo_dispositivo)
        session.commit()
    return CurrentSession(access, token, tipo_dispositivo)


def _open_row(session: Session, token: AccessToken) -> SesionUsuario:
    """Reserva la sesión del token; si se cerró o el token venció, InvalidSession.

    El vencimiento se mira después de reservarla: pudo llegar mientras se esperaba.
    """
    row = _locked(session, token.sesion)
    if (
        row is None
        or row.usuario_id != token.usuario_id
        or row.fecha_revocacion is not None
        or token.has_expired()
    ):
        raise InvalidSession
    return row


def ensure_still_valid(
    session: Session, current: CurrentSession, limit_wait: Callable[[], None]
) -> None:
    """Comprueba otra vez la sesión, tras una espera y antes de modificar datos.

    Reserva antes todas las que tenga abiertas la persona. Así, cerrarlas después no
    obliga a esperar otra vez, y el token no puede vencer entretanto.

    No confirma ni cierra nada: si ya no es válida, InvalidSession.
    """
    open_sessions = session.scalars(
        select(SesionUsuario.identificador)
        .where(
            SesionUsuario.usuario_id == current.token.usuario_id,
            SesionUsuario.fecha_revocacion.is_(None),
        )
        .order_by(SesionUsuario.id)
    ).all()
    # De una en una: PostgreSQL aplica el límite a cada fila, no al total.
    for identificador in open_sessions:
        limit_wait()
        _locked(session, identificador)
    ensure_current(session, current, limit_wait)


def ensure_current(
    session: Session,
    current: CurrentSession,
    limit_wait: Callable[[], None],
    *,
    closed_here: bool = False,
) -> None:
    """Comprueba otra vez la sesión y la reserva; si ya no es válida, InvalidSession.

    Es lo último antes de confirmar, con todos los cambios ya enviados a PostgreSQL: así,
    ni cerrarla ni su vencimiento pueden adelantarse al cambio, aunque enviarlos haya
    hecho esperar. El usuario debe estar reservado antes.

    closed_here indica que esta misma operación, que ya la tenía reservada, acaba de
    cerrarla. En ese caso solo se comprueba que no haya vencido.
    """
    limit_wait()
    if closed_here:
        row = _locked(session, current.sesion)
        if current.token.has_expired():
            raise InvalidSession
    else:
        row = _open_row(session, current.token)
    if _has_expired(row, current_time(session)):
        raise InvalidSession


def ensure_open(session: Session, current: CurrentSession) -> None:
    """Comprueba otra vez la sesión para una lectura, sin reservarla."""
    row = session.scalar(
        select(SesionUsuario)
        .where(SesionUsuario.identificador == current.sesion)
        .execution_options(populate_existing=True)
    )
    if (
        row is None
        or row.fecha_revocacion is not None
        or current.token.has_expired()
        or _has_expired(row, current_time(session))
    ):
        raise InvalidSession


def _active_access(session: Session, usuario_id: int) -> Access:
    """Exige cuenta, cliente y proveedora activos. No cierra la sesión si no lo están.

    Mientras dure la suspensión se rechaza todo; el cierre definitivo corresponde a la
    operación que desactiva la cuenta.
    """
    try:
        return active_user(session, usuario_id)
    except AccessDenied:
        raise InvalidSession from None


def renew_session(
    session: Session,
    key: SecretStr,
    refresh_token: SecretStr,
    *,
    tipo_dispositivo: TipoDispositivo | None = None,
) -> SessionTokens:
    """Cambia el token de renovación por otro nuevo; si no puede, InvalidSession.

    No alarga la duración máxima ni cuenta como actividad: los dispositivos renuevan
    solos, sin que nadie los esté usando.

    Si el token ya se había cambiado, alguien pudo copiarlo: se cierra esa sesión, y
    solo esa. Dos renovaciones a la vez con el mismo token también son una reutilización.

    Con tipo_dispositivo, además, la sesión debe ser de ese tipo. Si no lo es se rechaza
    sin cerrarla ni cambiar su token.
    """
    try:
        token = read_refresh_token(key, refresh_token)
    except InvalidToken:
        # Inventado, alterado o vencido: no demuestra nada sobre ninguna sesión.
        raise InvalidSession from None
    with reserved(session, token.sesion, SESSION_WAIT):
        return _renew(session, key, token, tipo_dispositivo)


def _renew(
    session: Session,
    key: SecretStr,
    token: RefreshToken,
    tipo_dispositivo: TipoDispositivo | None,
) -> SessionTokens:
    row = _locked(session, token.sesion)
    # Si ya estaba cerrada no hay nada que cerrar ni que volver a anotar.
    # Vencido mientras esperaba: igual que si hubiera llegado vencido.
    if row is None or row.fecha_revocacion is not None or token.has_expired():
        raise InvalidSession
    now = current_time(session)
    if not token.is_current(row.refresh_token_hash):
        record_activity(
            session,
            empresa_proveedora_id=provider_of(session, row.usuario_id),
            # No se sabe quién usó el token. El detalle indica a quién afecta.
            usuario_id=None,
            accion=Accion.TOKEN_REUTILIZADO,
            entidad=SesionUsuario.__tablename__,
            entidad_id=row.id,
            detalle={"usuario_afectado_id": row.usuario_id},
        )
        raise _reject(session, row, MotivoRevocacion.TOKEN_REUTILIZADO, now)
    if _has_expired(row, now):
        raise _reject(session, row, MotivoRevocacion.EXPIRADA, now)
    if tipo_dispositivo is not None and row.tipo_dispositivo != tipo_dispositivo:
        raise InvalidSession
    _active_access(session, row.usuario_id)

    refresh = create_refresh_token(key, row.identificador, row.fecha_expiracion)
    row.refresh_token_hash = refresh.secret_hash
    tokens = SessionTokens(
        access_token=create_access_token(key, row.usuario_id, row.identificador),
        refresh_token=refresh.token,
        sesion=row.identificador,
        mantener_sesion=row.mantener_sesion,
        fecha_expiracion=row.fecha_expiracion,
    )
    session.commit()
    return tokens


def _close(session: Session, motivo: MotivoRevocacion, *conditions) -> int:
    """Cierra las sesiones abiertas que cumplan las condiciones y dice cuántas eran.

    Las ya cerradas conservan su fecha y su motivo.
    """
    result = session.execute(
        update(SesionUsuario)
        .where(SesionUsuario.fecha_revocacion.is_(None), *conditions)
        .values(fecha_revocacion=func.clock_timestamp(), motivo_revocacion=motivo)
    )
    return result.rowcount


def log_out(session: Session, current: CurrentSession) -> None:
    """Cierra la sesión actual y confirma el cambio."""
    with reserved(session, current.sesion, SESSION_WAIT):
        close_session(
            session, current.token.usuario_id, current.sesion, MotivoRevocacion.LOGOUT
        )
        session.commit()


def list_open_sessions(
    session: Session, current: CurrentSession, *, limit: int, offset: int
) -> tuple[list[SesionUsuario], int]:
    """Sesiones abiertas de la persona, y cuántas son en total. Primero, la actual.

    Las vencidas no se incluyen, aunque todavía no conste su cierre.
    """
    now = current_time(session)
    query = select(SesionUsuario).where(
        SesionUsuario.usuario_id == current.token.usuario_id,
        SesionUsuario.fecha_revocacion.is_(None),
        # Lo contrario de _has_expired().
        SesionUsuario.fecha_expiracion > now,
        or_(
            SesionUsuario.mantener_sesion,
            SesionUsuario.fecha_ultima_actividad > now - INACTIVITY_LIMIT,
        ),
    )
    total = session.scalar(select(func.count()).select_from(query.subquery()))
    rows = session.scalars(
        query.order_by(
            (SesionUsuario.identificador == current.sesion).desc(),
            SesionUsuario.fecha_ultima_actividad.desc(),
            SesionUsuario.id.desc(),
        )
        .limit(limit)
        .offset(offset)
    ).all()
    return list(rows), total


def close_own_session(
    session: Session, current: CurrentSession, identificador: UUID
) -> None:
    """Cierra la sesión de otro dispositivo de la persona y confirma el cambio."""
    if identificador == current.sesion:
        raise CloseCurrentSession
    closed = _close_from(
        session, current, SesionUsuario.identificador == identificador
    )
    if not closed:
        raise SessionNotFound


def close_other_sessions(session: Session, current: CurrentSession) -> None:
    """Cierra todas las sesiones de la persona menos la actual y confirma el cambio."""
    _close_from(session, current, SesionUsuario.identificador != current.sesion)


def _close_from(session: Session, current: CurrentSession, condition) -> int:
    """Cierra desde la sesión actual otras de la persona, y dice cuántas eran."""
    usuario_id = current.token.usuario_id
    # El turno es de la persona: con el de la sesión, alguien podría ocupar el de otra.
    with reserved(session, usuario_id, SESSION_WAIT) as limit_wait:
        try:
            # Espera a los inicios de sesión en curso: si no, quedaría abierta la sesión
            # que se estuviera abriendo a la vez.
            _lock_user(session, usuario_id)
            ensure_still_valid(session, current, limit_wait)
            limit_wait()
            closed = _close(
                session,
                MotivoRevocacion.LOGOUT,
                SesionUsuario.usuario_id == usuario_id,
                condition,
            )
            ensure_current(session, current, limit_wait)
        except InvalidSession:
            session.rollback()
            raise
        session.commit()
    return closed


def _lock_user(session: Session, usuario_id: int) -> None:
    """Impide abrir sesiones a la persona hasta que termine la transacción."""
    session.execute(
        select(Usuario.id).where(Usuario.id == usuario_id).with_for_update(key_share=True)
    )


def close_session(
    session: Session, usuario_id: int, identificador: UUID, motivo: MotivoRevocacion
) -> bool:
    """Cierra una sesión del usuario. False si no es suya o ya estaba cerrada."""
    return bool(
        _close(
            session,
            motivo,
            SesionUsuario.usuario_id == usuario_id,
            SesionUsuario.identificador == identificador,
        )
    )


def close_all_sessions(
    session: Session, usuario_id: int, motivo: MotivoRevocacion
) -> int:
    """Cierra todas las sesiones de un usuario y devuelve cuántas estaban abiertas."""
    # Espera a los inicios de sesión en curso e impide otros hasta terminar. Sin esto,
    # una sesión que se estuviera abriendo a la vez seguiría activa.
    _lock_user(session, usuario_id)
    return _close(session, motivo, SesionUsuario.usuario_id == usuario_id)


def close_sessions_of(
    session: Session,
    usuario_ids: list[int],
    motivo: MotivoRevocacion,
    limit_wait: Callable[[], None],
) -> int:
    """Como close_all_sessions(), para varias personas y dentro de un plazo."""
    lock_sessions_of(session, usuario_ids, limit_wait)
    return _close(session, motivo, SesionUsuario.usuario_id.in_(usuario_ids))


def lock_sessions_of(
    session: Session, usuario_ids: list[int], limit_wait: Callable[[], None]
) -> None:
    """Reserva a esas personas y sus sesiones abiertas: cerrarlas ya no hará esperar."""
    _lock_all(session, Usuario.id, Usuario.id.in_(usuario_ids), limit_wait)
    # Con las personas reservadas, ya no se pueden abrir más sesiones.
    still_open = and_(
        SesionUsuario.usuario_id.in_(usuario_ids),
        SesionUsuario.fecha_revocacion.is_(None),
    )
    _lock_all(session, SesionUsuario.id, still_open, limit_wait)


def _lock_all(
    session: Session, id_column, condition, limit_wait: Callable[[], None]
) -> None:
    """Reserva todas esas filas sin superar el plazo.

    PostgreSQL aplica el límite a cada fila, no al total. Por eso se reservan primero, de
    una vez, las que están libres, y después se espera a las demás de una en una.
    """
    query = select(id_column).where(condition).order_by(id_column)
    free = set(session.scalars(query.with_for_update(key_share=True, skip_locked=True)))
    for id in session.scalars(query).all():
        if id not in free:
            limit_wait()
            session.execute(
                select(id_column)
                .where(id_column == id)
                .with_for_update(key_share=True)
            )
