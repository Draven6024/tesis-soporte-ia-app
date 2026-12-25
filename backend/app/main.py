"""Punto de entrada de la API."""

from fastapi import FastAPI

from app.api import health
from app.core.config import Settings


def create_app(settings: Settings) -> FastAPI:
    """Construye la aplicación con la configuración recibida."""
    docs_enabled = settings.docs_enabled

    app = FastAPI(
        title=settings.app_name,
        # Con None, FastAPI no crea la ruta y responde 404.
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    app.include_router(health.router)

    return app


# Objeto que carga Uvicorn con "app.main:app".
app = create_app(Settings())
