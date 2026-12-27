"""Iniciar sesión, y cambiar o recuperar la contraseña y el nombre de usuario.

log_in() confirma los cambios ella misma, también cuando rechaza: si dependiera de quien
llama, un olvido dejaría sin contar los intentos fallidos. Las demás no confirman, como
el resto de los servicios.

Los hashes tardan a propósito. Mientras se calculan no se ocupa ninguna fila ni ninguna
conexión, que otras personas necesitan; después se comprueba que la contraseña siga
siendo la misma. Por eso todas deben llamarse sin una transacción abierta.

Orden de los bloqueos: proveedora, cliente, usuario y sesiones. Ninguna espera es
indefinida: una cuenta ocupada no debe dejar a las demás sin conexiones.
"""

import logging
from dataclasses import dataclass
from datetime import timedelta
from time import monotonic

from pydantic import SecretStr
from sqlalchemy import delete, func, literal, select
from sqlalchemy.orm import Session

from app.core.passwords import (
    generate_temporary_password,
    hash_password,
    verify_password,
)
from app.models import HistorialContrasena, Rol, Usuario
from app.services.changes import save
from app.services.fields import unify
from app.services.permissions import (
    AccessDenied,
    active_user,
    lock_active_organizations,
)
from app.services.recovery import (
    InvalidLink,
    MotivoEnlace,
    ensure_not_expired,
    find_link,
    revoke_links,
)
from app.services.reservations import AccountBusy, reserved
from app.services.sessions import (
    CurrentSession,
    MotivoRevocacion,
    SessionTokens,
    TipoDispositivo,
    close_all_sessions,
    close_sessions_of,
    current_time,
    ensure_current,
    ensure_still_valid,
    lock_sessions_of,
    open_session,
)

logger = logging.getLogger(__name__)

MAX_FAILED_ATTEMPTS = 5
LOCK_DURATION = timedelta(minutes=15)
PREVIOUS_PASSWORDS = 3

# Segundos entre el cálculo del hash y la respuesta de un rechazo. Contar el intento de
# una cuenta que existe lleva unos milisegundos más, y esta pausa oculta la diferencia.
REFUSAL_DELAY = 0.3

# Segundos que se espera, como máximo, a que otra operación libere la cuenta. Al iniciar
# sesión debe ser menor que la pausa: si no, una cuenta ocupada tardaría más en responder
# que una inexistente.
LOGIN_WAIT = 0.2
CHANGE_WAIT = 2

_NEWEST_FIRST = (
    HistorialContrasena.fecha_creacion.desc(),
    HistorialContrasena.id.desc(),
)

# Se compara con este hash cuando la cuenta no existe. Así la respuesta tarda lo mismo
# y no revela qué cuentas hay. Nadie conoce su contraseña, que se descarta aquí.
_NO_ACCOUNT_HASH = hash_password(generate_temporary_password())


class InvalidCredentials(Exception):
    """No se puede iniciar sesión.

    El mensaje es siempre el mismo: no revela si la cuenta existe, si está bloqueada o
    inactiva, ni qué dato es incorrecto. Para que tampoco lo revele el tiempo, no se debe
    responder antes de respond_at (reloj monotonic). Quien llama espera, sin ocupar
    entretanto una conexión.
    """

    def __init__(self, respond_at: float):
        self.respond_at = respond_at
        super().__init__(
            "No se pudo iniciar sesión. Revisa tus datos. Tras varios intentos fallidos,"
            " el acceso se bloquea durante unos minutos."
        )


class WrongCurrentPassword(Exception):
    """La contraseña actual no es correcta. No cuenta para el bloqueo."""

    def __init__(self):
        super().__init__("La contraseña actual no es correcta.")


class UsernameNotAllowed(Exception):
    def __init__(self):
        super().__init__(
            "Solo puedes cambiar el nombre de usuario que ya tienes, no agregarlo ni"
            " quitarlo."
        )


class PasswordAlreadyUsed(ValueError):
    """La contraseña nueva es la actual o una de las anteriores."""

    def __init__(self):
        super().__init__(
            "La contraseña nueva debe ser distinta de la actual y de las"
            f" {PREVIOUS_PASSWORDS} anteriores."
        )


@dataclass(frozen=True)
class Login:
    """Resultado de iniciar sesión."""

    tokens: SessionTokens
    debe_cambiar_contrasena: bool


def _find(session: Session, identificador: str) -> tuple[int | None, str]:
    """Id y hash de la cuenta con ese correo o nombre de usuario.

    Los correos llevan @ y los nombres de usuario no pueden: basta con buscar en uno. La
    comparación es la misma de los índices únicos, sin distinguir mayúsculas.
    """
    text = unify(identificador)
    # PostgreSQL no admite algunos caracteres invisibles, que ninguna cuenta tiene.
    if text.isprintable():
        column = Usuario.correo if "@" in text else Usuario.nombre_usuario
        row = session.execute(
            select(Usuario.id, Usuario.contrasena_hash).where(
                func.lower(column.collate("pg_c_utf8"))
                == func.lower(literal(text).collate("pg_c_utf8"))
            )
        ).one_or_none()
        if row is not None:
            return row.id, row.contrasena_hash
    return None, _NO_ACCOUNT_HASH


def _require_no_transaction(session: Session) -> None:
    """Evita que rollback() descarte cambios de quien llama."""
    if session.in_transaction():
        raise RuntimeError("Debe llamarse sin una transacción abierta.")


def _locked_user(session: Session, usuario_id: int | None) -> Usuario | None:
    """Lee al usuario y lo reserva hasta que termine la transacción."""
    return session.scalars(
        select(Usuario)
        .where(Usuario.id == usuario_id)
        .with_for_update(key_share=True)
    ).one_or_none()


def log_in(
    session: Session,
    key: SecretStr,
    identificador: str,
    contrasena: SecretStr,
    *,
    tipo_dispositivo: TipoDispositivo,
    mantener_sesion: bool = False,
    dispositivo_info: str | None = None,
    ip_creacion: str | None = None,
) -> Login:
    """Abre una sesión con el correo o el nombre de usuario; si no, InvalidCredentials.

    Con una contraseña temporal también se abre: hace falta para poder cambiarla. Quien
    llama debe impedir cualquier otra operación mientras debe_cambiar_contrasena.
    """
    _require_no_transaction(session)
    usuario_id, saved_hash = _find(session, identificador)
    # Solo se ha leído: devuelve la conexión mientras se calcula el hash.
    session.rollback()
    matches = verify_password(contrasena, saved_hash)
    respond_at = monotonic() + REFUSAL_DELAY

    # Una cuenta inexistente también tiene su turno, para tardar lo mismo.
    account = usuario_id or unify(identificador).lower()
    try:
        with reserved(session, account, LOGIN_WAIT):
            login = _open_if_allowed(
                session,
                key,
                usuario_id,
                identificador,
                saved_hash,
                matches,
                tipo_dispositivo=tipo_dispositivo,
                mantener_sesion=mantener_sesion,
                dispositivo_info=dispositivo_info,
                ip_creacion=ip_creacion,
            )
    except AccountBusy:
        # El intento no se ha contado, pero tampoco se revela si acertó. Un error distinto
        # indicaría que la cuenta existe.
        logger.warning("Inicio de sesión rechazado: la cuenta seguía ocupada.")
        login = None
    if login is None:
        raise InvalidCredentials(respond_at)
    return login


def _open_if_allowed(
    session: Session,
    key: SecretStr,
    usuario_id: int | None,
    identificador: str,
    checked_hash: str,
    matches: bool,
    **device,
) -> Login | None:
    """Cuenta el intento, abre la sesión si procede y lo confirma todo junto."""
    login = None
    if _count_attempt(session, usuario_id, identificador, checked_hash, matches):
        user = session.get_one(Usuario, usuario_id)
        try:
            tokens = open_session(session, key, usuario_id, **device)
        except AccessDenied:
            # Su organización se suspendió en este instante: mismo rechazo que siempre.
            session.rollback()
            return None
        login = Login(tokens, user.debe_cambiar_contrasena)
    session.commit()
    return login


def _count_attempt(
    session: Session,
    usuario_id: int | None,
    identificador: str,
    checked_hash: str,
    matches: bool,
) -> bool:
    """Anota el resultado del intento y dice si la persona puede entrar.

    Con la fila reservada, los intentos simultáneos se cuentan de uno en uno. Si la cuenta
    no existe se hacen las mismas consultas, para tardar casi lo mismo.
    """
    user = _locked_user(session, usuario_id)
    now = current_time(session)
    # Con la fila reservada, ese correo o nombre de usuario ya no puede cambiar.
    current_id, current_hash = _find(session, identificador)
    if user is None or (current_id, current_hash) != (usuario_id, checked_hash):
        # No existe, o sus datos de acceso cambiaron mientras se comprobaba.
        return False

    if user.bloqueado_hasta is not None:
        if now < user.bloqueado_hasta:
            # Ni siquiera con la contraseña correcta. Tampoco se alarga el bloqueo.
            return False
        user.intentos_fallidos, user.bloqueado_hasta = 0, None

    if not matches:
        user.intentos_fallidos += 1
        if user.intentos_fallidos >= MAX_FAILED_ATTEMPTS:
            user.bloqueado_hasta = now + LOCK_DURATION
        return False

    try:
        active_user(session, usuario_id)
    except AccessDenied:
        return False
    user.intentos_fallidos, user.ultimo_acceso = 0, now
    return True


def change_password(
    session: Session,
    usuario_id: int,
    *,
    actual: SecretStr,
    nueva: SecretStr,
    current: CurrentSession | None = None,
) -> None:
    """Cambia la contraseña, cierra todas las sesiones y revoca los enlaces pendientes.

    Sirve tanto para sustituir la temporal como para un cambio voluntario. Puede lanzar
    WrongCurrentPassword, PasswordPolicyError, PasswordAlreadyUsed, AccessDenied o
    AccountBusy.

    No confirma los cambios: el hash, el historial, las sesiones y los enlaces pertenecen
    a la transacción de quien llama, y se guardan o se descartan juntos. No cambia el
    contador de intentos ni un bloqueo en curso.

    current es la sesión desde la que se pide. Se comprueba otra vez justo antes de
    modificar nada, porque pudo cerrarse o vencer durante los cálculos: InvalidSession.
    """
    _require_no_transaction(session)
    active_user(session, usuario_id)
    current_hash, history = _read_passwords(session, usuario_id)
    # Solo se ha leído: devuelve la conexión mientras se calculan los hashes. Si la
    # contraseña o el historial cambian entretanto, se detecta después.
    session.rollback()

    if not verify_password(actual, current_hash):
        raise WrongCurrentPassword
    new_hash = _hash_if_new(nueva, current_hash, history)

    # Si algo falla a partir de aquí se deshace todo, aunque quien llama capture el
    # error y confirme el resto de su trabajo.
    with (
        reserved(session, usuario_id, CHANGE_WAIT) as limit_wait,
        session.begin_nested(),
    ):
        # Hasta que termine la transacción nadie puede suspender a la proveedora ni al
        # cliente, ni desactivar al usuario.
        access = active_user(session, usuario_id)
        lock_active_organizations(session, access, limit_wait)
        limit_wait()
        user = _locked_user(session, usuario_id)
        if user.contrasena_hash != current_hash:
            # Otro cambio terminó antes: la que se comprobó ya no es la actual.
            raise WrongCurrentPassword
        # Se comprueba otra vez: pudo desactivarse mientras se esperaba.
        active_user(session, usuario_id)
        if current is not None:
            ensure_still_valid(session, current, limit_wait)

        _save_password(session, user, new_hash, history)
        # Quien tuviera un enlace podría sustituir la contraseña recién elegida.
        revoke_links(
            session,
            [usuario_id],
            MotivoEnlace.CAMBIO_CONTRASENA,
            limit_wait,
            empresa_proveedora_id=access.empresa_proveedora_id,
            responsable_id=usuario_id,
        )
        close_all_sessions(session, usuario_id, MotivoRevocacion.CAMBIO_CONTRASENA)
        save(session, limit_wait)
        if current is not None:
            # Lo último: enviar cualquiera de los cambios pudo hacer esperar.
            ensure_current(session, current, limit_wait, closed_here=True)


def _read_passwords(session: Session, usuario_id: int) -> tuple[str, list[str]]:
    """Hash de la contraseña actual y los del historial, del más nuevo al más antiguo."""
    current_hash = session.scalars(
        select(Usuario.contrasena_hash).where(Usuario.id == usuario_id)
    ).one()
    history = session.scalars(
        select(HistorialContrasena.contrasena_hash)
        .where(HistorialContrasena.usuario_id == usuario_id)
        .order_by(*_NEWEST_FIRST)
        .limit(PREVIOUS_PASSWORDS + 1)
    ).all()
    return current_hash, list(history)


def _hash_if_new(nueva: SecretStr, current_hash: str, history: list[str]) -> str:
    """Hash de la contraseña nueva, si cumple la política y no repite otra."""
    new_hash = hash_password(nueva)
    previous = [saved for saved in history if saved != current_hash]
    for saved in (current_hash, *previous[:PREVIOUS_PASSWORDS]):
        if verify_password(nueva, saved):
            raise PasswordAlreadyUsed
    return new_hash


def _save_password(
    session: Session, user: Usuario, new_hash: str, history: list[str]
) -> None:
    """Sustituye la contraseña y actualiza el historial. El usuario está reservado."""
    current_hash = user.contrasena_hash
    user.contrasena_hash = new_hash
    user.debe_cambiar_contrasena = False
    if current_hash not in history:
        # Toda cuenta debería crearse con su registro inicial. Si faltara, esta
        # contraseña se podría repetir más adelante.
        _remember(session, user.id, current_hash)
    _remember(session, user.id, new_hash)
    _forget_oldest(session, user.id)


def recover_password(session: Session, token: SecretStr, nueva: SecretStr) -> None:
    """Fija la contraseña con un enlace y cierra todas las sesiones de la cuenta.

    Puede lanzar InvalidLink, PasswordPolicyError, PasswordAlreadyUsed o AccountBusy. Una
    contraseña rechazada no gasta el enlace. No levanta un bloqueo por intentos.

    No confirma los cambios, como change_password().
    """
    _require_no_transaction(session)
    # Antes de los hashes, que tardan: un enlace falso no debe provocarlos.
    usuario_id = find_link(session, token).usuario_id
    try:
        active_user(session, usuario_id)
    except AccessDenied:
        raise InvalidLink from None
    current_hash, history = _read_passwords(session, usuario_id)
    session.rollback()
    new_hash = _hash_if_new(nueva, current_hash, history)

    with (
        reserved(session, usuario_id, CHANGE_WAIT) as limit_wait,
        session.begin_nested(),
    ):
        try:
            access = active_user(session, usuario_id)
            lock_active_organizations(session, access, limit_wait)
            limit_wait()
            user = _locked_user(session, usuario_id)
            active_user(session, usuario_id)
        except AccessDenied:
            raise InvalidLink from None
        # El enlace se comprueba con todo ya reservado, porque pudo usarse, revocarse o
        # vencer durante cualquiera de las esperas.
        lock_sessions_of(session, [usuario_id], limit_wait)
        limit_wait()
        link = find_link(session, token, lock=True)
        if user.contrasena_hash != current_hash:
            # La cambió su dueño a la vez: hay que comparar la nueva otra vez.
            raise AccountBusy
        link.fecha_uso = func.clock_timestamp()
        _save_password(session, user, new_hash, history)
        close_sessions_of(
            session, [usuario_id], MotivoRevocacion.RECUPERACION_CONTRASENA, limit_wait
        )
        save(session, limit_wait)
        # Lo último: enviar cualquiera de los cambios pudo hacer esperar.
        ensure_not_expired(session, link)


def change_username(
    session: Session,
    usuario_id: int,
    *,
    actual: SecretStr,
    nombre_usuario: str | None,
    current: CurrentSession,
) -> None:
    """Cambia el nombre de usuario propio. No cierra las sesiones.

    El técnico puede agregarlo, cambiarlo o quitarlo (None). El trabajador solo puede
    cambiar el que ya tiene. Los demás roles no lo usan. Una contraseña incorrecta no
    cuenta para el bloqueo.

    No confirma los cambios, como change_password().
    """
    _require_no_transaction(session)
    if active_user(session, usuario_id).rol not in (Rol.TECNICO, Rol.TRABAJADOR):
        raise AccessDenied
    current_hash, _ = _read_passwords(session, usuario_id)
    session.rollback()
    if not verify_password(actual, current_hash):
        raise WrongCurrentPassword

    with (
        reserved(session, usuario_id, CHANGE_WAIT) as limit_wait,
        session.begin_nested(),
    ):
        access = active_user(session, usuario_id)
        lock_active_organizations(session, access, limit_wait)
        limit_wait()
        user = _locked_user(session, usuario_id)
        if user.contrasena_hash != current_hash:
            raise WrongCurrentPassword
        active_user(session, usuario_id)
        ensure_still_valid(session, current, limit_wait)
        if user.rol == Rol.TRABAJADOR and None in (user.nombre_usuario, nombre_usuario):
            raise UsernameNotAllowed
        user.nombre_usuario = nombre_usuario
        # Si otra persona está guardando ese mismo nombre, aquí se espera otra vez, y la
        # sesión pudo vencer.
        save(session, limit_wait)
        ensure_current(session, current, limit_wait)


def _remember(session: Session, usuario_id: int, password_hash: str) -> None:
    session.add(
        HistorialContrasena(
            usuario_id=usuario_id,
            contrasena_hash=password_hash,
            fecha_creacion=func.clock_timestamp(),
        )
    )
    session.flush()


def _forget_oldest(session: Session, usuario_id: int) -> None:
    """Conserva solo la contraseña actual y las anteriores que no se pueden repetir."""
    needed = (
        select(HistorialContrasena.id)
        .where(HistorialContrasena.usuario_id == usuario_id)
        .order_by(*_NEWEST_FIRST)
        .limit(PREVIOUS_PASSWORDS + 1)
    )
    session.execute(
        delete(HistorialContrasena).where(
            HistorialContrasena.usuario_id == usuario_id,
            HistorialContrasena.id.not_in(needed),
        )
    )
