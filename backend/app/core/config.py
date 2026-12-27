"""Configuración de la aplicación, leída desde variables de entorno."""

from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import AfterValidator, BeforeValidator, Field, SecretStr
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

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

    # Aquí es opcional: Alembic y el script de inicialización leen el mismo .env, pero
    # no usan tokens. La API la exige en ApiSettings.
    jwt_secret: SecretStr | None = None
    web_origins: Any = ""


def _split(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return [part.strip() for part in value.split(",") if part.strip()]


def _check_origin(origin: str) -> str:
    """Exige la forma exacta en que los navegadores envían Origin.

    Con otra, como una barra al final, nunca coincidiría. Tampoco admite * ni null.
    """
    parts = urlsplit(origin)
    host = parts.hostname or ""
    local = host in ("localhost", "127.0.0.1")
    default_port = {"https": 443, "http": 80}.get(parts.scheme)
    expected = f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")
    if (
        origin != expected
        or not host
        or "*" in host
        or not origin.isascii()
        or parts.port == default_port
        or not (parts.scheme == "https" or (parts.scheme == "http" and local))
    ):
        raise ValueError(
            "Cada origen debe ser como https://ejemplo.com, sin barra final. Solo se"
            " admite http en localhost y 127.0.0.1"
        )
    return origin


class ApiSettings(Settings):
    """Configuración de la API, que además firma tokens."""

    # HS256 exige una clave de 32 bytes o más. La longitud no garantiza que sea difícil
    # de adivinar: debe generarse al azar (README, apartado 3).
    jwt_secret: SecretStr = Field(min_length=32)

    # Páginas web autorizadas, separadas por comas. Vacía: no funciona ninguna.
    web_origins: Annotated[
        tuple[Annotated[str, AfterValidator(_check_origin)], ...],
        NoDecode,
        BeforeValidator(_split),
    ] = ()
