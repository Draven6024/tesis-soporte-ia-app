"""Configuración de la base de datos que usan las pruebas."""

from typing import Literal

from pydantic_settings import SettingsConfigDict

from app.core.config import BACKEND_DIR, Settings


class DatabaseTestSettings(Settings):
    """Lee solo .env.test: ignora las variables de entorno y el archivo .env.

    Así, unas variables DB_* de desarrollo no pueden cambiar la base de destino.
    """

    model_config = SettingsConfigDict(env_file=BACKEND_DIR / ".env.test")

    # Segunda barrera: solo se aceptan la base y el usuario de pruebas.
    db_name: Literal["soporte_test"]
    db_user: Literal["soporte_test_app"]
    # Las pruebas nunca firman con una clave real: se rechaza si aparece en .env.test.
    jwt_secret: None = None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        return init_settings, dotenv_settings
