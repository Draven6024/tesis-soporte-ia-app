"""Entorno de Alembic: conecta las migraciones con la base de datos."""

from logging.config import fileConfig

from alembic import context
from alembic.util import CommandError

import app.models  # noqa: F401  Registra las tablas en Base.metadata.
from app.core.config import Settings
from app.db.base import Base
from app.db.session import create_database_engine

config = context.config

if config.config_file_name is not None:
    # Conserva los registros que ya existan, por ejemplo los de las pruebas.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def run_migrations() -> None:
    """Se conecta con la configuración de la aplicación."""
    # Las pruebas indican aquí su propia configuración. Desde la terminal se usa
    # Settings: las variables de entorno y backend/.env.
    settings = config.attributes.get("settings") or Settings()
    engine = create_database_engine(settings)

    try:
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=target_metadata)

            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    raise CommandError("La opción --sql no está disponible en este proyecto.")

run_migrations()
