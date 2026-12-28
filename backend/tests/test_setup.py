"""Inicialización: la primera proveedora se crea completa o no se crea.

El script se prueba siempre con el motor de soporte_test. Todos los datos son ficticios.
"""

import logging
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor

import pytest
from integrity_tools import FAKE_HASH, RUC_A, RUC_B, delete_all_rows, insert
from pydantic import SecretStr
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session

from app.core import passwords
from app.core.passwords import verify_password
from app.db.base import Base
from app.models import EmpresaProveedora, HistorialContrasena, PermisoRol, Rol, Usuario
from app.services import setup
from app.services.permissions import Permiso, change_role_permission
from app.services.setup import (
    ADMIN_FIELDS,
    PROVIDER_FIELDS,
    AlreadyInitialized,
    InconsistentState,
    OutdatedDatabase,
    clean_value,
    create_first_provider,
    ensure_can_initialize,
)
from scripts import inicializar

PASSWORD = SecretStr("Ficticia2026segura")
PROVIDER = {
    "razon_social": "Soporte Ficticio S.A.C.",
    "ruc": RUC_A,
    "correo": "contacto@proveedora.example",
    "telefono": None,
    "direccion": "Av. Inventada 100",
}
ADMIN = {
    "nombres": "Ana María",
    "apellidos": "Peña Ñahui",
    "correo": "ana@proveedora.example",
    "telefono": None,
}
# Lo que se escribe en la terminal, en orden.
ANSWERS = [
    "soporte_test",
    *(PROVIDER[f] or "" for f in PROVIDER_FIELDS),
    *(ADMIN[f] or "" for f in ADMIN_FIELDS),
    "SI",
    "sí",
]


def contents(engine):
    """Todas las filas de todas las tablas."""
    with engine.connect() as connection:
        return {
            table.name: connection.execute(select(table)).all()
            for table in Base.metadata.sorted_tables
        }


def counts(engine):
    return {name: len(rows) for name, rows in contents(engine).items() if rows}


COMPLETE = {
    "empresa_proveedora": 1,
    "usuario": 1,
    "historial_contrasena": 1,
    "permiso_rol": 17,
}


@pytest.fixture
def engine(migrated_engine, database_lock):
    """Base vacía al empezar y al terminar."""
    assert counts(migrated_engine) == {}
    yield migrated_engine
    if not database_lock.lost:
        delete_all_rows(migrated_engine)


@pytest.fixture
def terminal(monkeypatch):
    """Simula lo que escribe una persona. Una excepción simula una interrupción."""

    def _terminal(answers):
        pending = iter(answers)

        def answer(prompt=""):
            print(prompt)
            value = next(pending)
            if isinstance(value, type):
                raise value
            return value() if callable(value) else value

        monkeypatch.setattr("builtins.input", answer)
        return pending

    return _terminal


def create(engine, provider=PROVIDER, admin=ADMIN):
    with Session(engine) as session, session.begin():
        create_first_provider(session, provider, admin, PASSWORD)


def shown_password(output):
    [password] = re.findall(r"^    ([A-Za-z0-9]{16})$", output, re.MULTILINE)
    return password


# --- Validación ---


@pytest.mark.parametrize(
    ("model", "column"),
    [(EmpresaProveedora, c) for c in ("razon_social", "ruc", "correo", "direccion")]
    + [(Usuario, c) for c in ("nombres", "apellidos", "correo")],
)
def test_required_fields(model, column):
    for empty in ("", "   ", "\t\n", None):
        with pytest.raises(ValueError, match="obligatorio"):
            clean_value(model, column, empty)


@pytest.mark.parametrize("model", [EmpresaProveedora, Usuario])
def test_phone_is_optional(model):
    assert clean_value(model, "telefono", "  ") is None
    assert clean_value(model, "telefono", " 999 000 111 ") == "999 000 111"


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("ruc", "2000000000"),
        ("ruc", "200000000011"),
        ("ruc", "2000000000a"),
        ("ruc", "٢٠٠٠٠٠٠٠٠٠١"),
        ("correo", "sin-arroba"),
        ("correo", "a@b@c"),
        ("correo", "ana maria@correo.example"),
        ("correo", "a" * 250 + "@b.pe"),
        ("telefono", "9" * 21),
        ("razon_social", "x" * 256),
        ("direccion", "Av. Uno\nDos"),
        ("direccion", "Av.\x00"),
    ],
)
def test_invalid_values(column, value):
    with pytest.raises(ValueError):
        clean_value(EmpresaProveedora, column, value)


def test_limits_and_accents_are_accepted():
    assert clean_value(EmpresaProveedora, "razon_social", "ñ" * 255) == "ñ" * 255
    assert clean_value(Usuario, "apellidos", " Peña Ñahui ") == "Peña Ñahui"


def test_accents_are_saved_in_a_single_way():
    decomposed = unicodedata.normalize("NFD", "Peña")
    assert decomposed != "Peña"
    assert clean_value(Usuario, "apellidos", decomposed) == "Peña"
    # La longitud se cuenta después de unificar.
    long = unicodedata.normalize("NFD", "ñ" * 255)
    assert clean_value(EmpresaProveedora, "razon_social", long) == "ñ" * 255


def test_the_service_validates_too(engine):
    for provider, admin in [
        (PROVIDER | {"ruc": "123"}, ADMIN),
        (PROVIDER, ADMIN | {"correo": None}),
    ]:
        with pytest.raises(ValueError):
            create(engine, provider, admin)
    assert counts(engine) == {}


# --- Creación ---


def test_everything_is_created(engine):
    create(engine)

    assert counts(engine) == COMPLETE
    with Session(engine) as session:
        provider = session.scalars(select(EmpresaProveedora)).one()
        admin = session.scalars(select(Usuario)).one()
        history = session.scalars(select(HistorialContrasena)).one()

        assert {f: getattr(provider, f) for f in PROVIDER} == PROVIDER
        assert {f: getattr(admin, f) for f in ADMIN} == ADMIN
        assert provider.estado and admin.estado
        assert admin.rol == Rol.ADMINISTRADOR_SOPORTE
        assert admin.empresa_proveedora_id == provider.id
        assert admin.nombre_usuario is None
        assert admin.debe_cambiar_contrasena
        assert history.usuario_id == admin.id
        assert history.contrasena_hash == admin.contrasena_hash
        assert verify_password(PASSWORD, admin.contrasena_hash)
        off = select(PermisoRol.permiso).where(~PermisoRol.habilitado)
        assert session.scalars(off).all() == [Permiso.RUC_CORREGIR_CON_INCIDENCIAS]

        # El administrador creado puede ejercer su función.
        assert change_role_permission(
            session,
            admin.id,
            rol=Rol.TECNICO,
            permiso=Permiso.RUC_CAMBIAR_ESTADO,
            habilitado=False,
        )
        session.rollback()


def test_nothing_exists_until_it_is_confirmed(engine):
    with Session(engine) as session:
        create_first_provider(session, PROVIDER, ADMIN, PASSWORD)
        assert counts(engine) == {}
    assert counts(engine) == {}


@pytest.mark.parametrize(
    "table", ["empresa_proveedora", "usuario", "historial_contrasena", "permiso_rol"]
)
def test_an_error_at_any_point_leaves_nothing(engine, table):
    def fail(connection, cursor, statement, *_):
        if statement.startswith(f"INSERT INTO {table} "):
            raise RuntimeError("fallo ficticio")

    event.listen(engine, "after_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError):
            create(engine)
    finally:
        event.remove(engine, "after_cursor_execute", fail)
    assert counts(engine) == {}


# --- Estado previo ---


def test_an_existing_provider_is_not_touched(engine):
    create(engine)
    before = contents(engine)

    with pytest.raises(AlreadyInitialized):
        create(engine, PROVIDER | {"ruc": RUC_B}, ADMIN | {"correo": "b@b.example"})
    assert contents(engine) == before


def test_inactive_data_is_still_an_existing_provider(engine):
    create(engine)
    with engine.begin() as connection:
        connection.execute(text("UPDATE empresa_proveedora SET estado = false"))
        connection.execute(text("UPDATE usuario SET estado = false"))
        connection.execute(text("UPDATE permiso_rol SET habilitado = false"))

    with pytest.raises(AlreadyInitialized):
        create(engine)


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ("DELETE FROM permiso_rol WHERE rol = 'JEFE_MYPE'", "le faltan 3 permisos"),
        ("DELETE FROM historial_contrasena", "registro inicial de contraseña"),
        ("UPDATE usuario SET rol = 'TECNICO'", "no tiene administrador"),
    ],
)
def test_incomplete_data_is_reported_but_not_repaired(engine, damage, message):
    create(engine)
    with engine.begin() as connection:
        connection.execute(text(damage))
    before = contents(engine)

    with pytest.raises(InconsistentState, match=message):
        create(engine)
    assert contents(engine) == before


def test_a_second_incomplete_provider_is_reported(engine):
    create(engine)
    with engine.begin() as connection:
        second = insert(connection, "empresa_proveedora", ruc=RUC_B)

    with pytest.raises(InconsistentState, match=f"La proveedora {second} no tiene"):
        create(engine)


def test_data_without_a_provider_is_reported(connection):
    """Solo es posible si alguien quitó a mano una clave foránea."""
    connection.execute(
        text("ALTER TABLE usuario DROP CONSTRAINT fk_usuario_empresa_proveedora_id")
    )
    insert(connection, "usuario", rol="TECNICO", empresa_proveedora_id=1)

    with Session(connection) as session, pytest.raises(InconsistentState) as caught:
        ensure_can_initialize(session)
    assert "usuario" in str(caught.value)


@pytest.mark.parametrize("version", ["eb1c3daade37", None])
def test_an_outdated_database_is_rejected(connection, version):
    connection.execute(text("DELETE FROM alembic_version"))
    if version:
        query = text("INSERT INTO alembic_version VALUES (:version)")
        connection.execute(query, {"version": version})

    with Session(connection) as session, pytest.raises(OutdatedDatabase):
        ensure_can_initialize(session)


# --- Dos ejecuciones a la vez ---


@pytest.mark.parametrize("first_commits", [True, False])
def test_two_simultaneous_executions(engine, first_commits):
    other = PROVIDER | {"ruc": RUC_B}, ADMIN | {"correo": "b@b.example"}

    def run_second():
        with Session(engine) as session, session.begin():
            session.execute(text("SET LOCAL application_name = 'segunda'"))
            create_first_provider(session, *other, PASSWORD)

    waiting = text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE wait_event_type = 'Lock' AND application_name = 'segunda'"
    )
    with ThreadPoolExecutor(1) as executor, Session(engine) as first:
        create_first_provider(first, PROVIDER, ADMIN, PASSWORD)
        second = executor.submit(run_second)
        deadline = time.monotonic() + 8
        with engine.connect() as monitor:
            while not monitor.scalar(waiting):
                monitor.rollback()
                assert time.monotonic() < deadline, "La segunda no llegó a esperar"
                time.sleep(0.05)
        if first_commits:
            first.commit()
            with pytest.raises(AlreadyInitialized):
                second.result(timeout=15)
        else:
            first.rollback()
            second.result(timeout=15)

    assert counts(engine) == COMPLETE
    [provider] = contents(engine)["empresa_proveedora"]
    assert provider.ruc == (RUC_A if first_commits else RUC_B)


# --- El script ---


def test_script_creates_everything_and_shows_the_password_once(
    engine, terminal, capsys, caplog
):
    caplog.set_level(logging.DEBUG)
    logging.getLogger("sqlalchemy").setLevel(logging.DEBUG)
    try:
        pending = terminal(ANSWERS)
        assert inicializar.initialize(engine) == 0
    finally:
        logging.getLogger("sqlalchemy").setLevel(logging.NOTSET)

    assert next(pending, None) is None
    assert counts(engine) == COMPLETE
    output = capsys.readouterr()
    password = shown_password(output.out)
    assert output.out.count(password) == 1
    assert password not in output.err
    assert caplog.text and password not in caplog.text
    # En la base solo queda el hash, y corresponde a la contraseña mostrada.
    assert password not in str(contents(engine))
    [user] = contents(engine)["usuario"]
    assert verify_password(SecretStr(password), user.contrasena_hash)


@pytest.mark.parametrize("stop", [KeyboardInterrupt, EOFError])
@pytest.mark.parametrize("position", range(len(ANSWERS)))
def test_script_can_be_interrupted_at_any_question(
    engine, terminal, capsys, position, stop
):
    terminal([*ANSWERS[:position], stop])

    assert inicializar.initialize(engine) == 1

    assert counts(engine) == {}
    output = capsys.readouterr().out
    assert inicializar.NOTHING_CREATED in output
    # Solo se avisa de descartar la contraseña si llegó a mostrarse.
    assert (inicializar.DISCARD in output) == (position == len(ANSWERS) - 1)


@pytest.mark.parametrize(
    ("position", "answer"),
    [(0, "soporte_dev"), (0, ""), (-2, "no"), (-2, ""), (-1, "no"), (-1, "")],
)
def test_script_needs_explicit_confirmations(engine, terminal, position, answer):
    answers = list(ANSWERS)
    answers[position] = answer
    terminal(answers)

    assert inicializar.initialize(engine) == 1
    assert counts(engine) == {}


def test_script_shows_the_real_database(engine, terminal, capsys):
    terminal([""])
    inicializar.initialize(engine)

    output = capsys.readouterr().out
    assert "Base de datos: soporte_test\n" in output
    assert "Usuario: soporte_test_app\n" in output


def test_script_asks_again_for_invalid_values(engine, terminal, capsys):
    ruc = ANSWERS.index(RUC_A)
    terminal([*ANSWERS[:ruc], "", "123", *ANSWERS[ruc:]])

    assert inicializar.initialize(engine) == 0
    output = capsys.readouterr().out
    assert "Es obligatorio." in output
    assert "11 dígitos" in output


@pytest.mark.parametrize("damage", [None, "DELETE FROM historial_contrasena"])
def test_script_stops_before_asking_if_there_is_data(
    engine, terminal, capsys, damage
):
    create(engine)
    if damage:
        with engine.begin() as connection:
            connection.execute(text(damage))
    before = contents(engine)
    terminal(ANSWERS[:1])

    assert inicializar.initialize(engine) == 1
    assert contents(engine) == before
    output = capsys.readouterr().out
    assert ("registro inicial" if damage else "Ya existe una proveedora") in output


def test_script_stops_if_another_one_finished_meanwhile(engine, terminal, capsys):
    """La otra ejecución termina mientras esta espera la última respuesta."""

    def other_finishes():
        create(engine)
        return "SI"

    terminal([*ANSWERS[:-1], other_finishes])

    assert inicializar.initialize(engine) == 1
    assert counts(engine) == COMPLETE
    output = capsys.readouterr().out
    assert "Ya existe una proveedora" in output
    assert inicializar.DISCARD in output


def test_script_stops_if_the_database_changes(engine, terminal, capsys, monkeypatch):
    real = inicializar.identity
    targets = iter([real, lambda s: ("otra", *real(s)[1:])])
    monkeypatch.setattr(inicializar, "identity", lambda s: next(targets)(s))
    terminal(ANSWERS)

    assert inicializar.initialize(engine) == 1
    assert "no es a la base confirmada" in capsys.readouterr().out
    assert counts(engine) == {}


def test_script_errors_reveal_nothing(engine, terminal, capsys, monkeypatch):
    def database_error(session, *args):
        # El mensaje de PostgreSQL incluye el valor repetido.
        for _ in range(2):
            insert(session.connection(), "empresa_proveedora")

    def unexpected(session, provider, admin, password):
        raise RuntimeError(password.get_secret_value())

    for failure, message in [
        (database_error, "código 23505"),
        (unexpected, "Error inesperado (RuntimeError)"),
    ]:
        monkeypatch.setattr(inicializar, "create_first_provider", failure)
        terminal(ANSWERS)

        assert inicializar.initialize(engine) == 1

        output = capsys.readouterr()
        assert message in output.out
        assert RUC_A not in output.out
        assert output.out.count(shown_password(output.out)) == 1
        assert output.err == ""
        assert inicializar.DISCARD in output.out
        assert counts(engine) == {}


# --- Fallo al confirmar: los datos pudieron guardarse o no ---

CONFIRMED = "la contraseña mostrada es la correcta"


@pytest.fixture
def failing_commit(monkeypatch):
    """La conexión se corta al confirmar. Devuelve cuántas veces se intentó."""
    real = Session.commit

    def _failing_commit(before_error, error=None):
        attempts = []

        def commit(session):
            attempts.append(session)
            before_error(session, real)
            raise error or OperationalError("COMMIT", None, Exception("cortada"))

        monkeypatch.setattr(Session, "commit", commit)
        return attempts

    return _failing_commit


def saves(session, commit):
    commit(session)


def loses(session, commit):
    session.rollback()


@pytest.mark.parametrize("error", [None, KeyboardInterrupt()])
def test_failed_commit_but_saved(engine, terminal, capsys, failing_commit, error):
    attempts = failing_commit(saves, error)
    terminal(ANSWERS)

    assert inicializar.initialize(engine) == 0

    output = capsys.readouterr().out
    assert CONFIRMED in output
    assert inicializar.DISCARD not in output
    assert counts(engine) == COMPLETE
    [user] = contents(engine)["usuario"]
    assert verify_password(SecretStr(shown_password(output)), user.contrasena_hash)
    assert len(attempts) == 1


def test_failed_commit_and_not_saved(engine, terminal, capsys, failing_commit):
    attempts = failing_commit(loses)
    terminal(ANSWERS)

    assert inicializar.initialize(engine) == 1

    output = capsys.readouterr().out
    assert inicializar.NOTHING_CREATED in output
    assert inicializar.DISCARD in output
    assert CONFIRMED not in output
    # No se reintenta por su cuenta.
    assert counts(engine) == {}
    assert len(attempts) == 1


def test_failed_commit_and_another_person_initializes(
    engine, terminal, capsys, failing_commit
):
    """Existe una proveedora completa, incluso con los mismos datos, pero es otra."""

    def loses_and_other_creates(session, commit):
        session.rollback()
        create(engine)

    failing_commit(loses_and_other_creates)
    terminal(ANSWERS)

    assert inicializar.initialize(engine) == 1

    output = capsys.readouterr().out
    assert inicializar.DISCARD in output
    assert CONFIRMED not in output
    assert counts(engine) == COMPLETE
    [user] = contents(engine)["usuario"]
    assert verify_password(PASSWORD, user.contrasena_hash)


def check_uncertain(output):
    # Identifica la base del intento.
    [server] = re.findall(r"^Servidor: (.+)$", output, re.MULTILINE)
    host, port = server.rsplit(":", 1)
    message = inicializar.UNCERTAIN.format(name="soporte_test", host=host, port=port)
    assert message in output
    for certain in (CONFIRMED, inicializar.DISCARD, inicializar.NOTHING_CREATED):
        assert certain not in output


@pytest.mark.parametrize("result", [saves, loses])
def test_uncertain_if_it_cannot_be_checked(
    engine, terminal, capsys, failing_commit, monkeypatch, result
):
    def fail(*args):
        raise OperationalError("SELECT", None, Exception("cortada"))

    failing_commit(result)
    monkeypatch.setattr(inicializar, "was_saved", fail)
    terminal(ANSWERS)

    assert inicializar.initialize(engine) == 1
    check_uncertain(capsys.readouterr().out)


def test_uncertain_if_the_check_reaches_another_database(
    engine, terminal, capsys, failing_commit, monkeypatch
):
    real = inicializar.identity
    targets = iter([real, real, lambda s: ("otra", *real(s)[1:])])
    monkeypatch.setattr(inicializar, "identity", lambda s: next(targets)(s))
    failing_commit(saves)
    terminal(ANSWERS)

    assert inicializar.initialize(engine) == 1
    check_uncertain(capsys.readouterr().out)


@pytest.mark.parametrize(
    "column", ["contrasena_hash = :hash", "correo = 'otro@b.example'"]
)
def test_uncertain_if_the_administrator_is_not_exactly_the_same(
    engine, terminal, capsys, failing_commit, column
):
    def saves_and_changes(session, commit):
        commit(session)
        with engine.begin() as connection:
            query = text(f"UPDATE usuario SET {column}")
            values = {"hash": FAKE_HASH} if ":hash" in column else {}
            connection.execute(query, values)

    failing_commit(saves_and_changes)
    terminal(ANSWERS)

    assert inicializar.initialize(engine) == 1
    check_uncertain(capsys.readouterr().out)


@pytest.fixture
def short_timeout(monkeypatch):
    query = text("SET LOCAL lock_timeout = '200ms'")
    monkeypatch.setattr(setup, "LOCK_TIMEOUT", query)


def test_uncertain_while_the_transaction_is_still_open(
    engine, terminal, capsys, failing_commit, short_timeout
):
    """El servidor aún no la terminó: lo que falta ahora podría guardarse después."""
    still_open = engine.connect()

    def keeps_the_lock(session, commit):
        session.rollback()
        still_open.execute(
            text("LOCK TABLE empresa_proveedora IN SHARE ROW EXCLUSIVE MODE")
        )

    failing_commit(keeps_the_lock)
    terminal(ANSWERS)
    try:
        assert inicializar.initialize(engine) == 1
    finally:
        still_open.close()
    check_uncertain(capsys.readouterr().out)


def test_the_hash_is_not_shown_by_mistake(engine):
    with Session(engine) as session:
        created = create_first_provider(session, PROVIDER, ADMIN, PASSWORD)
    assert created.contrasena_hash not in repr(created)


def test_a_stuck_database_does_not_wait_forever(engine, short_timeout):
    """Otra conexión con la tabla ocupada: se abandona, sin crear nada."""
    with engine.begin() as busy:
        insert(busy, "empresa_proveedora", ruc=RUC_B)
        with pytest.raises(DBAPIError) as caught:
            create(engine)
        busy.rollback()
    assert caught.value.orig.sqlstate == "55P03"
    assert counts(engine) == {}


# --- Arranque del script, sin base de datos ---


@pytest.fixture
def no_database(monkeypatch):
    def forbidden(*args):
        raise AssertionError("No debía conectarse")

    monkeypatch.setattr(inicializar, "create_database_engine", forbidden)
    monkeypatch.setattr("sys.argv", ["inicializar"])


@pytest.mark.parametrize("redirected", ["stdin", "stdout"])
def test_script_only_runs_in_a_terminal(no_database, monkeypatch, capsys, redirected):
    for name in ("stdin", "stdout"):
        monkeypatch.setattr(f"sys.{name}.isatty", lambda v=name != redirected: v)

    assert inicializar.main() == 1
    assert "terminal" in capsys.readouterr().out


@pytest.mark.parametrize(
    "arguments",
    [["--contrasena=Ficticia2026"], ["-p", "Ficticia2026"], ["Ficticia2026"]],
)
def test_script_rejects_arguments_without_repeating_them(
    no_database, monkeypatch, capsys, arguments
):
    monkeypatch.setattr("sys.argv", ["inicializar", *arguments])

    assert inicializar.main() == 2
    output = capsys.readouterr()
    assert output.out == f"{inicializar.NO_ARGUMENTS}\n"
    assert output.err == ""


def test_invalid_settings_do_not_show_values(no_database, monkeypatch, capsys):
    for name in ("stdin", "stdout"):
        monkeypatch.setattr(f"sys.{name}.isatty", lambda: True)
    monkeypatch.setenv("DB_PORT", "valor-visible")

    assert inicializar.main() == 1
    output = capsys.readouterr().out
    assert "DB_PORT" in output
    assert "valor-visible" not in output


def test_the_temporary_password_is_the_secure_one():
    """Usa el generador ya probado en test_passwords.py, no uno propio."""
    generator = inicializar.generate_temporary_password
    assert generator is passwords.generate_temporary_password
