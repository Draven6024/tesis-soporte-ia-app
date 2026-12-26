"""Pruebas de is_wrong_password con errores simulados, sin PostgreSQL."""

from types import SimpleNamespace

import db_checks
import pytest
from pydantic import SecretStr

from app.core.config import Settings

USER = "usuario_ficticio"
ENGLISH = f'FATAL:  password authentication failed for user "{USER}"'
SPANISH = f"FATAL:  la autentificación password falló para el usuario «{USER}»"


class DriverError(Exception):
    """Imita el error de psycopg."""

    def __init__(self, message, used_password=True, sqlstate=None):
        super().__init__(message)
        self.sqlstate = sqlstate
        self.pgconn = SimpleNamespace(used_password=used_password)


@pytest.fixture
def check(monkeypatch):
    """Evalúa un error ocurrido entre dos conexiones correctas."""

    def _check(error):
        # SQLAlchemy guarda en orig el error de psycopg.
        results = iter([None, SimpleNamespace(orig=error), None])
        monkeypatch.setattr(db_checks, "connection_error", lambda *_: next(results))
        return db_checks.is_wrong_password(Settings(), SecretStr("otra-clave"))

    return _check


@pytest.mark.parametrize(
    "error",
    [
        DriverError(ENGLISH),
        DriverError(SPANISH),
        DriverError(SPANISH.replace("ó", "\ufffd")),
        DriverError("mensaje en otro idioma", sqlstate="28P01"),
    ],
    ids=["inglés", "español", "tildes alteradas", "SQLSTATE 28P01"],
)
def test_recognizes_a_wrong_password(check, error):
    assert check(error)


@pytest.mark.parametrize(
    "error",
    [
        DriverError("server closed the connection unexpectedly"),
        DriverError(f'FATAL:  too many connections for role "{USER}"'),
        DriverError("FATAL:  permiso denegado a la base de datos «ficticia_test»"),
        DriverError("fe_sendauth: no password supplied"),
        DriverError(ENGLISH.replace(USER, "otro_usuario")),
        DriverError(ENGLISH, used_password=False),
        DriverError(ENGLISH, sqlstate="53300"),
    ],
    ids=[
        "conexión cortada",
        "demasiadas conexiones",
        "sin permiso",
        "sin contraseña",
        "otro usuario",
        "no se usó contraseña",
        "otro SQLSTATE",
    ],
)
def test_other_errors_are_not_a_wrong_password(check, error):
    assert not check(error)
