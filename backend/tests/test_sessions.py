"""Sesiones: abrir, comprobar, renovar y cerrar. Todas las claves son ficticias."""

import re
import secrets
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest
from integrity_tools import (
    RUC_A,
    RUC_B,
    at_the_same_time,
    attempt,
    create_provider,
)
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core import tokens as tokens_module
from app.core.tokens import create_access_token, create_refresh_token
from app.models import RegistroActividad, Rol, SesionUsuario
from app.services import sessions
from app.services.permissions import AccessDenied
from app.services.sessions import (
    InvalidSession,
    MotivoRevocacion,
    SessionTokens,
    TipoDispositivo,
    close_all_sessions,
    close_session,
    open_session,
    renew_session,
    validate_session,
)

KEY = SecretStr(secrets.token_urlsafe(48))
OTHER_KEY = SecretStr(secrets.token_urlsafe(48))
ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
PC, MOVIL = TipoDispositivo.PC, TipoDispositivo.MOVIL
LOGOUT = MotivoRevocacion.LOGOUT
MINUTE, HOUR, DAY = timedelta(minutes=1), timedelta(hours=1), timedelta(days=1)

# Las tres formas de abrir una sesión.
DEVICES = {
    "móvil": {"tipo_dispositivo": MOVIL},
    "PC": {"tipo_dispositivo": PC},
    "PC que mantiene la sesión": {"tipo_dispositivo": PC, "mantener_sesion": True},
}
every_device = pytest.mark.parametrize("device", DEVICES.values(), ids=DEVICES)
expiring_devices = pytest.mark.parametrize(
    "device", list(DEVICES.values())[:2], ids=list(DEVICES)[:2]
)


pytestmark = pytest.mark.usefixtures("separate_processes")


@pytest.fixture
def a(session):
    return create_provider(session, "a", RUC_A)


def start(session, user, **options):
    return open_session(session, KEY, user, **({"tipo_dispositivo": PC} | options))


def row_of(session, tokens):
    query = select(SesionUsuario).filter_by(identificador=tokens.sesion)
    return session.scalars(query.execution_options(populate_existing=True)).one()


def audit(session):
    return session.scalars(select(RegistroActividad)).all()


def let_time_pass(session, tokens, elapsed):
    """Retrasa todas las fechas de la sesión, como si hubiera pasado ese tiempo."""
    session.execute(
        text(
            "UPDATE sesion_usuario SET fecha_creacion = fecha_creacion - :t,"
            " fecha_expiracion = fecha_expiracion - :t,"
            " fecha_ultima_actividad = fecha_ultima_actividad - :t"
            " WHERE identificador = :id"
        ),
        {"t": elapsed, "id": tokens.sesion},
    )


def set_active(session, table, row_id, value):
    session.execute(
        text(f"UPDATE {table} SET estado = :value WHERE id = :id"),
        {"value": value, "id": row_id},
    )


def is_open(session, tokens):
    """Si la sesión permite trabajar. No la alarga."""
    try:
        validate_session(session, KEY, tokens.access_token, activity=False)
    except InvalidSession:
        return False
    return True


def rejected_renewal(session, token, key=KEY):
    with pytest.raises(InvalidSession) as caught:
        renew_session(session, key, token)
    return caught.value


# --- Abrir ---


@every_device
def test_opens_a_session(session, a, device):
    before = datetime.now(UTC)

    tokens = start(session, a[TECNICO], **device)

    row = row_of(session, tokens)
    assert row.usuario_id == a[TECNICO]
    assert row.tipo_dispositivo == device["tipo_dispositivo"]
    assert row.mantener_sesion is tokens.mantener_sesion
    assert row.mantener_sesion is device.get("mantener_sesion", False)
    assert row.fecha_revocacion is None
    assert abs(row.fecha_creacion - before) < MINUTE
    assert row.fecha_ultima_actividad == row.fecha_creacion
    assert row.fecha_expiracion - row.fecha_creacion == 30 * DAY
    assert tokens.fecha_expiracion == row.fecha_expiracion
    assert is_open(session, tokens)


def test_only_a_pc_can_keep_the_session(session, a):
    with pytest.raises(ValueError, match="solo está disponible en PC"):
        start(session, a[JEFE], tipo_dispositivo=MOVIL, mantener_sesion=True)

    assert session.scalars(select(SesionUsuario)).all() == []


def test_the_database_does_not_store_the_token(session, a):
    tokens = start(session, a[JEFE])

    row = row_of(session, tokens)
    saved = [str(getattr(row, column.key)) for column in SesionUsuario.__table__.c]
    refresh = tokens.refresh_token.get_secret_value()
    secret = jwt.decode(refresh, options={"verify_signature": False})["jti"]
    for value in (refresh, secret, tokens.access_token.get_secret_value()):
        assert value not in saved
        assert value not in repr(tokens)


@pytest.mark.parametrize(
    ("received", "saved"),
    [
        (None, None),
        ("", None),
        ("  \n ", None),
        (" Chrome\r\n\x00 en Windows ", "Chrome en Windows"),
        ("\ud800Móvil", "Móvil"),
        ("x" * 300, "x" * 255),
    ],
)
def test_cleans_the_device_description(session, a, received, saved):
    tokens = start(session, a[JEFE], dispositivo_info=received)

    assert row_of(session, tokens).dispositivo_info == saved


@pytest.mark.parametrize(
    ("received", "saved"),
    [
        ("203.0.113.7", "203.0.113.7"),
        ("2001:db8::1", "2001:db8::1"),
        ("fe80::1%eth0", None),
        ("no es una ip", None),
        ("", None),
        (None, None),
    ],
)
def test_an_invalid_address_does_not_prevent_access(session, a, received, saved):
    tokens = start(session, a[JEFE], ip_creacion=received)

    address = row_of(session, tokens).ip_creacion
    assert (address and str(address)) == saved


# --- Cuenta, cliente y proveedora activos ---

# Qué se desactiva y a quién afecta.
SUSPENSIONS = [
    *(("usuario", rol, rol) for rol in Rol),
    *(("empresa_proveedora", "id", rol) for rol in Rol),
    ("cliente_empresarial", "client", JEFE),
    ("cliente_empresarial", "client", TRABAJADOR),
]


@pytest.mark.parametrize(("table", "key", "rol"), SUSPENSIONS)
def test_suspended_users_cannot_do_anything(session, a, table, key, rol):
    tokens = start(session, a[rol])
    assert is_open(session, tokens)
    set_active(session, table, a[key], False)

    with pytest.raises(AccessDenied):
        start(session, a[rol])
    assert not is_open(session, tokens)
    rejected_renewal(session, tokens.refresh_token)

    # Suspender no cierra la sesión ni invalida su token.
    set_active(session, table, a[key], True)
    assert is_open(session, tokens)
    assert is_open(session, renew_session(session, KEY, tokens.refresh_token))


def test_suspending_a_client_does_not_affect_others(session, a):
    b = create_provider(session, "b", RUC_B)
    others = [start(session, user) for user in (a[TECNICO], b[JEFE], b[ADMIN])]

    set_active(session, "cliente_empresarial", a["client"], False)

    assert all(is_open(session, tokens) for tokens in others)


@pytest.mark.parametrize("rol", Rol)
def test_identifies_the_user_and_the_organization(session, a, rol):
    tokens = start(session, a[rol])

    current = validate_session(session, KEY, tokens.access_token)

    client = a["client"] if rol in (JEFE, TRABAJADOR) else None
    access = current.access
    assert current.sesion == tokens.sesion
    assert (access.usuario_id, access.rol) == (a[rol], rol)
    assert access.empresa_proveedora_id == a["id"]
    assert access.cliente_empresarial_id == client


# --- Tokens de acceso que no sirven ---


def test_rejects_invalid_access_tokens(session, a):
    tokens = start(session, a[JEFE])
    invalid = {
        "inventado": SecretStr("a.b.c"),
        "otra clave": create_access_token(OTHER_KEY, a[JEFE], tokens.sesion),
        "sesión inexistente": create_access_token(KEY, a[JEFE], uuid4()),
        "sesión de otro usuario": create_access_token(KEY, a[ADMIN], tokens.sesion),
        "de renovación": tokens.refresh_token,
    }

    for name, token in invalid.items():
        with pytest.raises(InvalidSession):
            validate_session(session, KEY, token)
        assert row_of(session, tokens).fecha_revocacion is None, name
    assert is_open(session, tokens)


# --- Inactividad y duración máxima ---


@expiring_devices
@pytest.mark.parametrize("operation", ["validar", "renovar"])
def test_expires_after_two_hours_without_activity(session, a, device, operation):
    tokens = start(session, a[JEFE], **device)
    let_time_pass(session, tokens, 2 * HOUR - MINUTE)
    assert is_open(session, tokens)

    let_time_pass(session, tokens, MINUTE)
    if operation == "validar":
        assert not is_open(session, tokens)
    else:
        rejected_renewal(session, tokens.refresh_token)

    assert row_of(session, tokens).motivo_revocacion == "EXPIRADA"
    # Vencer no es un evento de auditoría aprobado.
    assert audit(session) == []


@pytest.mark.parametrize(
    ("keep", "idle", "age", "expired"),
    [
        (False, 2 * HOUR - timedelta(microseconds=1), 2 * HOUR, False),
        (False, 2 * HOUR, 2 * HOUR, True),
        (False, 0 * HOUR, 30 * DAY - timedelta(microseconds=1), False),
        (False, 0 * HOUR, 30 * DAY, True),
        (True, 29 * DAY, 30 * DAY - timedelta(microseconds=1), False),
        (True, 0 * HOUR, 30 * DAY, True),
    ],
)
def test_exact_limits(keep, idle, age, expired):
    now = datetime(2026, 12, 26, 12, tzinfo=UTC)
    row = SesionUsuario(
        mantener_sesion=keep,
        fecha_expiracion=now - age + 30 * DAY,
        fecha_ultima_actividad=now - idle,
    )

    assert sessions._has_expired(row, now) is expired


def test_a_kept_session_only_ends_after_thirty_days(session, a):
    tokens = start(session, a[ADMIN], mantener_sesion=True)
    let_time_pass(session, tokens, 30 * DAY - MINUTE)
    assert is_open(session, tokens)

    let_time_pass(session, tokens, MINUTE)

    assert not is_open(session, tokens)
    assert row_of(session, tokens).motivo_revocacion == "EXPIRADA"


@every_device
def test_renewing_does_not_extend_the_maximum_duration(session, a, device):
    tokens = start(session, a[JEFE], **device)
    for _ in range(29):
        let_time_pass(session, tokens, DAY)
        # Con actividad, para que no venza antes por falta de uso.
        session.execute(
            text("UPDATE sesion_usuario SET fecha_ultima_actividad = now()")
        )
        end = row_of(session, tokens).fecha_expiracion
        tokens = renew_session(session, KEY, tokens.refresh_token)
        assert tokens.fecha_expiracion == row_of(session, tokens).fecha_expiracion == end
        claims = jwt.decode(
            tokens.refresh_token.get_secret_value(), options={"verify_signature": False}
        )
        assert claims["exp"] == int(end.timestamp())

    let_time_pass(session, tokens, DAY)
    session.execute(text("UPDATE sesion_usuario SET fecha_ultima_actividad = now()"))
    rejected_renewal(session, tokens.refresh_token)
    assert row_of(session, tokens).motivo_revocacion == "EXPIRADA"


def test_only_personal_activity_restarts_the_counter(session, a):
    tokens = start(session, a[JEFE])
    let_time_pass(session, tokens, HOUR)
    idle_since = row_of(session, tokens).fecha_ultima_actividad

    validate_session(session, KEY, tokens.access_token, activity=False)
    tokens = renew_session(session, KEY, tokens.refresh_token)
    assert row_of(session, tokens).fecha_ultima_actividad == idle_since

    validate_session(session, KEY, tokens.access_token)
    last_activity = row_of(session, tokens).fecha_ultima_actividad
    assert abs(last_activity - datetime.now(UTC)) < MINUTE


def test_automatic_renewals_do_not_keep_an_unused_session(session, a):
    tokens = start(session, a[JEFE], tipo_dispositivo=MOVIL)
    for _ in range(8):
        tokens = renew_session(session, KEY, tokens.refresh_token)
        let_time_pass(session, tokens, 15 * MINUTE)

    rejected_renewal(session, tokens.refresh_token)


def test_activity_does_not_reopen_an_expired_session(session, a):
    tokens = start(session, a[JEFE])
    let_time_pass(session, tokens, 2 * HOUR)

    for _ in range(2):
        with pytest.raises(InvalidSession):
            validate_session(session, KEY, tokens.access_token, activity=True)


# --- Renovar y reutilizar ---


def test_renewing_replaces_the_token_in_the_same_session(session, a):
    first = start(session, a[JEFE], mantener_sesion=True)
    saved = row_of(session, first).refresh_token_hash

    second = renew_session(session, KEY, first.refresh_token)

    assert (second.sesion, second.mantener_sesion) == (first.sesion, True)
    assert second.refresh_token != first.refresh_token
    assert row_of(session, second).refresh_token_hash != saved
    assert len(session.scalars(select(SesionUsuario)).all()) == 1
    assert is_open(session, second)
    assert renew_session(session, KEY, second.refresh_token)


@pytest.mark.parametrize("renewals", [1, 3])
def test_reusing_a_token_closes_only_that_session(session, a, renewals):
    others = [start(session, a[JEFE], **device) for device in DEVICES.values()]
    others.append(start(session, a[TRABAJADOR]))
    stolen = start(session, a[JEFE])
    tokens = stolen
    for _ in range(renewals):
        tokens = renew_session(session, KEY, tokens.refresh_token)

    rejected_renewal(session, stolen.refresh_token)

    assert row_of(session, stolen).motivo_revocacion == "TOKEN_REUTILIZADO"
    # Tampoco sirven los tokens vigentes de esa sesión.
    assert not is_open(session, tokens)
    rejected_renewal(session, tokens.refresh_token)
    assert all(is_open(session, other) for other in others)
    assert all(renew_session(session, KEY, o.refresh_token) for o in others)


@pytest.mark.parametrize("rol", Rol)
def test_reuse_is_recorded_once(session, a, rol):
    first = start(session, a[rol])
    second = renew_session(session, KEY, first.refresh_token)

    for token in (first, first, second, first):
        rejected_renewal(session, token.refresh_token)

    (entry,) = audit(session)
    assert entry.accion == "TOKEN_REUTILIZADO"
    assert entry.empresa_proveedora_id == a["id"]
    assert entry.usuario_id is None
    assert (entry.entidad, entry.entidad_id) == (
        "sesion_usuario",
        row_of(session, first).id,
    )
    # Nada más: ni tokens, ni hashes, ni el identificador de la sesión.
    assert entry.detalle == {"usuario_afectado_id": a[rol]}


def test_reuse_is_detected_even_if_the_session_expired_or_is_suspended(session, a):
    expired, suspended = (start(session, a[JEFE]) for _ in range(2))
    for tokens in (expired, suspended):
        renew_session(session, KEY, tokens.refresh_token)
    let_time_pass(session, expired, 3 * HOUR)
    set_active(session, "empresa_proveedora", a["id"], False)

    for tokens in (expired, suspended):
        rejected_renewal(session, tokens.refresh_token)
        assert row_of(session, tokens).motivo_revocacion == "TOKEN_REUTILIZADO"
    assert len(audit(session)) == 2


def test_invented_tokens_do_not_close_any_session(session, a):
    tokens = start(session, a[JEFE])
    renewed = renew_session(session, KEY, tokens.refresh_token)
    end, past = tokens.fecha_expiracion, datetime.now(UTC) - MINUTE
    text_ = tokens.refresh_token.get_secret_value()
    invalid = {
        "texto": SecretStr("a.b.c"),
        "vacío": SecretStr(""),
        "firma cortada": SecretStr(text_[:-4]),
        # Conoce la sesión, pero no la clave.
        "otra clave": create_refresh_token(OTHER_KEY, tokens.sesion, end).token,
        "vencido": create_refresh_token(KEY, tokens.sesion, past).token,
        "sesión inexistente": create_refresh_token(KEY, uuid4(), end).token,
        "de acceso": renewed.access_token,
    }

    messages = {
        str(rejected_renewal(session, token)) for token in invalid.values()
    }

    assert messages == {"La sesión no es válida. Inicia sesión de nuevo."}
    assert row_of(session, tokens).fecha_revocacion is None
    assert audit(session) == []
    assert is_open(session, renewed)
    assert renew_session(session, KEY, renewed.refresh_token)


# --- Cerrar ---


def test_closing_a_session_is_immediate_and_leaves_the_others(session, a):
    phone, computer = (start(session, a[JEFE], **d) for d in list(DEVICES.values())[:2])

    assert close_session(session, a[JEFE], phone.sesion, LOGOUT)

    # Su token de acceso no ha vencido, pero ya no sirve.
    assert not is_open(session, phone)
    rejected_renewal(session, phone.refresh_token)
    assert is_open(session, computer)
    assert audit(session) == []


def test_a_closed_session_keeps_its_date_and_reason(session, a):
    tokens = start(session, a[JEFE])
    close_session(session, a[JEFE], tokens.sesion, LOGOUT)
    closed_at = row_of(session, tokens).fecha_revocacion

    assert not close_session(
        session, a[JEFE], tokens.sesion, MotivoRevocacion.ADMINISTRATIVA
    )
    assert not close_all_sessions(
        session, a[JEFE], MotivoRevocacion.CAMBIO_CONTRASENA
    )

    row = row_of(session, tokens)
    assert (row.fecha_revocacion, row.motivo_revocacion) == (closed_at, "LOGOUT")


def test_nobody_can_close_the_session_of_another_user(session, a):
    tokens = start(session, a[JEFE])

    assert not close_session(session, a[ADMIN], tokens.sesion, LOGOUT)
    assert is_open(session, tokens)


def test_closes_all_the_sessions_of_one_user(session, a):
    mine = [start(session, a[JEFE], **device) for device in DEVICES.values()]
    other = start(session, a[TRABAJADOR])

    reason = MotivoRevocacion.CAMBIO_CONTRASENA
    assert close_all_sessions(session, a[JEFE], reason) == 3

    assert {row_of(session, t).motivo_revocacion for t in mine} == {reason}
    assert is_open(session, other)


def test_the_database_accepts_exactly_these_reasons_and_devices():
    checks = {
        c.name: set(re.findall(r"'([A-Z_]+)'", str(c.sqltext)))
        for c in SesionUsuario.__table__.constraints
        if hasattr(c, "sqltext")
    }

    assert checks["ck_sesion_usuario_motivo_revocacion"] == set(MotivoRevocacion)
    assert checks["ck_sesion_usuario_tipo_dispositivo"] == set(TipoDispositivo)


# --- Varias conexiones reales ---


def saved_session(engine, user, **options):
    with Session(engine) as session, session.begin():
        return start(session, user, **options)


def hold(tokens):
    """Ocupa la fila de la sesión sin cambiarla."""
    return lambda s: sessions._locked(s, tokens.sesion)


def renew(tokens):
    return lambda s: renew_session(s, KEY, tokens.refresh_token)


def validate(tokens):
    return lambda s: validate_session(s, KEY, tokens.access_token)


def close(user, tokens):
    return lambda s: close_session(s, user, tokens.sesion, LOGOUT)


def close_all(user):
    return lambda s: close_all_sessions(s, user, MotivoRevocacion.CAMBIO_CONTRASENA)


@pytest.mark.parametrize("copies", [2, 3])
def test_only_one_of_several_simultaneous_renewals_succeeds(
    migrated_engine, saved, copies
):
    tokens, other = (saved_session(migrated_engine, saved[JEFE]) for _ in range(2))

    results = at_the_same_time(
        migrated_engine, hold(tokens), *[renew(tokens)] * copies
    )

    (winner,) = [r for r in results if isinstance(r, SessionTokens)]
    assert [type(r) for r in results].count(InvalidSession) == copies - 1
    with Session(migrated_engine) as session:
        # S2-A: la segunda es una reutilización y cierra la sesión.
        assert row_of(session, tokens).motivo_revocacion == "TOKEN_REUTILIZADO"
        assert len(audit(session)) == 1
        assert not is_open(session, winner)
        assert is_open(session, other)


def test_the_closure_is_saved_before_rejecting(migrated_engine, saved):
    tokens = saved_session(migrated_engine, saved[JEFE])
    renewed = attempt(migrated_engine, "primera", renew(tokens))

    with Session(migrated_engine) as session, Session(migrated_engine) as other:
        rejected_renewal(session, tokens.refresh_token)
        # Otra conexión ya lo ve, aunque quien llamó todavía no haya hecho nada.
        assert row_of(other, tokens).motivo_revocacion == "TOKEN_REUTILIZADO"
        assert len(audit(other)) == 1
        session.rollback()
    with Session(migrated_engine) as session:
        assert len(audit(session)) == 1
        assert not is_open(session, renewed)


def test_an_expired_session_is_saved_as_closed(migrated_engine, saved):
    tokens = saved_session(migrated_engine, saved[JEFE])
    with Session(migrated_engine) as session, session.begin():
        let_time_pass(session, tokens, 2 * HOUR)

    assert isinstance(
        attempt(migrated_engine, "primera", validate(tokens)), InvalidSession
    )

    with Session(migrated_engine) as session:
        assert row_of(session, tokens).motivo_revocacion == "EXPIRADA"


def test_the_closure_and_its_record_are_saved_together(
    migrated_engine, saved, monkeypatch
):
    tokens = saved_session(migrated_engine, saved[JEFE])
    attempt(migrated_engine, "primera", renew(tokens))

    def fail(*args, **kwargs):
        raise RuntimeError("fallo provocado")

    monkeypatch.setattr(sessions, "record_activity", fail)
    with pytest.raises(RuntimeError):
        attempt(migrated_engine, "segunda", renew(tokens))
    monkeypatch.undo()

    # No quedó a medias: el siguiente intento lo detecta y lo anota.
    with Session(migrated_engine) as session:
        assert row_of(session, tokens).fecha_revocacion is None
        assert audit(session) == []
        rejected_renewal(session, tokens.refresh_token)
        assert len(audit(session)) == 1


@pytest.mark.parametrize("operation", [renew, validate])
def test_an_operation_waiting_for_a_closure_is_rejected(
    migrated_engine, saved, operation
):
    tokens = saved_session(migrated_engine, saved[JEFE])
    with Session(migrated_engine) as session:
        before = row_of(session, tokens).fecha_ultima_actividad

    (result,) = at_the_same_time(
        migrated_engine, close(saved[JEFE], tokens), operation(tokens)
    )

    assert isinstance(result, InvalidSession)
    with Session(migrated_engine) as session:
        row = row_of(session, tokens)
        assert (row.motivo_revocacion, row.fecha_ultima_actividad) == ("LOGOUT", before)
        assert audit(session) == []


@pytest.mark.parametrize("case", ["acceso", "renovación", "renovación sustituida"])
def test_a_token_that_expires_while_waiting_is_refused(
    migrated_engine, saved, monkeypatch, case
):
    """Era válido al llegar, pero no cuando le toca el turno."""
    tokens = saved_session(migrated_engine, saved[JEFE])
    lifetime = timedelta(seconds=4)
    action = validate_session if case == "acceso" else renew_session
    if case == "acceso":
        monkeypatch.setattr(tokens_module, "ACCESS_LIFETIME", lifetime)
        token = create_access_token(KEY, saved[JEFE], tokens.sesion)
    else:
        new = create_refresh_token(KEY, tokens.sesion, datetime.now(UTC) + lifetime)
        if case == "renovación":
            with Session(migrated_engine) as session:
                row_of(session, tokens).refresh_token_hash = new.secret_hash
                session.commit()
        token = new.token
    with Session(migrated_engine) as session:
        before = row_of(session, tokens)
        session.expunge(before)

    (result,) = at_the_same_time(
        migrated_engine,
        hold(tokens),
        lambda s: action(s, KEY, token),
        meanwhile=lambda: time.sleep(lifetime.total_seconds()),
    )

    assert isinstance(result, InvalidSession)
    with Session(migrated_engine) as session:
        row = row_of(session, tokens)
        # Igual que un token que llega vencido: no se cierra, no se cambia ni se anota.
        assert row.fecha_revocacion is None
        assert row.refresh_token_hash == before.refresh_token_hash
        assert row.fecha_ultima_actividad == before.fecha_ultima_actividad
        assert audit(session) == []


@pytest.mark.parametrize("closing_first", [True, False])
def test_a_renewal_does_not_survive_a_simultaneous_closure(
    migrated_engine, saved, closing_first
):
    tokens = saved_session(migrated_engine, saved[JEFE])
    actions = [close_all(saved[JEFE]), renew(tokens)]

    results = at_the_same_time(
        migrated_engine, hold(tokens), *(actions if closing_first else actions[::-1])
    )

    with Session(migrated_engine) as session:
        assert row_of(session, tokens).motivo_revocacion == "CAMBIO_CONTRASENA"
        for result in results:
            assert not isinstance(result, SessionTokens) or not is_open(session, result)
        assert audit(session) == []


def test_closing_all_includes_a_session_being_opened(migrated_engine, saved):
    opened = []

    (closed,) = at_the_same_time(
        migrated_engine,
        lambda s: opened.append(start(s, saved[JEFE])),
        close_all(saved[JEFE]),
    )

    assert closed == 1
    with Session(migrated_engine) as session:
        assert not is_open(session, opened[0])


def test_no_session_is_opened_while_the_account_is_deactivated(migrated_engine, saved):
    def deactivate(session):
        close_all_sessions(session, saved[JEFE], MotivoRevocacion.CUENTA_DESACTIVADA)
        set_active(session, "usuario", saved[JEFE], False)

    (result,) = at_the_same_time(
        migrated_engine, deactivate, lambda s: start(s, saved[JEFE])
    )

    assert isinstance(result, AccessDenied)
    with Session(migrated_engine) as session:
        assert session.scalars(select(SesionUsuario)).all() == []


@pytest.mark.parametrize("operation", [renew, validate])
def test_data_already_in_memory_does_not_hide_a_closure(
    migrated_engine, saved, operation
):
    tokens = saved_session(migrated_engine, saved[JEFE])
    with Session(migrated_engine) as session:
        # Hay que conservarla en una variable: SQLAlchemy olvida lo que nadie usa.
        in_memory = row_of(session, tokens)
        attempt(migrated_engine, "cierre", close(saved[JEFE], tokens))
        assert in_memory.fecha_revocacion is None

        with pytest.raises(InvalidSession):
            operation(tokens)(session)


def test_devices_do_not_wait_for_each_other(migrated_engine, saved):
    phone, computer = (saved_session(migrated_engine, saved[JEFE]) for _ in range(2))

    with Session(migrated_engine) as busy:
        hold(phone)(busy)
        with Session(migrated_engine) as session:
            session.execute(text("SET LOCAL lock_timeout = '2s'"))
            assert renew_session(session, KEY, computer.refresh_token)
