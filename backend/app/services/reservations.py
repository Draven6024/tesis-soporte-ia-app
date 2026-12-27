"""Turno y plazo para trabajar con una cuenta, una sesión u otro dato compartido.

Las operaciones sobre la misma fila esperan unas a otras. Si esperasen en PostgreSQL y sin
límite, bastaría una cuenta o una sesión ocupada para agotar las conexiones y detener a
los demás usuarios. Por eso esperan antes de pedir la conexión, y nunca más de un plazo.
"""

from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from threading import Lock
from time import monotonic
from weakref import WeakValueDictionary

from psycopg.errors import DeadlockDetected, LockNotAvailable
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as NoConnectionAvailable
from sqlalchemy.orm import Session

from app.db.session import connection_deadline

# Operaciones que pueden esperar el mismo turno. Las demás se rechazan enseguida: cada una
# ocupa un hilo, y también son limitados.
MAX_WAITING = 10


class AccountBusy(Exception):
    """Otra operación ocupa lo que se necesita. No se ha guardado nada."""

    def __init__(self):
        super().__init__("Hay otra operación en curso. Inténtalo de nuevo en un momento.")


class _Turn:
    def __init__(self):
        self.lock, self.waiting = Lock(), 0


# Turnos en uso en este proceso. Cada uno desaparece cuando nadie lo necesita.
_turns: WeakValueDictionary[Hashable, _Turn] = WeakValueDictionary()
_turns_guard = Lock()


@contextmanager
def _in_turn(resource: Hashable, seconds: float) -> Iterator[None]:
    with _turns_guard:
        turn = _turns.setdefault(resource, _Turn())
        if turn.waiting >= MAX_WAITING:
            raise AccountBusy
        turn.waiting += 1
    try:
        acquired = turn.lock.acquire(timeout=seconds)
    finally:
        with _turns_guard:
            turn.waiting -= 1
    if not acquired:
        raise AccountBusy
    try:
        yield
    finally:
        turn.lock.release()


@contextmanager
def reserved(
    session: Session, resource: Hashable, seconds: float
) -> Iterator[Callable[[], None]]:
    """Da acceso a una cuenta, una sesión u otro dato; si no puede a tiempo, AccountBusy.

    El plazo es uno solo para el turno, la conexión y los bloqueos. Entrega una función
    que limita la siguiente espera al tiempo que quede: hay que llamarla antes de cada
    bloqueo, salvo el primero.

    Debe llamarse sin una transacción abierta: si vence el plazo, la deshace entera. El
    turno no sustituye al bloqueo de la fila, porque puede haber otros procesos.
    """
    deadline = monotonic() + seconds

    def limit_wait() -> None:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise AccountBusy
        # Al menos 1: para PostgreSQL, 0 sería esperar sin límite.
        milliseconds = max(1, int(remaining * 1000))
        session.execute(
            select(func.set_config("lock_timeout", f"{milliseconds}ms", True))
        )

    with _in_turn(resource, seconds):
        try:
            with connection_deadline(deadline):
                session.connection()
            limit_wait()
            yield limit_wait
        except (AccountBusy, NoConnectionAvailable):
            session.rollback()
            raise AccountBusy from None
        except OperationalError as error:
            session.rollback()
            # Si dos operaciones se esperan la una a la otra, PostgreSQL cancela una.
            if isinstance(error.orig, LockNotAvailable | DeadlockDetected):
                raise AccountBusy from None
            raise
