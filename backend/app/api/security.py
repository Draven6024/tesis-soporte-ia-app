"""Quién hace cada petición, desde dónde, y la cookie de la web.

Hay dos canales para el token de renovación, y no se mezclan:

- PC (web): solo en una cookie que JavaScript no puede leer. Como el navegador la envía
  por su cuenta, hay que comprobar qué página hizo la petición.
- Móvil: solo en el JSON. Se rechaza todo lo que proceda de un navegador. Si no, un
  código malicioso en la web podría declararse móvil para recibir el token en el JSON.
"""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import SecretStr
from sqlalchemy.orm import Session

from app.db.session import get_session
from app.services.sessions import (
    CurrentSession,
    InvalidSession,
    SessionTokens,
    TipoDispositivo,
    ensure_open,
    validate_session,
)

COOKIE = "refresh_token"
WEB_HEADER = "X-Soporte-Web"
BACKGROUND_HEADER = "X-Segundo-Plano"
# Limita la cookie a los endpoints de autenticación.
AUTH_PATH = "/auth"


class UntrustedOrigin(Exception):
    """La petición no llega por el canal que corresponde."""

    def __init__(self):
        super().__init__("La petición no procede de una aplicación autorizada.")


class TemporaryPassword(Exception):
    """Falta cambiar la contraseña temporal."""

    def __init__(self):
        super().__init__("Debes cambiar tu contraseña temporal antes de continuar.")


DatabaseSession = Annotated[Session, Depends(get_session)]


def get_key(request: Request) -> SecretStr:
    return request.app.state.settings.jwt_secret


Key = Annotated[SecretStr, Depends(get_key)]


# --- Canal ---


@dataclass(frozen=True)
class Channel:
    """Por dónde llega una petición."""

    from_browser: bool
    from_our_web: bool

    def require(self, tipo_dispositivo: TipoDispositivo) -> None:
        """Exige el canal propio de cada dispositivo; si no, UntrustedOrigin."""
        if tipo_dispositivo is TipoDispositivo.PC:
            allowed = self.from_our_web
        else:
            allowed = not self.from_browser
        if not allowed:
            raise UntrustedOrigin


def read_channel(
    request: Request,
    web_header: Annotated[
        str | None,
        Header(alias=WEB_HEADER, description="La web debe enviar siempre 1."),
    ] = None,
) -> Channel:
    """Una página no puede falsear ni quitar Origin ni las cabeceras Sec-Fetch.

    La cabecera propia es otra barrera: para enviarla desde otro origen, el navegador
    pide antes permiso a esta API (CORS), que solo lo da a los orígenes de WEB_ORIGINS.
    """
    origin = request.headers.get("origin")
    return Channel(
        from_browser=origin is not None
        or COOKIE in request.cookies
        or any(name.startswith("sec-fetch-") for name in request.headers),
        from_our_web=origin in request.app.state.settings.web_origins
        and web_header == "1",
    )


CurrentChannel = Annotated[Channel, Depends(read_channel)]


# --- Cookie ---

# HttpOnly: JavaScript no puede leerla. Secure: solo viaja cifrada (los navegadores
# admiten localhost). SameSite=Strict: no se envía desde otros sitios. No se pueden
# desactivar por configuración.
_COOKIE_ATTRIBUTES = {
    "path": AUTH_PATH,
    "httponly": True,
    "secure": True,
    "samesite": "strict",
}


def set_refresh_cookie(response: Response, tokens: SessionTokens) -> None:
    """Sin «Mantener sesión iniciada», desaparece al cerrar el navegador."""
    response.set_cookie(
        COOKIE,
        tokens.refresh_token.get_secret_value(),
        expires=tokens.fecha_expiracion if tokens.mantener_sesion else None,
        **_COOKIE_ATTRIBUTES,
    )


def clear_refresh_cookie(response: Response, current: CurrentSession) -> None:
    """Borra la cookie, si la sesión es de las que la usan."""
    if current.tipo_dispositivo is TipoDispositivo.PC:
        response.delete_cookie(COOKIE, **_COOKIE_ATTRIBUTES)


# --- Usuario ---

_bearer = HTTPBearer(auto_error=False, description="Token de acceso")


def allow_temporary_password(
    session: DatabaseSession,
    key: Key,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    background: Annotated[
        str | None,
        Header(
            alias=BACKGROUND_HEADER,
            description="1 si la petición es automática, como buscar mensajes nuevos:"
            " no cuenta como actividad de la persona.",
        ),
    ] = None,
) -> CurrentSession:
    """Exige una sesión válida, aunque falte cambiar la contraseña temporal.

    El token de acceso va en una cabecera que el navegador nunca añade por su cuenta:
    otra página no puede aprovecharlo, y no hace falta comprobar el origen.
    """
    if credentials is None:
        raise InvalidSession
    try:
        return validate_session(
            session,
            key,
            SecretStr(credentials.credentials),
            activity=background != "1",
        )
    except InvalidSession:
        # Libera la fila y la conexión ya, sin esperar a que termine la respuesta.
        session.rollback()
        raise


def require_user(
    current: Annotated[CurrentSession, Depends(allow_temporary_password)],
) -> CurrentSession:
    """Exige una sesión válida y una contraseña definitiva."""
    if current.access.debe_cambiar_contrasena:
        raise TemporaryPassword
    return current


# Lo normal en cualquier endpoint protegido.
CurrentUser = Annotated[CurrentSession, Depends(require_user)]
# Solo para lo imprescindible hasta cambiar la contraseña temporal.
UserWithAnyPassword = Annotated[CurrentSession, Depends(allow_temporary_password)]


def open_snapshot(current: CurrentUser, session: DatabaseSession) -> Session:
    """Para las consultas: todas ven la base en un mismo instante.

    Sin esto, entre comprobar el acceso y leer podría perderse el acceso y escribirse
    algo nuevo, que se entregaría. La sesión se comprueba dentro de esa misma imagen; la
    cuenta y el alcance los comprueba cada servicio.
    """
    session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    ensure_open(session, current)
    return session


# En lugar de DatabaseSession, en los endpoints que solo consultan conversaciones,
# incidencias o avisos.
SnapshotSession = Annotated[Session, Depends(open_snapshot)]
