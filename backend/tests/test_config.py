"""Pruebas de la configuración."""

import pytest
from pydantic import ValidationError

from app.core.config import BACKEND_DIR, ApiSettings, Settings

DATABASE_VARIABLES = ["DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD"]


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


def test_env_example_is_valid(monkeypatch):
    # Sin las variables ficticias, los datos salen solo de la plantilla.
    for name in DATABASE_VARIABLES:
        monkeypatch.delenv(name)

    settings = Settings(_env_file=BACKEND_DIR / ".env.example", db_password="clave")

    assert settings.app_name == "API de Soporte Técnico"
    assert settings.docs_enabled is True
    assert settings.db_name == "soporte_dev"
    assert settings.db_user == "soporte_app"


def test_env_example_requires_a_password(monkeypatch):
    for name in DATABASE_VARIABLES:
        monkeypatch.delenv(name)

    with pytest.raises(ValidationError) as error:
        Settings(_env_file=BACKEND_DIR / ".env.example")

    assert [e["loc"] for e in error.value.errors()] == [("db_password",)]


def test_reads_database_variables(monkeypatch):
    monkeypatch.setenv("DB_HOST", "servidor")
    monkeypatch.setenv("DB_PORT", "6543")
    monkeypatch.setenv("DB_NAME", "base")
    monkeypatch.setenv("DB_USER", "usuario")
    monkeypatch.setenv("DB_PASSWORD", "Sol@2026%#:/")

    settings = Settings()

    assert settings.db_host == "servidor"
    assert settings.db_port == 6543
    assert settings.db_name == "base"
    assert settings.db_user == "usuario"
    assert settings.db_password.get_secret_value() == "Sol@2026%#:/"


@pytest.mark.parametrize("name", DATABASE_VARIABLES)
def test_database_variables_are_required(monkeypatch, name):
    monkeypatch.delenv(name)

    with pytest.raises(ValidationError) as error:
        Settings()

    assert [e["loc"] for e in error.value.errors()] == [(name.lower(),)]


@pytest.mark.parametrize("name", DATABASE_VARIABLES)
def test_database_variables_cannot_be_empty(monkeypatch, name):
    monkeypatch.setenv(name, "")

    with pytest.raises(ValidationError) as error:
        Settings()

    assert [e["loc"] for e in error.value.errors()] == [(name.lower(),)]


@pytest.mark.parametrize("value", ["0", "65536", "puerto"])
def test_rejects_invalid_port(monkeypatch, value):
    monkeypatch.setenv("DB_PORT", value)

    with pytest.raises(ValidationError) as error:
        Settings()

    assert [e["loc"] for e in error.value.errors()] == [("db_port",)]


def test_password_is_hidden_when_printed():
    settings = Settings(db_password="clave-visible")

    for text in (str(settings), repr(settings), settings.model_dump_json()):
        assert "clave-visible" not in text


def test_password_is_hidden_in_validation_errors(monkeypatch):
    # Cuando falta una variable, Pydantic incluye por defecto las demás.
    monkeypatch.delenv("DB_NAME")

    with pytest.raises(ValidationError) as error:
        Settings(db_password="clave-visible")

    assert "clave-visible" not in str(error.value)
    assert "clave-visible" not in repr(error.value)


def test_password_with_symbols_in_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("DB_PASSWORD")
    env_file = tmp_path / ".env"
    env_file.write_text("DB_PASSWORD='a #b$c%d@e\"f'\n", encoding="utf-8")

    settings = Settings(_env_file=env_file)

    assert settings.db_password.get_secret_value() == 'a #b$c%d@e"f'


# --- Clave de los tokens ---


def test_api_requires_a_jwt_secret(monkeypatch):
    monkeypatch.delenv("JWT_SECRET")

    with pytest.raises(ValidationError) as error:
        ApiSettings()

    assert [e["loc"] for e in error.value.errors()] == [("jwt_secret",)]


@pytest.mark.parametrize("value", ["", "x" * 31])
def test_api_rejects_a_short_jwt_secret(monkeypatch, value):
    monkeypatch.setenv("JWT_SECRET", value)

    with pytest.raises(ValidationError) as error:
        ApiSettings()

    assert [e["loc"] for e in error.value.errors()] == [("jwt_secret",)]
    assert "x" * 31 not in str(error.value)


@pytest.mark.parametrize("value", [None, "", "corta", "x" * 64])
def test_other_tools_do_not_need_a_jwt_secret(monkeypatch, tmp_path, value):
    # Alembic y el script de inicialización usan Settings con el mismo .env que la API.
    monkeypatch.delenv("JWT_SECRET")
    env_file = tmp_path / ".env"
    line = "" if value is None else f"JWT_SECRET='{value}'\n"
    env_file.write_text(line, encoding="utf-8")

    assert Settings(_env_file=env_file).db_name == "ficticia_test"


def test_jwt_secret_is_hidden_when_printed():
    secret = "clave-visible-de-más-de-32-caracteres"
    settings = ApiSettings(jwt_secret=secret)

    for text in (str(settings), repr(settings), settings.model_dump_json()):
        assert secret not in text


def test_env_example_does_not_contain_a_jwt_secret(monkeypatch):
    # Falla si alguien escribe la clave en la plantilla y no en .env.
    monkeypatch.delenv("JWT_SECRET")

    with pytest.raises(ValidationError) as error:
        ApiSettings(_env_file=BACKEND_DIR / ".env.example", db_password="clave")

    assert [e["loc"] for e in error.value.errors()] == [("jwt_secret",)]


# --- Páginas web autorizadas ---


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", ()),
        ("https://a.example", ("https://a.example",)),
        (
            " http://localhost:8000, https://a.example:8443 ,",
            ("http://localhost:8000", "https://a.example:8443"),
        ),
    ],
)
def test_reads_the_web_origins(monkeypatch, value, expected):
    monkeypatch.setenv("WEB_ORIGINS", value)

    assert ApiSettings().web_origins == expected


def test_no_web_is_authorized_by_default():
    assert ApiSettings().web_origins == ()


@pytest.mark.parametrize(
    "value",
    [
        "*",
        "null",
        "a.example",
        "https://",
        "https://*.a.example",
        "https://a.example/",
        "https://a.example/ruta",
        "https://a.example:443",
        "https://a.example:puerto",
        "https://A.example",
        "https://usuario@a.example",
        "http://a.example",
        "http://localhost.a.example",
        "https://a.example,*",
    ],
)
def test_rejects_imprecise_web_origins(monkeypatch, value):
    monkeypatch.setenv("WEB_ORIGINS", value)

    with pytest.raises(ValidationError) as error:
        ApiSettings()

    assert {e["loc"][0] for e in error.value.errors()} == {"web_origins"}
    # Alembic y el script de inicialización no la usan.
    assert Settings().db_name == "ficticia_test"


def test_env_example_allows_the_local_documentation():
    settings = ApiSettings(_env_file=BACKEND_DIR / ".env.example")

    assert settings.web_origins == ("http://localhost:8000", "http://127.0.0.1:8000")
