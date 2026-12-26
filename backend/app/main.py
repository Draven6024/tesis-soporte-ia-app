"""Punto de entrada de la API."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import health
from app.core.config import Settings
from app.db.session import create_database_engine


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Cierra las conexiones a la base de datos al detener la API."""
    try:
        yield
    finally:
        # También se ejecuta si la API termina por un error.
        app.state.engine.dispose()


def create_app(settings: Settings) -> FastAPI:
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
    app.include_router(health.router)

    return app


# Objeto que carga Uvicorn con "app.main:app".
app = create_app(Settings())
