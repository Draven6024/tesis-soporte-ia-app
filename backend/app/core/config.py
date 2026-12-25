"""Configuración de la aplicación, leída desde variables de entorno."""

from pathlib import Path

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
    )

    app_name: str = "API de Soporte Técnico"
    # Desactivado por defecto para no publicar la documentación por descuido.
    docs_enabled: bool = False
