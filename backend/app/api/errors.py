"""Respuestas de error. Nunca incluyen lo recibido ni detalles internos."""

import logging
import traceback

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.security import TemporaryPassword, UntrustedOrigin
from app.core.passwords import PasswordPolicyError
from app.services.authentication import (
    InvalidCredentials,
    PasswordAlreadyUsed,
    WrongCurrentPassword,
)
from app.services.permissions import AccessDenied
from app.services.reservations import AccountBusy
from app.services.sessions import InvalidSession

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
    AccountBusy: (503, "CUENTA_OCUPADA"),
}


class ErrorResponse(BaseModel):
    """Forma de los errores de la API."""

    detail: str
    codigo: str


class InvalidField(BaseModel):
    campo: str
    tipo: str


class InvalidDataResponse(ErrorResponse):
    errores: list[InvalidField]


def _respond_rejection(_: Request, error: Exception) -> JSONResponse:
    status, code = _REJECTIONS[type(error)]
    return JSONResponse(
        ErrorResponse(detail=str(error), codigo=code).model_dump(),
        status_code=status,
        headers={"WWW-Authenticate": "Bearer"} if status == 401 else None,
    )


def _respond_invalid_data(_: Request, error: RequestValidationError) -> JSONResponse:
    """Dice qué campo falla y por qué, sin repetir su valor.

    La respuesta original de FastAPI incluye lo recibido, como una contraseña. Tampoco se
    usan los mensajes de Pydantic: algunos citan el valor.
    """
    body = InvalidDataResponse(
        detail="Los datos enviados no son válidos.",
        codigo="DATOS_INVALIDOS",
        errores=[
            InvalidField(campo=".".join(map(str, e["loc"])), tipo=e["type"])
            for e in error.errors()
        ],
    )
    return JSONResponse(body.model_dump(), status_code=422)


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
    app.add_exception_handler(RequestValidationError, _respond_invalid_data)
