"""Pruebas de la protección que impide usar la base de desarrollo."""

import pytest
from pydantic import ValidationError

from app.core.config import BACKEND_DIR, ApiSettings, Settings
from db_settings import DatabaseTestSettings

TEMPLATE = BACKEND_DIR / ".env.test.example"


def test_tests_do_not_load_the_personal_configuration():
    settings = Settings()

    assert Settings.model_config["env_file"] is None
    assert ApiSettings.model_config["env_file"] is None
    assert settings.db_name == "ficticia_test"


def test_template_points_to_the_test_database():
    settings = DatabaseTestSettings(_env_file=TEMPLATE, db_password="clave")

    assert settings.db_name == "soporte_test"
    assert settings.db_user == "soporte_test_app"


def test_template_does_not_contain_a_password():
    # Falla si alguien escribe la contraseña en la plantilla y no en .env.test.
    with pytest.raises(ValidationError) as error:
        DatabaseTestSettings(_env_file=TEMPLATE)

    assert [e["loc"] for e in error.value.errors()] == [("db_password",)]


def test_ignores_development_environment_variables(monkeypatch):
    monkeypatch.setenv("DB_HOST", "otro-servidor")
    monkeypatch.setenv("DB_PORT", "6543")
    monkeypatch.setenv("DB_NAME", "soporte_dev")
    monkeypatch.setenv("DB_USER", "soporte_app")
    monkeypatch.setenv("DB_PASSWORD", "clave-de-desarrollo")

    settings = DatabaseTestSettings(_env_file=TEMPLATE, db_password="clave")

    assert settings.db_host == "localhost"
    assert settings.db_port == 5432
    assert settings.db_name == "soporte_test"
    assert settings.db_user == "soporte_test_app"
    assert settings.db_password.get_secret_value() == "clave"


def test_environment_does_not_replace_a_missing_file(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_NAME", "soporte_dev")

    with pytest.raises(ValidationError) as error:
        DatabaseTestSettings(_env_file=tmp_path / "no-existe")

    assert {e["type"] for e in error.value.errors()} == {"missing"}


@pytest.mark.parametrize(
    ("line", "field", "value"),
    [
        ("DB_NAME=soporte_test", "db_name", "soporte_dev"),
        ("DB_NAME=soporte_test", "db_name", "postgres"),
        ("DB_NAME=soporte_test", "db_name", "otra_test"),
        ("DB_NAME=soporte_test", "db_name", "dbname=soporte_dev x_test"),
        ("DB_NAME=soporte_test", "db_name", ""),
        ("DB_USER=soporte_test_app", "db_user", "soporte_app"),
        ("DB_USER=soporte_test_app", "db_user", "postgres"),
        ("DB_USER=soporte_test_app", "db_user", ""),
    ],
)
def test_rejects_any_other_database_or_user(tmp_path, line, field, value):
    env_file = tmp_path / ".env.test"
    text = TEMPLATE.read_text(encoding="utf-8")
    assert line in text
    env_file.write_text(
        text.replace(line, f"{field.upper()}='{value}'"), encoding="utf-8"
    )

    with pytest.raises(ValidationError) as error:
        DatabaseTestSettings(_env_file=env_file, db_password="clave")

    assert [e["loc"] for e in error.value.errors()] == [(field,)]


def test_ignores_a_jwt_secret_from_the_environment(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "x" * 64)

    settings = DatabaseTestSettings(_env_file=TEMPLATE, db_password="clave")

    assert settings.jwt_secret is None


def test_rejects_a_jwt_secret_in_the_test_file(tmp_path):
    env_file = tmp_path / ".env.test"
    text = TEMPLATE.read_text(encoding="utf-8")
    env_file.write_text(f"{text}\nJWT_SECRET='{'x' * 64}'\n", encoding="utf-8")

    with pytest.raises(ValidationError) as error:
        DatabaseTestSettings(_env_file=env_file, db_password="clave")

    assert [e["loc"] for e in error.value.errors()] == [("jwt_secret",)]
    assert "x" * 64 not in str(error.value)


def test_personal_env_test_file_is_valid(database_settings):
    """Comprueba tu .env.test, sin conectarse a la base de datos."""
    assert len(database_settings.db_password) > 0
    assert database_settings.db_name == "soporte_test"
    assert database_settings.db_user == "soporte_test_app"
