"""Comprobaciones de conexión que comparten las pruebas.

Las contraseñas se reciben como SecretStr: si una prueba falla, pytest muestra los
argumentos de la llamada, y así aparecen como **********.
"""

import re

from sqlalchemy.exc import OperationalError

from app.db.session import create_database_engine


def connection_error(settings, password=None):
    """Intenta conectarse y devuelve el error, o None si lo consigue."""
    if password is not None:
        settings = settings.model_copy(update={"db_password": password})
    engine = create_database_engine(settings)

    try:
        engine.connect().close()
    except OperationalError as error:
        return error
    finally:
        engine.dispose()
    return None


def is_wrong_password(settings, password):
    """Indica si el servidor rechaza esa contraseña, y no otra cosa.

    El SQLSTATE sería 28P01, pero psycopg no lo entrega cuando falla el inicio de
    la conexión. En su lugar se exigen tres condiciones a la vez:

    1. Con el mismo servidor, base y usuario, la contraseña de settings entra antes
       y después.
    2. La otra falla en una autenticación que sí usó contraseña.
    3. El error habla de la contraseña de ese usuario.

    Ante la duda devuelve False. La tercera condición reconoce servidores en inglés
    y en español; en otro idioma, la prueba fallaría en vez de dar por bueno el error.
    """
    if connection_error(settings) is not None:
        return False

    error = connection_error(settings, password)
    if error is None or connection_error(settings) is not None:
        return False
    if error.orig.sqlstate is not None:
        return error.orig.sqlstate == "28P01"
    return error.orig.pgconn.used_password and _mentions_password_of(
        settings.db_user, str(error.orig)
    )


def _mentions_password_of(user, message):
    # La ñ puede llegar alterada: el servidor aún no conoce la codificación.
    pattern = rf"(password|contrase\S+a)\b.*\b{re.escape(user)}\b"
    return re.search(pattern, message, re.IGNORECASE) is not None
