"""Punto de entrada de la API."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import (
    attention,
    auth,
    health,
    incidents,
    notifications,
    organizations,
    permissions,
    resolution,
    sessions,
    users,
)
from app.api.errors import SafeResponses, add_error_handlers
from app.api.security import BACKGROUND_HEADER, WEB_HEADER
from app.core.config import ApiSettings
from app.db.session import create_database_engine


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Cierra las conexiones a la base de datos al detener la API."""
    try:
        yield
    finally:
        # También se ejecuta si la API termina por un error.
        app.state.engine.dispose()


def create_app(settings: ApiSettings) -> FastAPI:
    """Construye la aplicación con la configuración recibida."""
    docs_enabled = settings.docs_enabled

    app = FastAPI(
        title=settings.app_name,
        # Con None, FastAPI no crea la ruta y responde 404.
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
        lifespan=lifespan,
    )
    # Crear el motor no abre ninguna conexión.
    app.state.engine = create_database_engine(settings)
    app.state.settings = settings

    add_error_handlers(app)
    # El último que se añade es el primero en recibir la petición: CORS envuelve también
    # los errores, para que la web autorizada pueda leerlos.
    app.add_middleware(SafeResponses)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.web_origins,
        # Permite a esos orígenes, y solo a ellos, usar la cookie.
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "PUT"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            WEB_HEADER,
            BACKGROUND_HEADER,
        ],
    )
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(sessions.router)
    app.include_router(permissions.router)
    app.include_router(organizations.router)
    app.include_router(users.router)
    app.include_router(incidents.router)
    app.include_router(attention.router)
    app.include_router(resolution.router)
    app.include_router(notifications.router)

    return app


# Objeto que carga Uvicorn con "app.main:app".
app = create_app(ApiSettings())
