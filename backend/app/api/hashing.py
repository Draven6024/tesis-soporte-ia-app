"""Hilos para las operaciones que calculan hashes de contraseñas."""

from collections.abc import Callable

import anyio
from anyio.lowlevel import RunVar

# Con los hilos comunes, muchas en espera dejarían sin atender las demás peticiones.
# Cuántos hashes se calculan a la vez se limita aparte, en core/passwords.py.
PASSWORD_THREADS = 40
_password_threads: RunVar[anyio.CapacityLimiter] = RunVar("_password_threads")


async def run_hashing[T](operation: Callable[[], T]) -> T:
    """Ejecuta en uno de esos hilos una operación que calcula hashes."""
    try:
        threads = _password_threads.get()
    except LookupError:
        threads = anyio.CapacityLimiter(PASSWORD_THREADS)
        _password_threads.set(threads)
    return await anyio.to_thread.run_sync(operation, limiter=threads)
