"""Turno y plazo para trabajar con una cuenta, una sesión u otro dato compartido.

Las operaciones sobre la misma fila esperan unas a otras. Si esperasen en PostgreSQL y sin
límite, bastaría una cuenta o una sesión ocupada para agotar las conexiones y detener a
los demás usuarios. Por eso esperan antes de pedir la conexión, y nunca más de un plazo.
"""

from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from math import ceil
from threading import Lock
from time import monotonic
from weakref import WeakValueDictionary

from psycopg.errors import DeadlockDetected, LockNotAvailable, QueryCanceled
from sqlalchemy import Connection, event, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as NoConnectionAvailable
from sqlalchemy.orm import Session

from app.db.session import connection_deadline

# Operaciones que pueden esperar el mismo turno. Las demás se rechazan enseguida: cada una
# ocupa un hilo, y también son limitados.
MAX_WAITING = 10


class AccountBusy(Exception):
    """Otra operación ocupa lo que se necesita, o se acabó el tiempo. Se puede repetir.

    No se guardó nada de lo pedido. Sí pueden haberse aplicado antes los plazos que ya
    habían vencido, cada uno completo.
    """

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
def within(until: float) -> Iterator[None]:
    """Espera una conexión libre solo hasta esa hora (de monotonic); si no, AccountBusy."""
    try:
        with connection_deadline(until):
            yield
    except NoConnectionAvailable:
        raise AccountBusy from None


@contextmanager
def limited(session: Session, until: float) -> Iterator[None]:
    """Limita las esperas de la sesión hasta esa hora (de monotonic); si no, AccountBusy.

    Cuenta también lo que lock_timeout no limita, como una consulta larga. Antes de cada
    consulta se fija el tiempo que queda: así, varias esperas seguidas comparten el mismo
    límite. Al terminar lo deja como estaba, y lo que se consulte después no depende de él.

    Una confirmación solo empieza si queda tiempo. Una vez empezada, este límite no la
    interrumpe: puede acabar después de esa hora.

    PostgreSQL da el mismo aviso cuando una consulta agota este límite y cuando la cancela
    otra causa. Se distinguen por la hora en que se anota el fallo: antes del límite, es
    un error real; desde ese instante, una espera agotada. Con el procesador saturado,
    una cancelación de otra causa puede anotarse tarde y verse así: no se guardó nada de
    lo pedido y se puede repetir. Al confirmar, siempre es un error real.
    """
    name = "statement_timeout"
    watched: list[Connection] = []
    # Cuándo se anotó el último fallo: antes de deshacer, que también tarda. Si no hubo
    # que deshacer nada, se toma la hora en que llega el error.
    failed_at: list[float] = []

    def check_time() -> float:
        remaining = until - monotonic()
        if remaining <= 0:
            raise AccountBusy
        return remaining

    def limit_query(_connection, cursor, *_) -> None:
        failed_at.clear()
        remaining = check_time()
        # Hacia arriba, y 1 ms más por la diferencia entre los dos relojes: así,
        # PostgreSQL no la cancela antes de esa hora y no hace falta ningún margen.
        milliseconds = ceil(remaining * 1000) + 1
        cursor.execute("SELECT set_config(%s, %s, true)", (name, f"{milliseconds}ms"))

    def note_failure(_connection: Connection) -> None:
        failed_at.append(monotonic())

    def watch(_session, _transaction, connection: Connection) -> None:
        if connection not in watched:
            watched.append(connection)
            event.listen(connection, "before_cursor_execute", limit_query)
            event.listen(connection, "rollback", note_failure)

    def restore(_session: Session) -> None:
        # Lo que falte por enviar todavía cuenta con el límite.
        session.flush()
        # reset_val es el valor habitual de la conexión.
        usual = "(SELECT reset_val FROM pg_settings WHERE name = :name)"
        query = text(f"SELECT set_config(:name, {usual}, true)")
        session.execute(query, {"name": name})
        check_time()

    with within(until):
        # Lo que ya estuviera abierto no tendría límite.
        session.rollback()
        event.listen(session, "after_begin", watch)
        event.listen(session, "before_commit", restore)
        try:
            yield
            if session.in_transaction():
                restore(session)
        except (OperationalError, QueryCanceled) as error:
            # Al fijar el límite, el error llega sin la envoltura de SQLAlchemy.
            cancelled = isinstance(getattr(error, "orig", error), QueryCanceled)
            # Sin una consulta, lo que falló es la confirmación, que ya no tiene límite.
            confirming = getattr(error, "statement", "") is None
            when = failed_at[0] if failed_at else monotonic()
            if cancelled and not confirming and when >= until:
                raise AccountBusy from None
            raise
        finally:
            event.remove(session, "after_begin", watch)
            event.remove(session, "before_commit", restore)
            for connection in watched:
                event.remove(connection, "before_cursor_execute", limit_query)
                event.remove(connection, "rollback", note_failure)


class WaitLimit:
    """Limita la siguiente espera al tiempo que quede. Se llama antes de cada bloqueo."""

    def __init__(self, session: Session, deadline: float):
        self._session, self._deadline = session, deadline
        self._paused_at: float | None = None

    def __call__(self) -> None:
        now = monotonic()
        if self._paused_at is not None:
            self._deadline += now - self._paused_at
            self._paused_at = None
        remaining = self._deadline - now
        if remaining <= 0:
            raise AccountBusy
        # Al menos 1: para PostgreSQL, 0 sería esperar sin límite.
        self._set(max(1, int(remaining * 1000)))

    def pause(self) -> None:
        """Hasta la siguiente llamada el tiempo no cuenta, y no se espera a nadie.

        Para cambiar miles de filas ya reservadas. Trabajar no es esperar: si contara,
        los cambios más grandes se rechazarían siempre, por mucho que se repitieran. A
        cambio, si algo estuviera ocupado se rechaza en vez de esperar sin contarlo.
        """
        self()
        # Lo mínimo que admite PostgreSQL: 0 sería esperar sin límite.
        self._set(1)
        self._paused_at = monotonic()

    def _set(self, milliseconds: int) -> None:
        self._session.execute(
            select(func.set_config("lock_timeout", f"{milliseconds}ms", True))
        )


@contextmanager
def reserved(
    session: Session, resource: Hashable, seconds: float
) -> Iterator[WaitLimit]:
    """Da acceso a una cuenta, una sesión u otro dato; si no puede a tiempo, AccountBusy.

    El plazo es uno solo para el turno, la conexión y los bloqueos. Entrega una función
    que limita la siguiente espera al tiempo que quede: hay que llamarla antes de cada
    bloqueo, salvo el primero.

    Debe llamarse sin una transacción abierta: si vence el plazo, la deshace entera. El
    turno no sustituye al bloqueo de la fila, porque puede haber otros procesos.
    """
    deadline = monotonic() + seconds
    limit_wait = WaitLimit(session, deadline)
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


def lock_all(
    session: Session,
    id_column,
    condition,
    limit_wait: Callable[[], None],
    *,
    read: bool = False,
) -> None:
    """Reserva todas esas filas sin superar el plazo. Con read, otros pueden leerlas.

    PostgreSQL aplica el límite a cada fila, no al total. Por eso se reservan primero, de
    una vez, las que están libres, y después se espera a las demás de una en una.
    """
    mode = {"read": True} if read else {"key_share": True}
    query = select(id_column).where(condition).order_by(id_column)
    free = set(session.scalars(query.with_for_update(skip_locked=True, **mode)))
    for id in session.scalars(query).all():
        if id not in free:
            limit_wait()
            session.execute(
                select(id_column).where(id_column == id).with_for_update(**mode)
            )
    # Lo que se acaba de esperar ya no está disponible para lo que venga después.
    limit_wait()
