"""Preparación común de las pruebas."""

import os

import httpx
import pytest

from app.core.config import Settings


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    """Aísla cada prueba del .env personal y de las variables del equipo.

    monkeypatch restaura los valores originales al terminar cada prueba.
    """
    monkeypatch.setitem(Settings.model_config, "env_file", None)

    # Se comparan sin distinguir mayúsculas, igual que hace pydantic-settings.
    for name in list(os.environ):
        if name.lower() in Settings.model_fields:
            monkeypatch.delenv(name)


@pytest.fixture
def anyio_backend():
    """Ejecuta las pruebas asíncronas con asyncio."""
    return "asyncio"


@pytest.fixture
def make_client(isolated_settings):
    """Crea clientes HTTP que llaman a la API sin abrir un servidor."""
    # Importar app.main lee la configuración. Se importa aquí, y no al inicio
    # del archivo, para que el aislamiento ya esté aplicado.
    from app.main import create_app

    def _make_client(**settings_values):
        app = create_app(Settings(**settings_values))
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        )

    return _make_client
