"""Inicio de sesión y cambio de contraseña. Todas las claves son ficticias."""

import json
import logging
import secrets
import time
import traceback
import unicodedata
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from integrity_tools import (
    CURRENT,
    CURRENT_HASH,
    NEW,
    RUC_A,
    USERNAMES,
    WRONG,
    at_the_same_time,
    create_provider,
    email,
    set_passwords,
)
from pydantic import SecretStr
from sqlalchemy import event, func, select, text
from sqlalchemy.orm import Session

from app.core.passwords import PasswordPolicyError, hash_password, verify_password
from app.models import (
    HistorialContrasena,
    RegistroActividad,
    Rol,
    SesionUsuario,
    Usuario,
)
from app.services import authentication
from app.services.authentication import (
    InvalidCredentials,
    Login,
    PasswordAlreadyUsed,
    WrongCurrentPassword,
    log_in,
)
from app.services.permissions import AccessDenied
from app.services.sessions import (
    InvalidSession,
    SessionTokens,
    TipoDispositivo,
    renew_session,
    validate_session,
)

KEY = SecretStr(secrets.token_urlsafe(48))
ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
PC, MOVIL = TipoDispositivo.PC, TipoDispositivo.MOVIL
MINUTE = timedelta(minutes=1)

pytestmark = pytest.mark.usefixtures("separate_processes")


@pytest.fixture
def a(session):
    return set_passwords(session, create_provider(session, "a", RUC_A))


def enter(session, identifier, password=CURRENT, **options):
    # Debe llamarse sin una transacción abierta.
    session.commit()
    options = {"tipo_dispositivo": PC} | options
    return log_in(session, KEY, identifier, password, **options)


def change_password(session, user_id, **passwords):
    session.commit()
    authentication.change_password(session, user_id, **passwords)


def refused(session, identifier, password=CURRENT):
    with pytest.raises(InvalidCredentials) as caught:
        enter(session, identifier, password)
    return caught.value


def user_of(session, user_id):
    query = select(Usuario).where(Usuario.id == user_id)
    return session.scalars(query.execution_options(populate_existing=True)).one()


def counter(session, user_id):
    user = user_of(session, user_id)
    return user.intentos_fallidos, user.bloqueado_hasta is not None


def update_user(session, user_id, **values):
    columns = ", ".join(f"{column} = :{column}" for column in values)
    session.execute(
        text(f"UPDATE usuario SET {columns} WHERE id = :id"), values | {"id": user_id}
    )


def deactivate(session, table, row_id):
    session.execute(
        text(f"UPDATE {table} SET estado = false WHERE id = :id"), {"id": row_id}
    )


def history(session, user_id):
    """Hashes guardados, del más antiguo al más reciente."""
    return session.scalars(
        select(HistorialContrasena.contrasena_hash)
        .where(HistorialContrasena.usuario_id == user_id)
        .order_by(HistorialContrasena.fecha_creacion, HistorialContrasena.id)
    ).all()


def reasons(session, user_id):
    """Motivo de cierre de cada sesión del usuario; None si sigue abierta."""
    return session.scalars(
        select(SesionUsuario.motivo_revocacion).where(
            SesionUsuario.usuario_id == user_id
        )
    ).all()


def is_open(session, tokens):
    try:
        validate_session(session, KEY, tokens.access_token, activity=False)
    except InvalidSession:
        return False
    return True


# --- Iniciar sesión ---

IDENTIFIERS = [
    *((rol, email(rol)) for rol in Rol),
    *USERNAMES.items(),
]


@pytest.mark.parametrize("change", [str, str.upper, str.lower, "  {} ".format])
@pytest.mark.parametrize(("rol", "identifier"), IDENTIFIERS)
def test_every_role_can_log_in(session, a, rol, identifier, change):
    before = datetime.now(UTC)

    login = enter(session, change(identifier))

    current = validate_session(session, KEY, login.tokens.access_token)
    assert (current.access.usuario_id, current.access.rol) == (a[rol], rol)
    assert abs(user_of(session, a[rol]).ultimo_acceso - before) < MINUTE
    assert login.debe_cambiar_contrasena is False


def test_a_worker_without_email_logs_in_with_the_username(session, a):
    update_user(session, a[TRABAJADOR], correo=None)

    assert enter(session, USERNAMES[TRABAJADOR])


def test_the_session_keeps_the_details_of_the_device(session, a):
    login = enter(
        session,
        email(JEFE),
        mantener_sesion=True,
        dispositivo_info="Chrome",
        ip_creacion="203.0.113.7",
    )

    row = session.scalars(select(SesionUsuario)).one()
    assert row.identificador == login.tokens.sesion
    assert (row.tipo_dispositivo, row.mantener_sesion) == ("PC", True)
    assert (row.dispositivo_info, str(row.ip_creacion)) == ("Chrome", "203.0.113.7")


def test_logging_in_does_not_close_other_devices(session, a):
    first = enter(session, email(JEFE), tipo_dispositivo=MOVIL)
    second = enter(session, email(JEFE))

    assert is_open(session, first.tokens) and is_open(session, second.tokens)


def test_the_search_uses_the_unique_indexes(session, a, connection):
    queries = []

    def listener(_connection, _cursor, statement, parameters, *_):
        queries.append((statement, parameters))

    event.listen(connection, "before_cursor_execute", listener)
    authentication._find(session, email(JEFE))
    authentication._find(session, USERNAMES[TECNICO])
    event.remove(connection, "before_cursor_execute", listener)

    session.execute(text("SET LOCAL enable_seqscan = off"))
    for (query, values), index in zip(
        queries, ["uq_usuario_correo", "uq_usuario_nombre_usuario"], strict=True
    ):
        plan = connection.exec_driver_sql(f"EXPLAIN {query}", values).scalars().all()
        assert index in "".join(plan)


# --- Rechazos ---

UNKNOWN = [
    "nadie@a.example",
    "nadie",
    "",
    "   ",
    "@",
    "con\x00nulo@a.example",
    "\ud800@a.example",
    "x" * 5000 + "@a.example",
    "%@a.example",
    "' OR 1=1 --",
]


def test_accents_can_be_written_in_two_ways(session, a):
    user = session.get_one(Usuario, a[JEFE])
    user.correo = "peña@bodega.example"
    session.commit()

    login = enter(session, unicodedata.normalize("NFD", user.correo))

    assert login.debe_cambiar_contrasena is False


@pytest.mark.parametrize("identifier", UNKNOWN)
def test_unknown_accounts_are_refused(session, a, identifier):
    refused(session, identifier)

    assert session.scalars(select(SesionUsuario)).all() == []


def test_all_refusals_look_the_same_and_cost_the_same(session, a, monkeypatch):
    checked = []

    def spy(password, password_hash):
        # Coste del hash comparado, sin su parte aleatoria ni su resultado.
        checked.append(password_hash.split("$")[1:4])
        return verify_password(password, password_hash)

    update_user(
        session,
        a[ADMIN],
        intentos_fallidos=5,
        bloqueado_hasta=datetime.now(UTC) + 5 * MINUTE,
    )
    deactivate(session, "usuario", a[TECNICO])
    monkeypatch.setattr(authentication, "verify_password", spy)

    errors = [
        refused(session, "nadie@a.example"),
        refused(session, "con\x00nulo"),
        refused(session, email(JEFE), WRONG),
        refused(session, email(ADMIN)),
        refused(session, email(ADMIN), WRONG),
        refused(session, email(TECNICO)),
        refused(session, email(TECNICO), WRONG),
    ]

    assert len({(type(e), str(e), e.args) for e in errors}) == 1
    assert all(e.__cause__ is None and e.__context__ is None for e in errors)
    # Un solo hash en cada caso, y siempre del mismo coste.
    assert len(checked) == len(errors)
    assert all(cost == checked[0] for cost in checked)


SUSPENSIONS = [
    *(("usuario", rol, rol) for rol in Rol),
    *(("empresa_proveedora", "id", rol) for rol in Rol),
    ("cliente_empresarial", "client", JEFE),
    ("cliente_empresarial", "client", TRABAJADOR),
]


@pytest.mark.parametrize(("table", "key", "rol"), SUSPENSIONS)
def test_suspended_users_cannot_log_in_or_change_the_password(
    session, a, table, key, rol
):
    deactivate(session, table, a[key])

    refused(session, email(rol))
    with pytest.raises(AccessDenied):
        change_password(session, a[rol], actual=CURRENT, nueva=NEW)

    user = user_of(session, a[rol])
    assert (user.ultimo_acceso, user.contrasena_hash) == (None, CURRENT_HASH)
    assert reasons(session, a[rol]) == []


# --- Bloqueo ---


def fail(session, times, identifier=email(JEFE)):
    for _ in range(times):
        refused(session, identifier, WRONG)


def test_the_fifth_failure_blocks_for_fifteen_minutes(session, a):
    fail(session, 4)
    assert counter(session, a[JEFE]) == (4, False)

    before = datetime.now(UTC)
    fail(session, 1)

    user = user_of(session, a[JEFE])
    assert user.intentos_fallidos == 5
    assert abs(user.bloqueado_hasta - before - 15 * MINUTE) < timedelta(seconds=30)
    refused(session, email(JEFE))
    assert counter(session, a[TECNICO]) == (0, False)
    assert enter(session, email(TECNICO))


def test_both_identifiers_share_the_counter(session, a):
    fail(session, 3, email(TECNICO))
    fail(session, 2, USERNAMES[TECNICO])

    refused(session, email(TECNICO))
    refused(session, USERNAMES[TECNICO])


def test_an_organization_suspended_at_the_last_moment_is_refused_like_any_other(
    migrated_engine, people, monkeypatch
):
    def suspended(*args, **kwargs):
        raise AccessDenied

    monkeypatch.setattr(authentication, "open_session", suspended)

    with Session(migrated_engine) as session:
        refused(session, email(JEFE))
        assert user_of(session, people[JEFE]).ultimo_acceso is None


def test_a_successful_login_restarts_the_counter(session, a):
    fail(session, 4)
    enter(session, email(JEFE))
    assert counter(session, a[JEFE]) == (0, False)

    fail(session, 4)
    assert enter(session, email(JEFE))


def test_attempts_while_blocked_do_not_extend_it(session, a):
    fail(session, 5)
    until = user_of(session, a[JEFE]).bloqueado_hasta

    fail(session, 3)
    refused(session, email(JEFE))

    user = user_of(session, a[JEFE])
    assert (user.intentos_fallidos, user.bloqueado_hasta) == (5, until)


@pytest.mark.parametrize(("elapsed", "blocked"), [(14.9, True), (15, False)])
def test_the_block_ends_after_fifteen_minutes(session, a, elapsed, blocked):
    fail(session, 5)
    until = user_of(session, a[JEFE]).bloqueado_hasta - elapsed * MINUTE
    update_user(session, a[JEFE], bloqueado_hasta=until)

    if blocked:
        refused(session, email(JEFE))
        assert counter(session, a[JEFE]) == (5, True)
    else:
        assert enter(session, email(JEFE))
        assert counter(session, a[JEFE]) == (0, False)


def test_after_the_block_the_counter_starts_from_zero(session, a):
    fail(session, 5)
    update_user(session, a[JEFE], bloqueado_hasta=datetime.now(UTC) - MINUTE)

    fail(session, 1)
    assert counter(session, a[JEFE]) == (1, False)
    fail(session, 3)
    assert counter(session, a[JEFE]) == (4, False)
    fail(session, 1)
    assert counter(session, a[JEFE]) == (5, True)


def test_a_block_does_not_close_open_sessions(session, a):
    tokens = enter(session, email(JEFE)).tokens
    fail(session, 5)

    assert is_open(session, tokens)
    assert is_open(session, renew_session(session, KEY, tokens.refresh_token))


def test_a_wrong_current_password_does_not_count(session, a):
    tokens = enter(session, email(JEFE)).tokens
    fail(session, 2)

    for _ in range(6):
        with pytest.raises(WrongCurrentPassword):
            change_password(session, a[JEFE], actual=WRONG, nueva=NEW)

    assert counter(session, a[JEFE]) == (2, False)
    assert is_open(session, tokens)
    assert enter(session, email(JEFE))


def test_changing_the_password_does_not_lift_a_block(session, a):
    fail(session, 5)

    change_password(session, a[JEFE], actual=CURRENT, nueva=NEW)

    assert counter(session, a[JEFE]) == (5, True)
    refused(session, email(JEFE), NEW)


# --- Cambiar la contraseña ---


@pytest.mark.parametrize("rol", Rol)
def test_changes_the_password_and_closes_every_session(session, a, rol):
    opened = [
        enter(session, email(rol), tipo_dispositivo=device).tokens
        for device in (PC, MOVIL)
    ]
    others = [r for r in Rol if r is not rol]
    unaffected = [enter(session, email(other)).tokens for other in others]

    change_password(session, a[rol], actual=CURRENT, nueva=NEW)

    assert not any(is_open(session, tokens) for tokens in opened)
    for tokens in opened:
        with pytest.raises(InvalidSession):
            renew_session(session, KEY, tokens.refresh_token)
    assert reasons(session, a[rol]) == ["CAMBIO_CONTRASENA"] * 2
    assert all(is_open(session, tokens) for tokens in unaffected)
    refused(session, email(rol), CURRENT)
    assert enter(session, email(rol), NEW)


def test_a_temporary_password_must_be_replaced(session, a):
    update_user(session, a[TRABAJADOR], debe_cambiar_contrasena=True)
    name = USERNAMES[TRABAJADOR]

    # Mientras no se cambie, cada inicio de sesión lo sigue exigiendo.
    assert enter(session, name).debe_cambiar_contrasena is True
    assert enter(session, name).debe_cambiar_contrasena is True
    for nueva, error in (
        (CURRENT, PasswordAlreadyUsed),
        (SecretStr("corta"), PasswordPolicyError),
    ):
        with pytest.raises(error):
            change_password(session, a[TRABAJADOR], actual=CURRENT, nueva=nueva)
    assert user_of(session, a[TRABAJADOR]).debe_cambiar_contrasena is True

    change_password(session, a[TRABAJADOR], actual=CURRENT, nueva=NEW)

    assert reasons(session, a[TRABAJADOR]) == ["CAMBIO_CONTRASENA"] * 2
    refused(session, name, CURRENT)
    assert enter(session, name, NEW).debe_cambiar_contrasena is False


@pytest.mark.parametrize(
    ("actual", "nueva", "error"),
    [
        (WRONG, NEW, WrongCurrentPassword),
        (WRONG, CURRENT, WrongCurrentPassword),
        (CURRENT, SecretStr("sin-mayusculas-1"), PasswordPolicyError),
        (CURRENT, SecretStr("Aa1" + "x" * 126), PasswordPolicyError),
        (CURRENT, CURRENT, PasswordAlreadyUsed),
    ],
)
def test_a_rejected_change_modifies_nothing(session, a, actual, nueva, error):
    tokens = enter(session, email(JEFE)).tokens

    with pytest.raises(error):
        change_password(session, a[JEFE], actual=actual, nueva=nueva)
    session.commit()

    assert user_of(session, a[JEFE]).contrasena_hash == CURRENT_HASH
    assert history(session, a[JEFE]) == [CURRENT_HASH]
    assert is_open(session, tokens)


def test_the_current_and_three_previous_passwords_cannot_be_reused(session, a):
    user = a[JEFE]
    used = [CURRENT, *(SecretStr(f"Ficticia-Serie-{n}") for n in range(1, 5))]

    for position in range(1, 5):
        previous, following = used[position - 1], used[position]
        change_password(session, user, actual=previous, nueva=following)
        # La actual y, como máximo, las tres anteriores.
        recent = used[max(0, position - 3) : position + 1]
        assert len(history(session, user)) == len(recent)
        for repeated in recent:
            with pytest.raises(PasswordAlreadyUsed):
                change_password(session, user, actual=following, nueva=repeated)

    # La primera ya queda fuera de las tres anteriores: se puede volver a usar.
    saved = history(session, user)
    assert CURRENT_HASH not in saved
    assert saved[-1] == user_of(session, user).contrasena_hash
    change_password(session, user, actual=used[-1], nueva=CURRENT)
    assert enter(session, email(JEFE))
    # El historial de los demás no se toca.
    assert history(session, a[TECNICO]) == [CURRENT_HASH]


def test_reuse_is_detected_however_the_accents_are_written(session, a):
    one, two = SecretStr("Contrase\u00f1a-1"), SecretStr("Contrasen\u0303a-1")
    change_password(session, a[JEFE], actual=CURRENT, nueva=one)

    with pytest.raises(PasswordAlreadyUsed):
        change_password(session, a[JEFE], actual=two, nueva=two)


def test_an_account_without_history_cannot_repeat_its_password(session, a):
    session.execute(text("DELETE FROM historial_contrasena"))

    change_password(session, a[JEFE], actual=CURRENT, nueva=NEW)

    assert history(session, a[JEFE])[0] == CURRENT_HASH
    with pytest.raises(PasswordAlreadyUsed):
        change_password(session, a[JEFE], actual=NEW, nueva=CURRENT)


# --- Una sola transacción ---


def state(engine, user_id):
    """Lo que ve otra conexión: solo lo que ya está confirmado."""
    with Session(engine) as session:
        user = user_of(session, user_id)
        return (
            user.contrasena_hash,
            user.debe_cambiar_contrasena,
            history(session, user_id),
            reasons(session, user_id),
        )


def test_the_change_is_saved_in_a_single_commit(migrated_engine, people):
    user = people[JEFE]
    with Session(migrated_engine) as session, session.begin():
        update_user(session, user, debe_cambiar_contrasena=True)
    with Session(migrated_engine) as session:
        for _ in range(2):
            enter(session, email(JEFE))
    before = state(migrated_engine, user)
    commits = []

    def count_commit(connection):
        commits.append(connection)

    event.listen(migrated_engine, "commit", count_commit)
    try:
        with Session(migrated_engine) as session:
            change_password(session, user, actual=CURRENT, nueva=NEW)
            # Ningún servicio ha confirmado nada: los demás siguen viendo lo anterior.
            assert commits == []
            assert state(migrated_engine, user) == before
            session.commit()
        assert len(commits) == 1
    finally:
        event.remove(migrated_engine, "commit", count_commit)

    new_hash, pending, saved, closed = state(migrated_engine, user)
    assert verify_password(NEW, new_hash)
    assert pending is False
    assert saved == [CURRENT_HASH, new_hash]
    assert closed == ["CAMBIO_CONTRASENA"] * 2


def test_without_a_commit_nothing_changes(migrated_engine, people):
    with Session(migrated_engine) as session:
        enter(session, email(JEFE))
        before = state(migrated_engine, people[JEFE])
        change_password(session, people[JEFE], actual=CURRENT, nueva=NEW)
        session.rollback()

    assert state(migrated_engine, people[JEFE]) == before


@pytest.mark.parametrize("step", ["_remember", "_forget_oldest", "close_all_sessions"])
def test_a_failure_in_any_step_undoes_the_others(
    migrated_engine, people, monkeypatch, step
):
    original = getattr(authentication, step)

    def fail_afterwards(*args):
        original(*args)
        raise RuntimeError("fallo provocado")

    with Session(migrated_engine) as session:
        enter(session, email(JEFE))
        before = state(migrated_engine, people[JEFE])
        monkeypatch.setattr(authentication, step, fail_afterwards)
        with pytest.raises(RuntimeError):
            change_password(session, people[JEFE], actual=CURRENT, nueva=NEW)
        # Aunque quien llama ignore el error y confirme.
        session.commit()

    assert state(migrated_engine, people[JEFE]) == before


def test_a_failed_attempt_is_saved_before_refusing(migrated_engine, people):
    with Session(migrated_engine) as session, Session(migrated_engine) as other:
        refused(session, email(JEFE), WRONG)
        assert counter(other, people[JEFE]) == (1, False)
        session.rollback()

    with Session(migrated_engine) as session:
        assert counter(session, people[JEFE]) == (1, False)


def test_checking_a_password_does_not_make_others_wait(
    migrated_engine, people, monkeypatch
):
    """Mientras se calculan los hashes, nadie tiene reservada la fila del usuario."""
    checks = []

    def check_row_is_free(password, *args):
        with Session(migrated_engine) as other:
            other.execute(
                text("SELECT FROM usuario WHERE id = :id FOR UPDATE NOWAIT"),
                {"id": people[JEFE]},
            )
        checks.append(password)

    def verify(password, password_hash):
        check_row_is_free(password)
        return verify_password(password, password_hash)

    def create_hash(password):
        check_row_is_free(password)
        return hash_password(password)

    monkeypatch.setattr(authentication, "verify_password", verify)
    monkeypatch.setattr(authentication, "hash_password", create_hash)
    with Session(migrated_engine) as session:
        enter(session, email(JEFE))
        change_password(session, people[JEFE], actual=CURRENT, nueva=NEW)
        session.commit()
    assert len(checks) == 4


@pytest.mark.parametrize("operation", ["log_in", "change_password"])
def test_pending_changes_of_the_caller_are_not_lost(session, a, operation):
    """Ambas devuelven la conexión a mitad: exigen empezar sin nada pendiente."""
    update_user(session, a[JEFE], intentos_fallidos=3)

    with pytest.raises(RuntimeError):
        if operation == "log_in":
            log_in(session, KEY, email(JEFE), CURRENT, tipo_dispositivo=PC)
        else:
            authentication.change_password(
                session, a[JEFE], actual=CURRENT, nueva=NEW
            )

    assert counter(session, a[JEFE]) == (3, False)


# --- Operaciones simultáneas, con conexiones reales ---


def hold(user_id):
    """Ocupa la fila del usuario sin cambiarla."""
    return lambda s: authentication._locked_user(s, user_id)


def login(password=CURRENT, rol=JEFE):
    return lambda s: enter(s, email(rol), password)


def change(user_id, nueva=NEW):
    return lambda s: change_password(s, user_id, actual=CURRENT, nueva=nueva)


def renew(tokens):
    return lambda s: renew_session(s, KEY, tokens.refresh_token)


def saved_login(engine):
    with Session(engine) as session:
        return enter(session, email(JEFE)).tokens


def test_simultaneous_failures_are_all_counted(migrated_engine, people):
    results = at_the_same_time(
        migrated_engine, hold(people[JEFE]), *[login(WRONG)] * 5
    )

    assert all(isinstance(result, InvalidCredentials) for result in results)
    with Session(migrated_engine) as session:
        assert counter(session, people[JEFE]) == (5, True)


def test_the_right_password_does_not_enter_during_the_fifth_failure(
    migrated_engine, people
):
    with Session(migrated_engine) as session:
        fail(session, 4)

    # Llega mientras el quinto fallo todavía se está guardando.
    (result,) = at_the_same_time(
        migrated_engine,
        lambda s: authentication._count_attempt(
            s, people[JEFE], email(JEFE), CURRENT_HASH, matches=False
        ),
        login(),
    )

    assert isinstance(result, InvalidCredentials)
    assert state(migrated_engine, people[JEFE])[3] == []


def test_simultaneous_logins_open_independent_sessions(migrated_engine, people):
    results = at_the_same_time(migrated_engine, hold(people[JEFE]), *[login()] * 3)

    with Session(migrated_engine) as session:
        assert all(is_open(session, result.tokens) for result in results)
        assert len({result.tokens.sesion for result in results}) == 3


@pytest.mark.parametrize("change_first", [True, False])
def test_a_login_does_not_survive_a_simultaneous_change(
    migrated_engine, people, change_first
):
    user = people[JEFE]
    actions = [change(user), login()]

    results = at_the_same_time(
        migrated_engine, hold(user), *(actions if change_first else actions[::-1])
    )

    result = results[1 if change_first else 0]
    # Si el cambio va primero, la contraseña anterior ya no sirve. Si va después,
    # cierra también la sesión que se acaba de abrir.
    assert isinstance(result, InvalidCredentials if change_first else Login)
    with Session(migrated_engine) as session:
        assert reasons(session, user) == (
            [] if change_first else ["CAMBIO_CONTRASENA"]
        )
        assert counter(session, user) == (0, False)
        assert enter(session, email(JEFE), NEW)


def test_only_one_of_two_simultaneous_changes_succeeds(migrated_engine, people):
    user = people[JEFE]
    other = SecretStr("Ficticia-Otra-4")

    first, second = at_the_same_time(
        migrated_engine, hold(user), change(user), change(user, other)
    )

    assert first is None
    assert isinstance(second, WrongCurrentPassword)
    current, _, saved, _ = state(migrated_engine, user)
    assert verify_password(NEW, current)
    assert saved == [CURRENT_HASH, current]


@pytest.mark.parametrize("change_first", [True, False])
def test_a_renewal_does_not_survive_a_simultaneous_change(
    migrated_engine, people, change_first
):
    user = people[JEFE]
    tokens = saved_login(migrated_engine)
    if change_first:
        (renewed,) = at_the_same_time(migrated_engine, change(user), renew(tokens))
        assert isinstance(renewed, InvalidSession)
    else:
        # La renovación y después el cambio esperan a que se libere la sesión.
        renewed, changed = at_the_same_time(
            migrated_engine,
            lambda s: s.execute(text("SELECT FROM sesion_usuario FOR UPDATE")),
            renew(tokens),
            change(user),
        )
        assert isinstance(renewed, SessionTokens)
        assert changed is None

    with Session(migrated_engine) as session:
        assert reasons(session, user) == ["CAMBIO_CONTRASENA"]
        if not change_first:
            assert not is_open(session, renewed)
        # No es una reutilización: no se anota como tal.
        assert session.scalar(select(func.count(RegistroActividad.id))) == 0


def test_login_renewal_and_change_at_the_same_time(migrated_engine, people):
    user = people[JEFE]
    tokens = saved_login(migrated_engine)

    def hold_both(session):
        hold(user)(session)
        session.execute(text("SELECT FROM sesion_usuario FOR UPDATE"))

    # Terminar sin error demuestra que ninguna espera a otra en círculo.
    opened, renewed, changed = at_the_same_time(
        migrated_engine, hold_both, login(), renew(tokens), change(user)
    )

    assert changed is None
    with Session(migrated_engine) as session:
        assert reasons(session, user) == ["CAMBIO_CONTRASENA"] * 2
        for result in (getattr(opened, "tokens", None), renewed):
            if isinstance(result, SessionTokens):
                assert not is_open(session, result)
        assert enter(session, email(JEFE), NEW)


@pytest.mark.parametrize("operation", ["entrar", "cambiar"])
def test_nothing_is_done_while_the_account_is_deactivated(
    migrated_engine, people, operation
):
    user = people[JEFE]
    action, error = {
        "entrar": (login(), InvalidCredentials),
        "cambiar": (change(user), AccessDenied),
    }[operation]

    (result,) = at_the_same_time(
        migrated_engine, lambda s: deactivate(s, "usuario", user), action
    )

    assert isinstance(result, error)
    current, _, saved, opened = state(migrated_engine, user)
    assert (current, saved, opened) == (CURRENT_HASH, [CURRENT_HASH], [])


SUSPENDABLE = ["empresa_proveedora", "cliente_empresarial", "usuario"]


def suspend_all(table):
    return lambda s: s.execute(text(f"UPDATE {table} SET estado = false"))


def current_session(engine, lifetime=timedelta(hours=1)):
    tokens = saved_login(engine)
    with Session(engine) as session:
        current = validate_session(session, KEY, tokens.access_token)
    expires = datetime.now(UTC) + lifetime
    return replace(current, token=replace(current.token, expires=expires))


def change_from(current):
    return lambda s: change_password(
        s, current.access.usuario_id, actual=CURRENT, nueva=NEW, current=current
    )


@pytest.mark.parametrize("table", SUSPENDABLE)
def test_a_change_waits_for_a_suspension_and_is_refused(migrated_engine, people, table):
    current = current_session(migrated_engine)
    before = state(migrated_engine, people[JEFE])

    (result,) = at_the_same_time(
        migrated_engine, suspend_all(table), change_from(current)
    )

    assert isinstance(result, AccessDenied)
    assert state(migrated_engine, people[JEFE]) == before


@pytest.mark.parametrize("table", SUSPENDABLE)
def test_a_suspension_waits_for_a_change_in_progress(migrated_engine, people, table):
    """Entre la última comprobación y el guardado, nadie puede suspender."""
    current = current_session(migrated_engine)

    # El cambio se detiene en la sesión; la suspensión, en lo que el cambio reservó.
    changed, suspended = at_the_same_time(
        migrated_engine,
        lambda s: s.execute(text("SELECT FROM sesion_usuario FOR UPDATE")),
        change_from(current),
        lambda s: suspend_all(table)(s).rowcount,
    )

    assert changed is None
    assert suspended
    assert verify_password(NEW, state(migrated_engine, people[JEFE])[0])


@pytest.mark.parametrize("held", ["empresa_proveedora", "usuario", "otra sesión"])
def test_a_token_that_expires_while_the_change_waits_is_refused(
    migrated_engine, people, held
):
    other = saved_login(migrated_engine)
    current = current_session(migrated_engine, timedelta(seconds=5))
    before = state(migrated_engine, people[JEFE])
    if held == "otra sesión":
        query = text("SELECT FROM sesion_usuario WHERE identificador = :id FOR UPDATE")
        query = query.bindparams(id=other.sesion)
    else:
        query = text(f"SELECT FROM {held} FOR UPDATE")

    def wait_until_expired():
        while not current.token.has_expired():
            time.sleep(0.05)

    (result,) = at_the_same_time(
        migrated_engine,
        lambda s: s.execute(query),
        change_from(current),
        meanwhile=wait_until_expired,
    )

    assert isinstance(result, InvalidSession)
    assert state(migrated_engine, people[JEFE]) == before


def test_data_already_in_memory_does_not_hide_a_block(migrated_engine, people):
    with Session(migrated_engine) as session:
        # Hay que conservarlo en una variable: SQLAlchemy olvida lo que nadie usa.
        in_memory = user_of(session, people[JEFE])
        with Session(migrated_engine) as other:
            fail(other, 5)
        assert in_memory.bloqueado_hasta is None

        refused(session, email(JEFE))


# --- Secretos ---


def test_secrets_do_not_leak(migrated_engine, people, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="sqlalchemy.engine")
    weak = SecretStr("debilficticia")
    shown = []

    with Session(migrated_engine) as session:
        logged = enter(session, email(JEFE))
        shown.append(f"{logged!r} {logged}")
        user = user_of(session, people[JEFE])
        shown.append(f"{user!r}")
        for action in (
            lambda: enter(session, email(JEFE), WRONG),
            lambda: enter(session, "nadie", WRONG),
            lambda: change_password(session, user.id, actual=WRONG, nueva=NEW),
            lambda: change_password(session, user.id, actual=CURRENT, nueva=weak),
            lambda: change_password(session, user.id, actual=CURRENT, nueva=CURRENT),
        ):
            with pytest.raises(Exception) as caught:
                action()
            shown += traceback.format_exception(caught.value)
        change_password(session, user.id, actual=CURRENT, nueva=NEW)
        session.commit()
        hashes = history(session, user.id)
        audit = session.scalars(select(RegistroActividad)).all()

    # Estas operaciones no tienen aprobado ningún evento de auditoría.
    assert audit == []
    shown += [caplog.text, *capsys.readouterr()]
    everything = json.dumps(shown, ensure_ascii=False)
    assert "INSERT INTO historial_contrasena" in everything  # Sí se registraron las consultas.
    tokens = logged.tokens
    for secret in (CURRENT, NEW, WRONG, weak, tokens.access_token, tokens.refresh_token):
        assert secret.get_secret_value() not in everything
    assert len(hashes) == 2
    for password_hash in hashes:
        assert password_hash not in everything
