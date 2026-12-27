"""Endpoints de autenticación.

Los que consultan PostgreSQL son funciones normales: FastAPI las ejecuta en otro hilo para
no detener a los demás usuarios. Los que calculan hashes son async para esperar su turno,
y la pausa de los rechazos, sin ocupar un hilo ni una conexión.
"""

from datetime import datetime
from time import monotonic
from typing import Annotated, Self

import anyio
from fastapi import APIRouter, Cookie, Request, Response
from pydantic import BaseModel, Field, SecretStr, model_validator

from app.api.errors import COMMON_ERRORS, CONFLICT, ErrorResponse
from app.api.hashing import run_hashing
from app.api.pages import clean
from app.api.security import (
    AUTH_PATH,
    COOKIE,
    CurrentChannel,
    CurrentUser,
    DatabaseSession,
    Key,
    UserWithAnyPassword,
    clear_refresh_cookie,
    set_refresh_cookie,
)
from app.core.tokens import ACCESS_LIFETIME
from app.models import Rol, Usuario
from app.services.authentication import (
    InvalidCredentials,
    change_password,
    change_username,
    log_in,
    recover_password,
)
from app.services.sessions import (
    InvalidSession,
    SessionTokens,
    TipoDispositivo,
    log_out,
    renew_session,
)

router = APIRouter(prefix=AUTH_PATH, tags=["Autenticación"], responses=COMMON_ERRORS)

# Margen amplio sobre la política (128): solo evita procesar textos enormes.
Password = Annotated[SecretStr, Field(max_length=1024)]


class LoginRequest(BaseModel):
    identificador: str = Field(
        max_length=300, description="Correo o nombre de usuario"
    )
    contrasena: Password
    tipo_dispositivo: TipoDispositivo
    mantener_sesion: bool = Field(default=False, description="Solo en PC")
    dispositivo_info: str | None = Field(
        default=None,
        max_length=1000,
        description="Nombre del dispositivo. Si falta, se usa User-Agent",
    )

    @model_validator(mode="after")
    def _only_a_pc_keeps_the_session(self) -> Self:
        if self.mantener_sesion and self.tipo_dispositivo is not TipoDispositivo.PC:
            raise ValueError("mantener_sesion solo está disponible en PC")
        return self


class RenewRequest(BaseModel):
    refresh_token: SecretStr | None = Field(
        default=None, max_length=4096, description="Solo en móvil"
    )


class PasswordRequest(BaseModel):
    contrasena_actual: Password
    contrasena_nueva: Password


class RecoveryRequest(BaseModel):
    token: SecretStr = Field(max_length=200, description="El del enlace")
    contrasena_nueva: Password


class UsernameRequest(BaseModel):
    contrasena_actual: Password
    nombre_usuario: (
        Annotated[str, clean(Usuario, "nombre_usuario", required=True)] | None
    ) = Field(description="null lo quita; solo puede hacerlo un técnico")


class TokensResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int = Field(
        default=int(ACCESS_LIFETIME.total_seconds()),
        description="Segundos de validez del token de acceso",
    )
    sesion_expira: datetime
    refresh_token: str | None = Field(
        default=None, description="Solo en móvil. En PC va en una cookie"
    )


class LoginResponse(TokensResponse):
    debe_cambiar_contrasena: bool


class UserResponse(BaseModel):
    id: int
    rol: Rol
    nombres: str
    apellidos: str
    correo: str | None
    nombre_usuario: str | None
    debe_cambiar_contrasena: bool


def _deliver(
    response: Response, tipo_dispositivo: TipoDispositivo, tokens: SessionTokens
) -> dict:
    """Entrega el token de renovación por un solo canal y devuelve el resto."""
    body = {
        "access_token": tokens.access_token.get_secret_value(),
        "sesion_expira": tokens.fecha_expiracion,
    }
    if tipo_dispositivo is TipoDispositivo.PC:
        set_refresh_cookie(response, tokens)
    else:
        body["refresh_token"] = tokens.refresh_token.get_secret_value()
    return body


@router.post("/login", response_model_exclude_none=True)
async def login(
    data: LoginRequest,
    request: Request,
    response: Response,
    channel: CurrentChannel,
    session: DatabaseSession,
    key: Key,
) -> LoginResponse:
    """Inicia sesión con el correo o el nombre de usuario."""
    channel.require(data.tipo_dispositivo)
    device = data.dispositivo_info or request.headers.get("user-agent")
    try:
        result = await run_hashing(
            lambda: log_in(
                session,
                key,
                data.identificador,
                data.contrasena,
                tipo_dispositivo=data.tipo_dispositivo,
                mantener_sesion=data.mantener_sesion,
                dispositivo_info=device,
                ip_creacion=request.client.host if request.client else None,
            )
        )
    except InvalidCredentials as refusal:
        await anyio.sleep(max(0, refusal.respond_at - monotonic()))
        raise
    return LoginResponse(
        debe_cambiar_contrasena=result.debe_cambiar_contrasena,
        **_deliver(response, data.tipo_dispositivo, result.tokens),
    )


@router.post("/refresh", response_model_exclude_none=True)
def refresh(
    response: Response,
    channel: CurrentChannel,
    session: DatabaseSession,
    key: Key,
    data: RenewRequest | None = None,
    cookie: Annotated[
        SecretStr | None, Cookie(alias=COOKIE, include_in_schema=False)
    ] = None,
) -> TokensResponse:
    """Cambia ambos tokens por otros nuevos. No cuenta como actividad."""
    token = data.refresh_token if data else None
    device = TipoDispositivo.PC if token is None else TipoDispositivo.MOVIL
    channel.require(device)
    if token is None:
        token = cookie
    if token is None:
        raise InvalidSession
    # Se exige que la sesión sea de ese tipo: así, el token de una no sirve en el otro
    # canal.
    try:
        tokens = renew_session(session, key, token, tipo_dispositivo=device)
    except InvalidSession:
        # Libera la fila y la conexión ya, sin esperar a que termine la respuesta.
        session.rollback()
        raise
    return TokensResponse(**_deliver(response, device, tokens))


@router.post("/logout", status_code=204)
def logout(
    response: Response, current: UserWithAnyPassword, session: DatabaseSession
) -> None:
    """Cierra solo la sesión actual."""
    log_out(session, current)
    clear_refresh_cookie(response, current)


@router.post("/activity", status_code=204)
def activity(current: UserWithAnyPassword) -> None:
    """«Continuar conectado»: reinicia el plazo de inactividad."""
    # Ya lo hizo la comprobación de la sesión, como en cualquier petición protegida.


@router.get("/me")
def me(current: UserWithAnyPassword, session: DatabaseSession) -> UserResponse:
    """Datos de quien ha iniciado sesión."""
    user = session.get_one(Usuario, current.access.usuario_id)
    return UserResponse.model_validate(user, from_attributes=True)


@router.post(
    "/password", status_code=204, responses={400: {"model": ErrorResponse}}
)
async def password(
    data: PasswordRequest,
    response: Response,
    current: UserWithAnyPassword,
    session: DatabaseSession,
) -> None:
    """Cambia la contraseña y cierra todas las sesiones, incluida la actual."""

    def change() -> None:
        change_password(
            session,
            current.access.usuario_id,
            actual=data.contrasena_actual,
            nueva=data.contrasena_nueva,
            current=current,
        )
        # Un único commit() guarda la contraseña, el historial y el cierre de las
        # sesiones.
        session.commit()

    await run_hashing(change)
    clear_refresh_cookie(response, current)


@router.post(
    "/recovery", status_code=204, responses={400: {"model": ErrorResponse}}
)
async def recovery(data: RecoveryRequest, session: DatabaseSession) -> None:
    """Fija una contraseña nueva con un enlace de recuperación. No requiere sesión.

    Cierra todas las sesiones de la cuenta. No levanta un bloqueo por intentos.
    """

    def recover() -> None:
        recover_password(session, data.token, data.contrasena_nueva)
        session.commit()

    await run_hashing(recover)


@router.post(
    "/username",
    status_code=204,
    responses=CONFLICT | {400: {"model": ErrorResponse}},
)
async def username(
    data: UsernameRequest, current: CurrentUser, session: DatabaseSession
) -> None:
    """Cambia el nombre de usuario propio. Solo para técnicos y trabajadores."""

    def change() -> None:
        change_username(
            session,
            current.access.usuario_id,
            actual=data.contrasena_actual,
            nombre_usuario=data.nombre_usuario,
            current=current,
        )
        session.commit()

    await run_hashing(change)
