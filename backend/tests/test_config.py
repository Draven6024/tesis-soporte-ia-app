"""Pruebas de la configuración."""

import pytest
from pydantic import ValidationError

from app.core.config import BACKEND_DIR, Settings


def test_default_values():
    settings = Settings()

    assert settings.app_name == "API de Soporte Técnico"
    assert settings.docs_enabled is False


def test_reads_environment_variables(monkeypatch):
    monkeypatch.setenv("APP_NAME", "Otra API")
    monkeypatch.setenv("DOCS_ENABLED", "true")

    settings = Settings()

    assert settings.app_name == "Otra API"
    assert settings.docs_enabled is True


@pytest.mark.parametrize("value", ["quizas", ""])
def test_rejects_invalid_docs_enabled(monkeypatch, value):
    monkeypatch.setenv("DOCS_ENABLED", value)

    with pytest.raises(ValidationError) as error:
        Settings()

    assert error.value.errors()[0]["loc"] == ("docs_enabled",)


def test_env_example_is_valid():
    settings = Settings(_env_file=BACKEND_DIR / ".env.example")

    assert settings.app_name == "API de Soporte Técnico"
    assert settings.docs_enabled is True
