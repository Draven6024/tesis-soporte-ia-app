"""Pruebas del bloqueo que impide usar soporte_test dos veces a la vez."""

import subprocess
import sys
import time

import pytest
from db_lock import (
    TEST_DATABASE_LOCK,
    DatabaseInUse,
    LockLost,
    exclusive_test_database,
)
from integrity_tools import delete_all_rows
from sqlalchemy import Engine, event, text

from app.core.config import BACKEND_DIR

# Esta ejecución ya tiene el bloqueo real. Con otro número se prueba el ciclo completo.
OTHER_LOCK = TEST_DATABASE_LOCK + 1


def lock_owners(engine, key):
    """Procesos de PostgreSQL que tienen el bloqueo, vistos desde otra conexión."""
    query = text(
        "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted"
        " AND classid = 0 AND objid = :key AND objsubid = 1 AND database ="
        " (SELECT oid FROM pg_database WHERE datname = current_database())"
    )
    with engine.connect() as connection:
        return connection.scalars(query, {"key": key}).all()


def terminate(engine, lock):
    """Corta desde el servidor la conexión que tiene el bloqueo."""
    query = text("SELECT pg_terminate_backend(:pid, 5000)")
    with engine.connect() as connection:
        values = {"pid": lock.connection.info.backend_pid}
        assert connection.scalar(query, values)


def tables(engine):
    """Identificador interno de cada tabla: cambia si se elimina y se vuelve a crear."""
    query = text(
        "SELECT oid, relname FROM pg_class WHERE relkind = 'r'"
        " AND relnamespace = 'public'::regnamespace ORDER BY oid"
    )
    with engine.connect() as connection:
        return connection.execute(query).all()


def run_python(*arguments):
    """Ejecuta Python en otro proceso y devuelve su código y su salida."""
    result = subprocess.run(
        [sys.executable, "-X", "utf8", *arguments],
        cwd=BACKEND_DIR,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    return result.returncode, result.stdout + result.stderr


def test_only_one_connection_can_have_the_lock(database_settings, database_engine):
    with exclusive_test_database(database_settings, OTHER_LOCK) as lock:
        owner = lock.connection.info.backend_pid
        assert lock_owners(database_engine, OTHER_LOCK) == [owner]

        with pytest.raises(DatabaseInUse):
            with exclusive_test_database(database_settings, OTHER_LOCK):
                pytest.fail("Dos conexiones obtuvieron el bloqueo")
        # El intento fallido no se lo quita a quien ya lo tenía.
        assert lock_owners(database_engine, OTHER_LOCK) == [owner]
        lock.check()

    assert lock.connection.closed


def test_lock_is_released_after_an_exception(database_settings, database_engine):
    with pytest.raises(ValueError, match="fallo provocado"):
        with exclusive_test_database(database_settings, OTHER_LOCK) as lock:
            raise ValueError("fallo provocado")

    assert lock.connection.closed
    # Cerrar es inmediato, pero el servidor puede tardar un instante en liberarlo.
    deadline = time.monotonic() + 5
    while lock_owners(database_engine, OTHER_LOCK) and time.monotonic() < deadline:
        time.sleep(0.02)
    with exclusive_test_database(database_settings, OTHER_LOCK) as lock:
        lock.check()


def test_identity_is_checked_before_locking(
    monkeypatch, database_settings, database_engine
):
    monkeypatch.setattr("db_lock.EXPECTED_IDENTITY", ("otra_base", "otro_usuario"))

    with pytest.raises(RuntimeError, match="No es la base de pruebas"):
        with exclusive_test_database(database_settings, OTHER_LOCK):
            pytest.fail("Se obtuvo el bloqueo sin comprobar la base")

    assert lock_owners(database_engine, OTHER_LOCK) == []


# --- Pérdida del bloqueo ---


def test_a_lost_connection_is_detected_and_never_replaced(
    database_settings, database_engine
):
    with exclusive_test_database(database_settings, OTHER_LOCK) as lock:
        lock.check()
        terminate(database_engine, lock)

        # Es el riesgo que se quiere evitar: otra ejecución ya puede tomarlo.
        with exclusive_test_database(database_settings, OTHER_LOCK) as other:
            with pytest.raises(LockLost):
                lock.check()
            other.check()

        # Aunque quede libre, la primera no lo recupera.
        with pytest.raises(LockLost):
            lock.check()
        assert lock.connection.closed


def test_a_released_lock_is_detected_with_the_connection_open(database_settings):
    with exclusive_test_database(database_settings, OTHER_LOCK) as lock:
        lock.connection.execute("SELECT pg_advisory_unlock_all()")
        with pytest.raises(LockLost):
            lock.check()

        # Volver a tomarlo no sirve: entre medias pudo usarlo otra ejecución.
        lock.connection.execute("SELECT pg_advisory_lock(%s)", [OTHER_LOCK])
        with pytest.raises(LockLost):
            lock.check()


def test_idle_limits_do_not_close_the_connection(database_settings, database_engine):
    def add_idle_limit(dialect, record, args, arguments):
        arguments["options"] += " -c idle_session_timeout=200"

    event.listen(Engine, "do_connect", add_idle_limit)
    try:
        with exclusive_test_database(database_settings, OTHER_LOCK) as lock:
            time.sleep(1)
            lock.check()
    finally:
        event.remove(Engine, "do_connect", add_idle_limit)


# --- Ejecuciones reales de pytest ---


def test_a_second_run_stops_before_using_the_database(migrated_engine):
    [owner] = lock_owners(migrated_engine, TEST_DATABASE_LOCK)
    before = tables(migrated_engine)

    # Se elige una prueba que solo consulta: si el bloqueo fallara, no haría daño.
    code, output = run_python("-m", "pytest", "tests/test_database.py::test_select_one")

    assert code == 1
    assert "Otra ejecución de las pruebas está usando soporte_test" in output
    assert "passed" not in output and "failed" not in output
    assert "SUITE COMPLETA" not in output
    assert tables(migrated_engine) == before
    assert lock_owners(migrated_engine, TEST_DATABASE_LOCK) == [owner]


def test_unit_tests_do_not_need_the_lock(database_settings):
    # database_settings hace que esta ejecución tenga el bloqueo mientras tanto.
    code, output = run_python("-m", "pytest", "tests/test_health.py")

    assert code == 0
    assert "passed" in output


# Ejecuta pytest con el conftest.py real y otro número de bloqueo, para poder perderlo
# sin afectar a esta ejecución.
RUN_WITH_OTHER_LOCK = f"""
import sys
from functools import partial

sys.path.insert(0, "tests")
import db_lock
import pytest

db_lock.exclusive_test_database = partial(
    db_lock.exclusive_test_database, key={OTHER_LOCK}
)
sys.exit(pytest.main(["-c", "pytest.ini", "-p", "conftest", "-v", sys.argv[1]]))
"""

LOSING_RUN = """
import pytest
from alembic import command
from migration_tools import alembic_config
from sqlalchemy import text
from test_db_lock import terminate

CHANGE = text("UPDATE empresa_proveedora SET razon_social = 'Cambiada'")


@pytest.fixture
def cleaned(database_engine, database_lock):
    yield
    with database_engine.begin() as connection:
        connection.execute(CHANGE)


def test_pierde(database_settings, database_engine, database_lock{fixture}):
    {body}


def test_siguiente(database_settings):
    pass
"""
LOSE = "terminate(database_engine, database_lock)"

# Qué intenta hacer la ejecución después de perder el bloqueo: (fixture, contenido)
AFTER_LOSING = {
    "nada": ("", LOSE),
    "eliminar tablas": (
        "",
        f"{LOSE}; command.downgrade(alembic_config(database_settings), 'base')",
    ),
    "cambiar datos": (
        "",
        # En AUTOCOMMIT cada consulta se guarda sola: hay que detenerla antes.
        f"{LOSE}\n    engine = database_engine.execution_options("
        "isolation_level='AUTOCOMMIT')\n"
        "    with engine.connect() as c: c.execute(CHANGE)",
    ),
    "confirmar cambios": (
        "",
        f"with database_engine.begin() as c: c.execute(CHANGE); {LOSE}",
    ),
    "limpieza de una fixture": (", cleaned", LOSE),
}


@pytest.fixture
def saved_provider(migrated_engine, database_lock):
    """Una fila guardada de verdad, para comprobar que nadie la cambia."""
    query = text(
        "INSERT INTO empresa_proveedora (razon_social, ruc, correo, direccion)"
        " VALUES ('Ficticia', '20000000001', 'a@ficticia.example', 'Calle 1')"
    )
    with migrated_engine.begin() as connection:
        connection.execute(query)
    yield
    if database_lock.lost:
        return
    delete_all_rows(migrated_engine)


@pytest.mark.parametrize("name", AFTER_LOSING)
def test_a_run_that_loses_the_lock_stops_without_changes(
    tmp_path, migrated_engine, saved_provider, name
):
    fixture, body = AFTER_LOSING[name]
    file = tmp_path / "test_perdida.py"
    file.write_text(LOSING_RUN.format(fixture=fixture, body=body), encoding="utf-8")
    before = tables(migrated_engine)

    code, output = run_python("-c", RUN_WITH_OTHER_LOCK, str(file))

    assert code == 1
    assert "Se perdió el bloqueo de soporte_test" in output
    assert "test_siguiente PASSED" not in output
    assert "INTERNALERROR" not in output
    assert "SUITE COMPLETA" not in output
    assert tables(migrated_engine) == before
    with migrated_engine.connect() as connection:
        query = text("SELECT razon_social FROM empresa_proveedora")
        assert connection.scalars(query).all() == ["Ficticia"]


def test_a_new_run_works_after_another_lost_the_lock(tmp_path, database_settings):
    file = tmp_path / "test_perdida.py"
    file.write_text(LOSING_RUN.format(fixture="", body=LOSE), encoding="utf-8")
    code, _ = run_python("-c", RUN_WITH_OTHER_LOCK, str(file))
    assert code == 1

    file = tmp_path / "test_nueva.py"
    file.write_text("def test_nueva(database_settings):\n    pass\n", encoding="utf-8")
    code, output = run_python("-c", RUN_WITH_OTHER_LOCK, str(file))
    assert code == 0, output
    assert "test_nueva PASSED" in output
