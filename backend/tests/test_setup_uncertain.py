"""Inicialización: casos en que no se sabe a tiempo si los datos se guardaron.

Se usan transacciones y conexiones reales, siempre con soporte_test.
"""

import socket
import subprocess
import sys
import time
from _thread import interrupt_main
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from test_setup import (  # noqa: F401  Las fixtures se usan por su nombre.
    ANSWERS,
    COMPLETE,
    CONFIRMED,
    check_uncertain,
    contents,
    counts,
    engine,
    short_timeout,
    shown_password,
    terminal,
)

from app.core.passwords import verify_password
from app.db.session import create_database_engine
from app.services.setup import CreatedAdmin, create_first_provider
from scripts import inicializar


def cut_connection(session):
    raise OperationalError("COMMIT", None, Exception("cortada"))


@pytest.mark.parametrize("saved_late", [True, False])
def test_late_commit(
    engine,  # noqa: F811
    terminal,  # noqa: F811
    capsys,
    monkeypatch,
    short_timeout,  # noqa: F811
    saved_late,
):
    """El primer intento termina cuando el segundo ya ha pedido los datos."""
    original = Session(engine)
    with monkeypatch.context() as first_run:
        # La transacción del primer intento sigue abierta en el servidor.
        first_run.setattr(
            inicializar,
            "create_first_provider",
            lambda session, *data: create_first_provider(original, *data),
        )
        first_run.setattr(Session, "commit", cut_connection)
        terminal(ANSWERS)
        assert inicializar.initialize(engine) == 1
    output = capsys.readouterr().out
    check_uncertain(output)
    first_password = SecretStr(shown_password(output))

    def first_finishes():
        # Llegar aquí demuestra que se volvieron a pedir todos los datos.
        original.commit() if saved_late else original.rollback()
        return "SI"

    terminal([*ANSWERS[:-1], first_finishes])
    result = inicializar.initialize(engine)
    original.close()

    output = capsys.readouterr().out
    assert counts(engine) == COMPLETE
    [user] = contents(engine)["usuario"]
    # La contraseña del primer intento sirve justo cuando el segundo no crea nada.
    assert verify_password(first_password, user.contrasena_hash) == saved_late
    assert result == (1 if saved_late else 0)
    assert ("Ya existe una proveedora" in output) == saved_late
    assert (inicializar.DISCARD in output) == saved_late


def test_uncertain_message_gives_no_false_certainty():
    message = inicializar.UNCERTAIN

    assert "Conserva la contraseña" in message
    assert "hasta comprobar el resultado en esa misma base" in message
    assert "la misma base y el mismo servidor" in message
    assert "Si termina de crear la proveedora allí" in message
    assert "Que vuelva a pedir los datos no demuestra nada" in message
    assert "Lo que ocurra en otra base tampoco" in message
    # Con dos contraseñas en pantalla, debe quedar claro cuál se descarta.
    assert "en esta ejecución" in inicializar.DISCARD


# --- Plazo de la comprobación ---


def test_the_limit_is_twenty_seconds():
    assert inicializar.CHECK_LIMIT == 20


class Network:
    """Intermediario entre el programa y PostgreSQL que puede dejar de responder."""

    def __init__(self, host, port):
        self.silent = Event()
        self._target = host, port
        self._server = socket.create_server(("127.0.0.1", 0))
        self._sockets = [self._server]
        self.port = self._server.getsockname()[1]
        Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                client, _ = self._server.accept()
                server = socket.create_connection(self._target)
            except OSError:
                return
            self._sockets += [client, server]
            for source, destination in ((client, server), (server, client)):
                Thread(
                    target=self._forward, args=(source, destination), daemon=True
                ).start()

    def _forward(self, source, destination):
        try:
            while data := source.recv(65536):
                # La conexión sigue abierta, pero ya no llega nada.
                if not self.silent.is_set():
                    destination.sendall(data)
        except OSError:
            pass
        finally:
            # Si una parte se desconecta, la otra también.
            for side in (source, destination):
                side.close()

    def close(self):
        for item in self._sockets:
            item.close()


@pytest.fixture
def network(database_settings):
    network = Network(database_settings.db_host, database_settings.db_port)
    yield network
    network.close()


@pytest.fixture
def remote_engine(network, database_settings):
    address = {"db_host": "127.0.0.1", "db_port": network.port}
    engine = create_database_engine(database_settings.model_copy(update=address))
    yield engine
    engine.dispose()


@pytest.mark.parametrize("moment", ["al conectarse", "al consultar"])
def test_a_silent_connection_does_not_wait_forever(
    engine,  # noqa: F811
    remote_engine,
    network,
    terminal,  # noqa: F811
    capsys,
    monkeypatch,
    moment,
):
    real_identity = inicializar.identity
    calls = []

    def identity(session):
        calls.append(session)
        # La tercera es la de la comprobación, después del fallo.
        if len(calls) == 3 and moment == "al consultar":
            session.connection()
            network.silent.set()
        return real_identity(session)

    def commit(session):
        session.rollback()
        if moment == "al conectarse":
            network.silent.set()
        cut_connection(session)

    monkeypatch.setattr(inicializar, "identity", identity)
    monkeypatch.setattr(inicializar, "CHECK_LIMIT", 1)
    monkeypatch.setattr(Session, "commit", commit)
    terminal(ANSWERS)

    start = time.monotonic()
    assert inicializar.initialize(remote_engine) == 1

    # Incluye crear todo y calcular el hash; sin el plazo, no terminaría.
    assert time.monotonic() - start < 6
    assert len(calls) == 3
    check_uncertain(capsys.readouterr().out)
    assert counts(engine) == {}


def test_the_check_can_be_interrupted(
    engine,  # noqa: F811
    terminal,  # noqa: F811
    capsys,
    monkeypatch,
):
    """Ctrl + C durante la comprobación, sin esperar a que se agote el plazo."""
    finish = Event()

    def interrupted(*args):
        interrupt_main()
        finish.wait(10)
        raise AssertionError("Ya nadie espera este resultado")

    monkeypatch.setattr(inicializar, "was_saved", interrupted)
    monkeypatch.setattr(Session, "commit", cut_connection)
    terminal(ANSWERS)

    start = time.monotonic()
    try:
        assert inicializar.initialize(engine) == 1
    finally:
        finish.set()
    assert time.monotonic() - start < 6
    output = capsys.readouterr().out
    check_uncertain(output)
    assert CONFIRMED not in output


# --- Orden entre el resultado, el plazo y Ctrl + C ---

TARGET = ("base_ficticia", "usuario_ficticio", "192.0.2.1", 5432)
ATTEMPT = CreatedAdmin(1, 1, "ana@proveedora.example", "hash")


@pytest.fixture
def check(monkeypatch, capsys):
    """La comprobación con una consulta simulada, sin PostgreSQL."""

    def _check(query):
        monkeypatch.setattr(inicializar, "Session", lambda engine: MagicMock())
        monkeypatch.setattr(inicializar, "identity", lambda session: TARGET)
        monkeypatch.setattr(inicializar, "was_saved", lambda *args: query())
        code = inicializar.check_result(None, TARGET, ATTEMPT)
        return code, capsys.readouterr().out

    return _check


def check_only_uncertain(result):
    code, output = result
    assert code == 1
    assert "Base del intento: base_ficticia, en el servidor 192.0.2.1:5432." in output
    assert "usuario_ficticio" not in output
    for certain in (CONFIRMED, inicializar.DISCARD, inicializar.NOTHING_CREATED):
        assert certain not in output


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("late", [True, False])
def test_a_result_only_counts_before_the_deadline(check, monkeypatch, saved, late):
    now = [100.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(inicializar, "time", clock)

    def query():
        now[0] += inicializar.CHECK_LIMIT - (0 if late else 0.01)
        return saved

    result = check(query)

    if late:
        check_only_uncertain(result)
    else:
        assert result[0] == (0 if saved else 1)
        assert (CONFIRMED if saved else inicializar.DISCARD) in result[1]


@pytest.mark.parametrize("moment", ["start", "join"])
def test_ctrl_c_is_always_uncertain(check, monkeypatch, moment):
    """Al arrancar el hilo o cuando el resultado acaba de llegar."""

    interruption = Event()

    def query():
        # En «join», el resultado llega mientras se espera, no antes.
        assert moment == "start" or interruption.wait(10)
        return True

    def interrupted(thread, *args):
        interruption.set()
        getattr(Thread, moment)(thread)
        raise KeyboardInterrupt

    interrupted_thread = type("Interrupted", (Thread,), {moment: interrupted})
    monkeypatch.setattr(inicializar, "Thread", interrupted_thread)

    check_only_uncertain(check(query))


def test_the_program_ends_with_a_blocked_query():
    """En un proceso real: el hilo abandonado no impide que termine."""
    program = """
import sys
from threading import Event
from unittest.mock import MagicMock
from scripts import inicializar

target = ("base_ficticia", "usuario_ficticio", "192.0.2.1", 5432)
inicializar.CHECK_LIMIT = 0.5
inicializar.Session = lambda engine: MagicMock()
inicializar.identity = lambda session: target
inicializar.was_saved = lambda *args: Event().wait()
sys.exit(inicializar.check_result(None, target, None))
"""
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", program],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )

    assert result.stderr == ""
    check_only_uncertain((result.returncode, result.stdout))
