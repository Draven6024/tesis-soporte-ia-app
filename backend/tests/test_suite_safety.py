"""Pruebas de la propia suite: qué muestra y cuándo puede darse por completa.

Cada caso ejecuta pytest en un proyecto temporal, con el conftest.py real y pruebas
mínimas. Se lanzan varios a la vez para no alargar la suite.
"""

import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.core.config import BACKEND_DIR

COMPLETE = "SUITE COMPLETA"
PARTIAL = "EJECUCIÓN PARCIAL"

# La ruta no existe, así que la conexión falla de inmediato.
ENV_TEST = """DB_HOST=/no-existe
DB_PORT=5432
DB_NAME=soporte_test
DB_USER=soporte_test_app
DB_PASSWORD='clave-visible'
"""
ENV_DEVELOPMENT = ENV_TEST.replace("soporte_test_app", "soporte_app").replace(
    "soporte_test", "soporte_dev"
)

TWO_TESTS = "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n"
SELECTION = {"test_uno.py": TWO_TESTS, "test_dos.py": TWO_TESTS}
INTEGRATION = {
    "test_uno.py": TWO_TESTS,
    "test_dos.py": "def test_base(database_settings):\n    pass\n",
}

# Fallos provocados: una conexión rechazada, una comparación que incluye la
# contraseña entre los argumentos y un error dentro de la función auxiliar. No usan
# database_settings para que la ejecución no se detenga antes por falta de conexión.
FAILURES = {
    "test_uno.py": """
import logging

import pytest
from app.db.session import create_database_engine
from db_checks import is_wrong_password
from db_settings import DatabaseTestSettings
from sqlalchemy import text


@pytest.fixture
def settings():
    return DatabaseTestSettings()


def test_conexion(settings):
    logging.getLogger("sqlalchemy").setLevel(logging.DEBUG)
    with create_database_engine(settings).connect() as connection:
        connection.scalar(text("SELECT 1"))


def test_comparacion(settings):
    assert is_wrong_password(settings, settings.db_password)


def test_error_interno(settings):
    is_wrong_password(None, settings.db_password)
"""
}


def first_test(body):
    return {"test_uno.py": TWO_TESTS.replace("pass", body, 1)}


# Nombre del caso: (archivos de pruebas, argumentos de pytest, .env.test)
COMPLETE_RUNS = {
    "sin argumentos": (SELECTION, [], None),
    "carpeta": (SELECTION, ["tests"], None),
    "todos los archivos": (
        SELECTION,
        ["tests/test_uno.py", "tests/test_dos.py"],
        None,
    ),
}
PARTIAL_RUNS = {
    "un caso por archivo": (
        SELECTION,
        ["tests/test_uno.py::test_a", "tests/test_dos.py::test_a"],
        None,
    ),
    "un archivo": (SELECTION, ["tests/test_uno.py"], None),
    "filtro -k": (SELECTION, ["-k", "test_a"], None),
    "marcador -m": (INTEGRATION, ["-m", "not integration"], None),
    "--deselect": (SELECTION, ["--deselect", "tests/test_uno.py::test_a"], None),
    "--ignore": (SELECTION, ["--ignore", "tests/test_uno.py"], None),
    "--collect-only": (SELECTION, ["--collect-only"], None),
    "--setup-only": (SELECTION, ["--setup-only"], None),
    "--setup-plan": (SELECTION, ["--setup-plan"], None),
    "omitida": (first_test("import pytest; pytest.skip()"), [], None),
    "fallo esperado": (first_test("import pytest; pytest.xfail()"), [], None),
}
STOPPED_RUNS = {"detenida con -x": (first_test("assert False"), ["-x"], None)}
INVALID_RUNS = {
    "sin .env.test": (INTEGRATION, [], None),
    "credenciales de desarrollo": (INTEGRATION, [], ENV_DEVELOPMENT),
    "sin conexión": (INTEGRATION, [], ENV_TEST),
}
FAILED_RUNS = {
    "normal": (FAILURES, [], ENV_TEST),
    "--tb=long": (FAILURES, ["--tb=long", "--showlocals", "-vv"], ENV_TEST),
    "--full-trace": (FAILURES, ["--full-trace", "-rA"], ENV_TEST),
    "--tb=native": (FAILURES, ["--tb=native"], ENV_TEST),
}
RUNS = COMPLETE_RUNS | PARTIAL_RUNS | STOPPED_RUNS | INVALID_RUNS | FAILED_RUNS


def run_pytest(folder, files, arguments, env_test):
    """Crea el proyecto temporal, ejecuta pytest y devuelve su código y salida."""
    ignore = shutil.ignore_patterns("__pycache__")
    shutil.copytree(BACKEND_DIR / "app", folder / "app", ignore=ignore)
    shutil.copy(BACKEND_DIR / "pytest.ini", folder)
    (folder / "tests").mkdir()
    for name in ("conftest.py", "db_settings.py", "db_checks.py", "db_lock.py"):
        shutil.copy(BACKEND_DIR / "tests" / name, folder / "tests")
    for name, content in files.items():
        (folder / "tests" / name).write_text(content, encoding="utf-8")
    if env_test is not None:
        (folder / ".env.test").write_text(env_test, encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "pytest", *arguments],
        cwd=folder,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    return result.returncode, result.stdout + result.stderr


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    """Ejecuta todos los casos, cuatro a la vez, y devuelve sus resultados."""
    folders = [tmp_path_factory.mktemp("proyecto") for _ in RUNS]
    with ThreadPoolExecutor(max_workers=4) as pool:
        runs = [
            pool.submit(run_pytest, folder, *run)
            for folder, run in zip(folders, RUNS.values(), strict=True)
        ]
        return {name: run.result() for name, run in zip(RUNS, runs, strict=True)}


@pytest.mark.parametrize("name", COMPLETE_RUNS)
def test_complete_run_is_reported_as_complete(results, name):
    code, output = results[name]

    assert code == 0
    assert "4 passed" in output
    assert COMPLETE in output
    assert PARTIAL not in output


@pytest.mark.parametrize("name", PARTIAL_RUNS)
def test_incomplete_run_is_reported_as_partial(results, name):
    code, output = results[name]

    assert code == 0
    assert PARTIAL in output
    assert COMPLETE not in output


@pytest.mark.parametrize("name", STOPPED_RUNS)
def test_stopped_run_is_reported_as_partial(results, name):
    code, output = results[name]

    assert code == 1
    assert PARTIAL in output
    assert COMPLETE not in output


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("sin .env.test", "Revisa: DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD."),
        ("credenciales de desarrollo", "Revisa: DB_NAME, DB_USER."),
        ("sin conexión", "No se pudo conectar a soporte_test"),
    ],
)
def test_integration_stops_if_the_database_is_not_available(results, name, message):
    code, output = results[name]

    assert code == 1
    assert message in output
    assert "passed" not in output
    assert COMPLETE not in output
    assert "clave-visible" not in output


@pytest.mark.parametrize("name", FAILED_RUNS)
def test_failures_do_not_show_the_password(results, name):
    code, output = results[name]

    assert code == 1
    assert "3 failed" in output
    assert COMPLETE not in output
    assert "clave-visible" not in output
