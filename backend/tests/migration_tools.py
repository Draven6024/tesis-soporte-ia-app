"""Funciones para usar Alembic desde las pruebas."""

from io import StringIO

from alembic.config import Config

from app.core.config import BACKEND_DIR

ALEMBIC_INI = BACKEND_DIR / "alembic.ini"


def alembic_config(settings=None):
    """Configuración de Alembic. Sin settings, usa la de la aplicación."""
    config = Config(ALEMBIC_INI, stdout=StringIO())
    if settings is not None:
        config.attributes["settings"] = settings
    return config
