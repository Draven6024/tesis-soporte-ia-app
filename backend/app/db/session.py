"""Conexión a PostgreSQL: motor y sesiones de SQLAlchemy."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

from fastapi import Request
from sqlalchemy import URL, Engine, QueuePool, create_engine
from sqlalchemy.orm import Session

from app.core.config import Settings

# Máximo de conexiones por proceso: POOL_SIZE + MAX_OVERFLOW. En Cloud Run, cada
# instancia tendrá su propio grupo; habrá que ajustar estos valores al desplegar.
POOL_SIZE = 5
MAX_OVERFLOW = 5

# Tiempos en segundos.
POOL_TIMEOUT = 10  # Espera por una conexión libre del grupo.
POOL_RECYCLE = 1800  # Antigüedad a partir de la cual se renueva una conexión.
CONNECT_TIMEOUT = 5  # Espera a que responda cada dirección del servidor.

# En nivel DEBUG, SQLAlchemy registra las filas leídas, que pueden incluir hashes. Se
# descartan aunque alguien active ese nivel; las consultas siguen disponibles en INFO.
logging.getLogger("sqlalchemy.engine.Engine").addFilter(
    lambda record: record.levelno > logging.DEBUG
)


# Hora límite (reloj monotonic) para obtener una conexión, si la operación tiene plazo.
_deadline: ContextVar[float | None] = ContextVar("_deadline", default=None)


@contextmanager
def connection_deadline(deadline: float) -> Iterator[None]:
    """Limita la espera por una conexión libre. Si vence, TimeoutError de SQLAlchemy."""
    token = _deadline.set(deadline)
    try:
        yield
    finally:
        _deadline.reset(token)


class DeadlinePool(QueuePool):
    """Grupo de conexiones que respeta el plazo de cada operación.

    SQLAlchemy solo admite una espera igual para todas. _timeout es un atributo interno
    suyo: al actualizar SQLAlchemy, las pruebas avisan si deja de funcionar.
    """

    @property
    def _timeout(self) -> float:
        deadline = _deadline.get()
        if deadline is None:
            return self._usual_timeout
        return min(self._usual_timeout, max(0, deadline - monotonic()))

    @_timeout.setter
    def _timeout(self, seconds: float) -> None:
        self._usual_timeout = seconds


def build_database_url(settings: Settings) -> URL:
    """Construye la URL por partes, para admitir cualquier símbolo en la clave."""
    return URL.create(
        drivername="postgresql+psycopg",
        username=settings.db_user,
        password=settings.db_password.get_secret_value(),
        host=settings.db_host,
        port=settings.db_port,
        database=settings.db_name,
    )


def create_database_engine(settings: Settings) -> Engine:
    """Crea el motor. No se conecta hasta la primera consulta."""
    return create_engine(
        build_database_url(settings),
        poolclass=DeadlinePool,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT,
        pool_recycle=POOL_RECYCLE,
        # Comprueba que la conexión siga viva antes de reutilizarla.
        pool_pre_ping=True,
        # Los errores y registros no muestran los valores de las consultas.
        hide_parameters=True,
        connect_args={
            "connect_timeout": CONNECT_TIMEOUT,
            # Las fechas llegan siempre en UTC, sea cual sea la zona del servidor.
            "options": "-c timezone=UTC",
        },
    )


def get_session(request: Request) -> Iterator[Session]:
    """Dependencia de FastAPI: entrega una sesión por petición y la cierra.

    No confirma los cambios. Quien escriba datos debe llamar a session.commit()
    antes de responder; lo que no se confirme se deshace al cerrar la sesión.
    """
    with Session(request.app.state.engine) as session:
        yield session
