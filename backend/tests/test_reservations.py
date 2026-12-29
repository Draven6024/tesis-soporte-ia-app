"""Turnos y plazos, con PostgreSQL real."""

import gc
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from integrity_tools import CURRENT, CURRENT_HASH, NEW, email
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as NoConnectionAvailable
from sqlalchemy.orm import Session

from app.core.tokens import read_access_token
from app.db import session as db_session
from app.models import Rol, Usuario
from app.services import authentication, reservations
from app.services.authentication import change_password, log_in
from app.services.reservations import AccountBusy, reserved
from app.services.sessions import CurrentSession, TipoDispositivo

KEY = SecretStr("clave-ficticia-de-pruebas-con-mas-de-32-caracteres")


def lock_timeout(session):
    """Milisegundos que puede esperar la siguiente operación."""
    query = "SELECT setting::int FROM pg_settings WHERE name = 'lock_timeout'"
    return session.scalar(text(query))


def test_waiting_for_a_turn_does_not_occupy_a_connection(migrated_engine):
    with Session(migrated_engine) as first, Session(migrated_engine) as second:
        with reserved(first, "a", 1):
            assert migrated_engine.pool.checkedout() == 1
            with ThreadPoolExecutor(1) as executor:
                waiting = executor.submit(reserved(second, "a", 0.5).__enter__)
                time.sleep(0.2)
                assert migrated_engine.pool.checkedout() == 1
                with pytest.raises(AccountBusy):
                    waiting.result()
            # Otra cuenta no espera.
            with reserved(second, "b", 1):
                pass


def test_too_many_waiting_are_refused_at_once(migrated_engine):
    """Cada espera ocupa un hilo: sin límite, se agotarían."""
    release = Event()

    def wait():
        with Session(migrated_engine) as session, reserved(session, "a", 15):
            release.wait(15)

    with ThreadPoolExecutor(reservations.MAX_WAITING + 1) as executor:
        try:
            for _ in range(reservations.MAX_WAITING + 1):
                executor.submit(wait)
            deadline = time.monotonic() + 10
            while reservations._turns["a"].waiting < reservations.MAX_WAITING:
                assert time.monotonic() < deadline
                time.sleep(0.02)
            start = time.monotonic()
            with Session(migrated_engine) as session, pytest.raises(AccountBusy):
                with reserved(session, "a", 15):
                    pass
            assert time.monotonic() - start < 10
        finally:
            release.set()

    # pytest conserva el error capturado y, con él, el turno.
    gc.collect()
    assert "a" not in reservations._turns


def test_the_time_limit_includes_the_connection(migrated_engine):
    taken = [migrated_engine.connect() for _ in range(10)]
    try:
        with Session(migrated_engine) as session, ThreadPoolExecutor(1) as executor:
            start = time.monotonic()
            with pytest.raises(AccountBusy), reserved(session, "a", 0.3):
                pass
            # La espera habitual del grupo es de 10 segundos.
            assert 0.3 <= time.monotonic() - start < 5

            # Lo que se tarde en obtenerla se descuenta de los bloqueos.
            executor.submit(lambda: (time.sleep(1), taken.pop().close()))
            with reserved(session, "a", 5):
                assert 0 < lock_timeout(session) <= 4100
    finally:
        for connection in taken:
            connection.close()


def test_the_time_limit_is_shared_by_every_lock(migrated_engine):
    with Session(migrated_engine) as session:
        with pytest.raises(AccountBusy), reserved(session, "a", 1) as limit_wait:
            first = lock_timeout(session)
            time.sleep(0.4)
            limit_wait()
            assert lock_timeout(session) <= first - 390
            time.sleep(0.7)
            limit_wait()
        assert not session.in_transaction()
        # Solo afectaba a esa transacción.
        assert lock_timeout(session) == 0


def test_only_waiting_uses_up_the_limit(migrated_engine, monkeypatch):
    """En las pausas el tiempo no cuenta, pero el límite tampoco empieza de nuevo."""
    now = [1000.0]
    monkeypatch.setattr(reservations, "monotonic", lambda: now[0])
    with Session(migrated_engine) as session, reserved(session, "a", 2) as limit_wait:
        now[0] += 0.5
        limit_wait.pause()
        # Mientras tanto no se espera a nadie: es lo mínimo que admite PostgreSQL.
        assert lock_timeout(session) == 1
        now[0] += 60
        limit_wait.pause()
        now[0] += 60
        limit_wait()
        assert lock_timeout(session) == 1500
        now[0] += 1
        limit_wait.pause()
        assert lock_timeout(session) == 1
        now[0] += 60
        limit_wait()
        assert lock_timeout(session) == 500
        now[0] += 0.5
        for wait in (limit_wait, limit_wait.pause):
            with pytest.raises(AccountBusy):
                wait()


def test_other_operations_keep_the_usual_wait(migrated_engine):
    """También comprueba que esta versión de SQLAlchemy respeta el plazo."""
    pool = migrated_engine.pool
    with db_session.connection_deadline(time.monotonic() + 1):
        assert 0 < pool.timeout() <= 1
    assert pool.timeout() == db_session.POOL_TIMEOUT
    with db_session.connection_deadline(time.monotonic() - 1):
        assert pool.timeout() == 0
        taken = [migrated_engine.connect() for _ in range(10)]
        try:
            with pytest.raises(NoConnectionAvailable):
                migrated_engine.connect()
        finally:
            for connection in taken:
                connection.close()


@pytest.mark.parametrize("first", ["proveedora", "otra sesión"])
def test_a_password_change_shares_the_limit_between_its_locks(
    migrated_engine, people, monkeypatch, first
):
    """Espera dos veces, y la segunda es a otra sesión: en total, un solo plazo."""
    user = people[Rol.JEFE_MYPE]
    with Session(migrated_engine) as session:
        options = {"tipo_dispositivo": TipoDispositivo.PC}
        tokens, second, third = (
            log_in(session, KEY, email(Rol.JEFE_MYPE), CURRENT, **options).tokens
            for _ in range(3)
        )
        current = CurrentSession(
            None, read_access_token(KEY, tokens.access_token), TipoDispositivo.PC
        )
    monkeypatch.setattr(authentication, "CHANGE_WAIT", 2)
    # Sin el tiempo de los hashes, que no forma parte del plazo.
    monkeypatch.setattr(authentication, "hash_password", lambda _: CURRENT_HASH + "x")
    monkeypatch.setattr(
        authentication, "verify_password", lambda password, _: password is CURRENT
    )
    with (
        migrated_engine.connect() as released,
        migrated_engine.connect() as occupied,
        Session(migrated_engine) as session,
        ThreadPoolExecutor(1) as executor,
    ):
        hold = text("SELECT FROM sesion_usuario WHERE identificador = :id FOR UPDATE")
        if first == "proveedora":
            released.execute(text("SELECT FROM empresa_proveedora FOR UPDATE"))
        else:
            released.execute(hold, {"id": second.sesion})
        occupied.execute(hold, {"id": third.sesion})
        executor.submit(lambda: (time.sleep(1.4), released.rollback()))
        start = time.monotonic()
        with pytest.raises(AccountBusy):
            change_password(session, user, actual=CURRENT, nueva=NEW, current=current)
        elapsed = time.monotonic() - start

        assert not session.in_transaction()
    # Con un plazo por bloqueo serían 3,4 segundos.
    assert elapsed < 3
    with Session(migrated_engine) as session:
        assert session.get_one(Usuario, user).contrasena_hash == CURRENT_HASH
