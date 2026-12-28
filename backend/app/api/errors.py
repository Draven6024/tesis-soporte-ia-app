"""Respuestas de error. Nunca incluyen lo recibido ni detalles internos."""

import logging
import traceback
from datetime import datetime

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.security import TemporaryPassword, UntrustedOrigin
from app.core.passwords import PasswordPolicyError
from app.services.authentication import (
    InvalidCredentials,
    PasswordAlreadyUsed,
    UsernameNotAllowed,
    WrongCurrentPassword,
)
from app.services.attention import (
    AwaitingConfirmation,
    NoLongerPending,
    NotAvailable,
    PendingTransfer,
)
from app.services.cases import (
    ClosedIncident,
    NotInAttention,
    SuspendedIncident,
    TechnicianNotAvailable,
)
from app.services.changes import (
    DuplicateClient,
    DuplicateEmail,
    DuplicateMessage,
    DuplicateRuc,
    DuplicateUsername,
    InactiveRecord,
)
from app.services.fields import InvalidText
from app.services.incidents import PossibleDuplicates, RucNotAvailable
from app.services.organizations import (
    CorrectionNotConfirmed,
    LastAddress,
    LastRucNotConfirmed,
    OwnRuc,
    UsersAffected,
)
from app.services.permissions import AccessDenied, PermissionNotConfigurable
from app.services.recovery import InvalidLink, TooManyLinks
from app.services.reservations import AccountBusy
from app.services.resolution import AnswerFirst, CannotReopen, NotResolved
from app.services.sessions import (
    CloseCurrentSession,
    InvalidSession,
    SessionNotFound,
)
from app.services.users import (
    AddressNotAvailable,
    IdentityNotConfirmed,
    MainAddressRequired,
    NoEmailToCorrect,
)

logger = logging.getLogger(__name__)

# Rechazos previstos. Sus mensajes son fijos y se pueden mostrar. El código permite a las
# aplicaciones distinguirlos sin depender del texto.
_REJECTIONS: dict[type[Exception], tuple[int, str]] = {
    InvalidCredentials: (401, "CREDENCIALES_INVALIDAS"),
    InvalidSession: (401, "SESION_INVALIDA"),
    AccessDenied: (403, "SIN_AUTORIZACION"),
    TemporaryPassword: (403, "CONTRASENA_TEMPORAL"),
    UntrustedOrigin: (403, "ORIGEN_NO_AUTORIZADO"),
    # No es 401: la sesión sigue siendo válida.
    WrongCurrentPassword: (400, "CONTRASENA_ACTUAL_INCORRECTA"),
    PasswordPolicyError: (400, "CONTRASENA_NO_CUMPLE"),
    PasswordAlreadyUsed: (400, "CONTRASENA_REPETIDA"),
    InvalidLink: (400, "ENLACE_INVALIDO"),
    PermissionNotConfigurable: (400, "PERMISO_NO_CONFIGURABLE"),
    CorrectionNotConfirmed: (400, "CORRECCION_SIN_CONFIRMAR"),
    IdentityNotConfirmed: (400, "IDENTIDAD_SIN_CONFIRMAR"),
    SessionNotFound: (404, "SESION_NO_ENCONTRADA"),
    CloseCurrentSession: (409, "SESION_ACTUAL"),
    DuplicateClient: (409, "CLIENTE_DUPLICADO"),
    DuplicateRuc: (409, "RUC_DUPLICADO"),
    DuplicateEmail: (409, "CORREO_DUPLICADO"),
    DuplicateUsername: (409, "NOMBRE_USUARIO_DUPLICADO"),
    UsernameNotAllowed: (409, "NOMBRE_USUARIO_NO_PERMITIDO"),
    NoEmailToCorrect: (409, "CUENTA_SIN_CORREO"),
    AddressNotAvailable: (409, "DIRECCION_NO_DISPONIBLE"),
    MainAddressRequired: (409, "DIRECCION_PRINCIPAL_OBLIGATORIA"),
    OwnRuc: (409, "RUC_DE_LA_PROVEEDORA"),
    LastAddress: (409, "ULTIMA_DIRECCION"),
    LastRucNotConfirmed: (409, "ULTIMO_RUC_SIN_CONFIRMAR"),
    InactiveRecord: (409, "REGISTRO_INACTIVO"),
    RucNotAvailable: (409, "RUC_NO_DISPONIBLE"),
    DuplicateMessage: (409, "ENVIO_REPETIDO"),
    ClosedIncident: (409, "INCIDENCIA_CERRADA"),
    SuspendedIncident: (409, "INCIDENCIA_SUSPENDIDA"),
    NotInAttention: (409, "INCIDENCIA_SIN_ATENDER"),
    AwaitingConfirmation: (409, "INCIDENCIA_POR_CONFIRMAR"),
    NotAvailable: (409, "INCIDENCIA_NO_DISPONIBLE"),
    NotResolved: (409, "INCIDENCIA_SIN_RESOLVER"),
    AnswerFirst: (409, "RESPUESTA_PENDIENTE"),
    CannotReopen: (409, "INCIDENCIA_NO_REABRIBLE"),
    TechnicianNotAvailable: (409, "TECNICO_NO_DISPONIBLE"),
    PendingTransfer: (409, "DERIVACION_PENDIENTE"),
    NoLongerPending: (409, "YA_NO_PENDIENTE"),
    TooManyLinks: (429, "DEMASIADOS_ENLACES"),
    AccountBusy: (503, "CUENTA_OCUPADA"),
}


class ErrorResponse(BaseModel):
    """Forma de los errores de la API."""

    detail: str
    codigo: str


class InvalidField(BaseModel):
    campo: str
    tipo: str
    # Solo si el texto no cumple una regla de la aplicación.
    mensaje: str | None = None


class AffectedUser(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    rol: str
    nombres: str
    apellidos: str


class AffectedUsersResponse(ErrorResponse):
    usuarios: list[AffectedUser]


class PossibleDuplicate(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    titulo: str
    fecha_creacion: datetime


class PossibleDuplicatesResponse(ErrorResponse):
    # Vacío si el rechazo se debe a otro motivo.
    incidencias: list[PossibleDuplicate] = []


class InvalidDataResponse(ErrorResponse):
    errores: list[InvalidField]


# Errores que puede devolver cualquier endpoint protegido, para la documentación.
COMMON_ERRORS = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    422: {"model": InvalidDataResponse},
    503: {"model": ErrorResponse},
}
CONFLICT = {409: {"model": ErrorResponse}}


def _respond_rejection(_: Request, error: Exception) -> JSONResponse:
    status, code = _REJECTIONS[type(error)]
    return JSONResponse(
        ErrorResponse(detail=str(error), codigo=code).model_dump(),
        status_code=status,
        headers={"WWW-Authenticate": "Bearer"} if status == 401 else None,
    )


def _respond_affected_users(_: Request, error: UsersAffected) -> JSONResponse:
    body = AffectedUsersResponse(
        detail=str(error),
        codigo="USUARIOS_AFECTADOS",
        usuarios=[AffectedUser.model_validate(user) for user in error.usuarios],
    )
    return JSONResponse(body.model_dump(), status_code=409)


def _respond_duplicates(_: Request, error: PossibleDuplicates) -> JSONResponse:
    body = PossibleDuplicatesResponse(
        detail=str(error),
        codigo="POSIBLES_DUPLICADOS",
        incidencias=[PossibleDuplicate.model_validate(i) for i in error.incidencias],
    )
    return JSONResponse(body.model_dump(mode="json"), status_code=409)


def _message(error: dict) -> str | None:
    reason = error.get("ctx", {}).get("error")
    return str(reason) if isinstance(reason, InvalidText) else None


def _respond_invalid_data(_: Request, error: RequestValidationError) -> JSONResponse:
    """Dice qué campo falla y por qué, sin repetir su valor.

    La respuesta original de FastAPI incluye lo recibido, como una contraseña. Tampoco se
    usan los mensajes de Pydantic: algunos citan el valor. Los de InvalidText, no.
    """
    body = InvalidDataResponse(
        detail="Los datos enviados no son válidos.",
        codigo="DATOS_INVALIDOS",
        errores=[
            InvalidField(
                campo=".".join(map(str, e["loc"])), tipo=e["type"], mensaje=_message(e)
            )
            for e in error.errors()
        ],
    )
    return JSONResponse(body.model_dump(exclude_none=True), status_code=422)


def _describe(error: BaseException | None) -> str:
    """Dónde y por qué falló, sin los mensajes de las excepciones.

    PostgreSQL incluye en los suyos la fila rechazada, con sus hashes. Se anotan el tipo,
    el código y las líneas del programa, que bastan para encontrar el problema.
    """
    parts = []
    while error is not None:
        name = type(error).__name__
        if isinstance(error, psycopg.Error):
            name += f" (SQLSTATE {error.sqlstate}, {error.diag.constraint_name})"
        parts.append(name + "\n" + "".join(traceback.format_tb(error.__traceback__)))
        error = error.__cause__ or error.__context__
    return "Causado por: ".join(parts)


class SafeResponses:
    """Convierte los errores imprevistos en un 500 genérico y evita guardar respuestas.

    No basta con un manejador de FastAPI: después de responder, el error continuaría
    hasta Uvicorn, que registra el mensaje completo.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def send_safely(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                # Ni el navegador ni un intermediario deben conservar tokens o datos.
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        try:
            await self.app(scope, receive, send_safely)
        except Exception as error:
            # La ruta declarada, no la recibida, que podría contener datos.
            route = getattr(scope.get("route"), "path", "desconocida")
            logger.error(
                "Error en %s %s: %s", scope["method"], route, _describe(error)
            )
            if started:
                # Ya no se puede cambiar la respuesta: solo queda cortarla.
                raise RuntimeError("La respuesta se interrumpió.") from None
            body = ErrorResponse(
                detail="Ocurrió un error inesperado. Inténtalo de nuevo más tarde.",
                codigo="ERROR_INTERNO",
            )
            response = JSONResponse(body.model_dump(), status_code=500)
            await response(scope, receive, send_safely)


def add_error_handlers(app: FastAPI) -> None:
    for rejection in _REJECTIONS:
        app.add_exception_handler(rejection, _respond_rejection)
    app.add_exception_handler(UsersAffected, _respond_affected_users)
    app.add_exception_handler(PossibleDuplicates, _respond_duplicates)
    app.add_exception_handler(RequestValidationError, _respond_invalid_data)
