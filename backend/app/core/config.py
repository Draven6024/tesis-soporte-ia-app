"""Configuración de la aplicación, leída desde variables de entorno."""

from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# Ruta absoluta a backend/, para encontrar el .env desde cualquier directorio.
BACKEND_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Cada atributo se rellena con la variable de entorno del mismo nombre.

    Prioridad: variable de entorno, archivo backend/.env, valor por defecto.
    """

    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        # Sin esto, el texto de un error de validación mostraría los valores
        # recibidos, incluida la contraseña.
        hide_input_in_errors=True,
    )

    app_name: str = "API de Soporte Técnico"
    # Desactivado por defecto para no publicar la documentación por descuido.
    docs_enabled: bool = False

    # Conexión a PostgreSQL. No hay valores por defecto: si falta alguno,
    # la aplicación no arranca.
    db_host: str = Field(min_length=1)
    db_port: int = Field(ge=1, le=65535)
    db_name: str = Field(min_length=1)
    db_user: str = Field(min_length=1)
    # SecretStr muestra ********** al imprimirse. El valor real se obtiene
    # solo con get_secret_value().
    db_password: SecretStr = Field(min_length=1)
