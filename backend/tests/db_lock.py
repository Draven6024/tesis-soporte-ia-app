"""Impide que dos ejecuciones de las pruebas usen soporte_test a la vez.

Las pruebas eliminan y vuelven a crear las tablas. Para que nadie más lo haga mientras
tanto, se usa un bloqueo consultivo de PostgreSQL: una marca con un número, que solo
puede tener una sesión a la vez. No bloquea tablas ni afecta a otras bases de datos.

El bloqueo dura lo que dure su sesión. Si esta se corta, otra ejecución podría tomarlo;
por eso DatabaseLock.check() permite comprobar que aún se conserva.
"""

from contextlib import contextmanager

import psycopg

from app.db.session import create_database_engine

# Número acordado para las pruebas de este proyecto. No debe cambiar: dos ejecuciones
# con números distintos no se verían entre sí.
TEST_DATABASE_LOCK = 20261225

EXPECTED_IDENTITY = ("soporte_test", "soporte_test_app")


class DatabaseInUse(Exception):
    """Otra ejecución de las pruebas está usando la base."""


class LockLost(Exception):
    """Esta ejecución ya no tiene el bloqueo."""


class DatabaseLock:
    """Bloqueo tomado por una conexión que no se usa para nada más.

    Es una conexión directa de psycopg porque nunca se reconecta sola. SQLAlchemy sí
    puede hacerlo, y la sesión nueva no tendría el bloqueo.
    """

    def __init__(self, connection, key):
        self.connection = connection
        self.key = key
        self.lost = False

    def check(self):
        """Lanza LockLost si la sesión original ya no tiene el bloqueo.

        Una pérdida es definitiva: mientras tanto, otra ejecución pudo cambiar la base.
        """
        self.lost = self.lost or not self._is_held()
        if self.lost:
            raise LockLost

    def _is_held(self):
        query = (
            "SELECT EXISTS (SELECT FROM pg_locks WHERE locktype = 'advisory'"
            " AND granted AND pid = pg_backend_pid()"
            " AND classid = 0 AND objid::bigint = %s AND objsubid = 1)"
        )
        try:
            return self.connection.execute(query, [self.key]).fetchone()[0]
        except psycopg.Error:
            return False


@contextmanager
def exclusive_test_database(settings, key=TEST_DATABASE_LOCK):
    """Reserva la base de pruebas mientras dure el bloque with.

    Si ya está reservada, no espera: lanza DatabaseInUse.
    """
    connection = _dedicated_connection(settings)
    # Al cerrar la conexión termina su sesión, y PostgreSQL libera el bloqueo.
    try:
        query = "SELECT current_database(), current_user"
        identity = connection.execute(query).fetchone()
        if identity != EXPECTED_IDENTITY:
            raise RuntimeError(f"No es la base de pruebas: {identity}")

        # Pasa mucho tiempo sin usarse: el servidor no debe cerrarla por ello.
        connection.execute("SET idle_session_timeout = 0")

        query = "SELECT pg_try_advisory_lock(%s)"
        if not connection.execute(query, [key]).fetchone()[0]:
            raise DatabaseInUse

        yield DatabaseLock(connection, key)
    finally:
        connection.close()


def _dedicated_connection(settings):
    """Abre una conexión con el motor habitual y la separa de su pool."""
    engine = create_database_engine(settings)
    try:
        pooled = engine.raw_connection()
        connection = pooled.driver_connection
        pooled.detach()
    finally:
        engine.dispose()
    # Evita dejar una transacción abierta durante toda la suite.
    connection.autocommit = True
    return connection
