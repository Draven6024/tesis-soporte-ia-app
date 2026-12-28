"""Quién hace cada petición, desde dónde, y la cookie de la web.

Hay dos canales para el token de renovación, y no se mezclan:

- PC (web): solo en una cookie que JavaScript no puede leer. Como el navegador la envía
  por su cuenta, hay que comprobar qué página hizo la petición.
- Móvil: solo en el JSON. Se rechaza todo lo que proceda de un navegador. Si no, un
  código malicioso en la web podría declararse móvil para recibir el token en el JSON.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from time import monotonic
from typing import Annotated

from fastapi import Depends, Header, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import SecretStr
from sqlalchemy import ColumnElement, and_, exists
from sqlalchemy.orm import Session

from app.api.pages import RecordId
from app.db.session import get_session
from app.models import DerivacionIncidencia, Incidencia, Rol
from app.models.incidents import EstadoDerivacion
from app.services import changes
from app.services.cases import incidents_of, incidents_of_provider
from app.services.deadlines import MOST_AT_ONCE, process_deadlines, require_on_time
from app.services.reservations import AccountBusy, limited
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


def open_on_time(
    session: Session, current: CurrentSession, scope: ColumnElement[bool]
) -> Session:
    """Lo mismo, con los plazos de esas incidencias ya cumplidos.

    Nadie debe ver un estado que ya venció: si otra operación ocupa una de ellas y no se
    puede actualizar a tiempo, la consulta se rechaza y se puede repetir. La espera tiene
    un límite único, sean cuantas sean.
    """
    until = monotonic() + changes.CHANGE_WAIT
    with limited(session, until):
        process_deadlines(session, scope, limit=MOST_AT_ONCE, until=until)
        try:
            open_snapshot(current, session)
            require_on_time(session, scope)
        except AccountBusy:
            # Por si alguno venció justo después de aplicarlos.
            session.rollback()
            process_deadlines(session, scope, limit=MOST_AT_ONCE, until=until)
            open_snapshot(current, session)
            require_on_time(session, scope)
    return session


# El plazo de dos horas, que puede quitarle la incidencia a su técnico.
UNANSWERED = Incidencia.fecha_limite_respuesta.is_not(None)


def read_on_time(
    session: Session, current: CurrentSession, scope: ColumnElement[bool]
) -> Iterator[Session]:
    """Como open_on_time, y con la respuesta ya preparada vuelve a comprobar el acceso.

    Lo leído es correcto en el instante de la imagen, aunque un plazo venza después. Pero
    si con él un técnico pierde el acceso, la respuesta se descarta y hay que repetir.
    """
    yield open_on_time(session, current, scope)
    if current.access.rol is Rol.TECNICO:
        # La imagen conserva los plazos con los que se leyó; la hora es la de ahora.
        require_on_time(session, and_(scope, UNANSWERED))


def open_incident_snapshot(
    id: RecordId, current: CurrentUser, session: DatabaseSession
) -> Iterator[Session]:
    scope = and_(Incidencia.id == id, incidents_of(current.access))
    yield from read_on_time(session, current, scope)


def open_incident_data_snapshot(
    id: RecordId, current: CurrentUser, session: DatabaseSession
) -> Iterator[Session]:
    """Para lo que no muestra el estado: un plazo solo cambia quién puede leerlo.

    Cuando vence el de responder, el técnico pierde el acceso. Los demás lo conservan.
    """
    if current.access.rol is not Rol.TECNICO:
        yield open_snapshot(current, session)
        return
    scope = and_(Incidencia.id == id, incidents_of(current.access), UNANSWERED)
    yield from read_on_time(session, current, scope)


def open_tray_snapshot(current: CurrentUser, session: DatabaseSession) -> Session:
    """Lo que nadie respondió a tiempo ya está en la bandeja."""
    scope = and_(incidents_of_provider(current.access), UNANSWERED)
    return open_on_time(session, current, scope)


def open_offers_snapshot(
    current: CurrentUser, session: DatabaseSession
) -> Iterator[Session]:
    """Una derivación termina si vence el plazo de quien la propuso."""
    offered_to_me = exists().where(
        DerivacionIncidencia.incidencia_id == Incidencia.id,
        DerivacionIncidencia.destino_usuario_id == current.access.usuario_id,
        DerivacionIncidencia.estado == EstadoDerivacion.PENDIENTE,
    )
    yield from read_on_time(session, current, offered_to_me)


# En lugar de DatabaseSession, en los endpoints que solo consultan conversaciones,
# incidencias o avisos.
SnapshotSession = Annotated[Session, Depends(open_snapshot)]
# Si la respuesta depende de los plazos: los de una incidencia, los que cambian quién la
# lee, los de la bandeja y los de las ofertas de quien consulta. Con scope="function", lo
# que sigue al yield se ejecuta antes de enviar la respuesta, y aún puede rechazarla.
IncidentSnapshot = Annotated[
    Session, Depends(open_incident_snapshot, scope="function")
]
IncidentDataSnapshot = Annotated[
    Session, Depends(open_incident_data_snapshot, scope="function")
]
TraySnapshot = Annotated[Session, Depends(open_tray_snapshot)]
OffersSnapshot = Annotated[Session, Depends(open_offers_snapshot, scope="function")]
