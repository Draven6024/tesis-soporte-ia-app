"""Lo que deja de ser válido mientras una operación espera.

Una sesión cerrada, un permiso retirado o un correo sustituido no deben servir para
terminar una operación que ya había empezado. Cada espera se provoca con bloqueos reales
de PostgreSQL, sin depender de pausas.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from api_tools import (
    MOVIL,
    PC,
    RUC_1,
    RUC_2,
    Device,
    acting_as,
    add_link,
    code,
    everything,
    in_progress,
    records,
    refused,
    sessions_of,
    update,
    user_of,
)
from incident_tools import CASE_WRITES
from integrity_tools import (
    CURRENT,
    NEW,
    USERNAMES,
    WRONG,
    at_the_same_time,
    email,
    insert,
    wait_until_blocked,
)
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.tokens import AccessToken
from app.models import Rol
from app.services import authentication, changes, recovery, sessions, users
from app.services.permissions import AccessDenied, Permiso, change_role_permission
from app.services.recovery import InvalidLink
from app.services.sessions import InvalidSession

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
MISSING = 2**63 - 1

NEW_RUC = {"numero_ruc": RUC_1, "razon_social": "Uno", "direccion": "Jr. Uno 1"}
PERSON = {"nombres": "Ana", "apellidos": "Paz", "correo": "ana@x.example"}
FIX = {"correo": "bien@x.example", "confirma_identidad": True}

HOLD_PROVIDER = "SELECT 1 FROM empresa_proveedora WHERE id = :id FOR UPDATE"
HOLD_USER = "SELECT 1 FROM usuario WHERE id = :id FOR UPDATE"


@pytest.fixture
def admin(connect):
    return connect(PC, email(ADMIN))


def while_waiting(engine, query, values, call, meanwhile):
    """Hace esperar a una petición, ejecuta meanwhile y después la deja seguir."""
    with ThreadPoolExecutor(1) as executor, Session(engine) as holder:
        holder.execute(text(query), values)
        pending = executor.submit(call)
        # La API no da nombre a su conexión: se busca con "".
        wait_until_blocked(engine, "", pending)
        meanwhile()
        holder.commit()
        return pending.result(timeout=30)


def saved_data(db):
    """Todo, salvo las sesiones, que estas pruebas cierran a propósito."""
    return {k: v for k, v in everything(db).items() if k != "sesion_usuario"}


# --- Sesiones ---

# Cada operación que modifica datos de la proveedora, sobre registros válidos.
WRITES = {
    ("PATCH", "/permissions"): (
        None,
        {"rol": TECNICO, "permiso": "ASIGNACIONES_GESTIONAR", "habilitado": False},
    ),
    ("POST", "/clients"): (
        None,
        {"nombre": "Nuevo", "correo": "a@b.example", "ruc": NEW_RUC},
    ),
    ("PATCH", "/clients/{id}"): ("client", {"nombre": "Otro"}),
    ("POST", "/clients/{id}/deactivate"): ("client", None),
    ("POST", "/clients/{id}/reactivate"): ("client", None),
    ("POST", "/clients/{id}/rucs"): ("client", NEW_RUC),
    ("PATCH", "/rucs/{id}"): (
        "ruc",
        {"numero_ruc": RUC_2, "confirma_correccion": True},
    ),
    ("POST", "/rucs/{id}/deactivate"): ("other_ruc", {"confirma_ultimo_ruc": True}),
    ("POST", "/rucs/{id}/reactivate"): ("ruc", None),
    ("POST", "/rucs/{id}/addresses"): ("ruc", {"direccion": "Jr. Tres 3"}),
    ("PATCH", "/addresses/{id}"): ("address", {"direccion": "Jr. Tres 3"}),
    ("POST", "/addresses/{id}/deactivate"): ("second", None),
    ("POST", "/addresses/{id}/reactivate"): ("second", None),
    ("POST", "/technicians"): (None, PERSON),
    ("POST", "/clients/{id}/managers"): ("client", PERSON),
    ("POST", "/clients/{id}/workers"): ("client", PERSON),
    ("PATCH", "/users/{id}"): (JEFE, {"nombres": "Otra"}),
    ("POST", "/users/{id}/email-correction"): (JEFE, FIX),
    ("POST", "/users/{id}/deactivate"): (JEFE, None),
    ("POST", "/users/{id}/reactivate"): (JEFE, None),
    ("POST", "/users/{id}/recovery-link"): (JEFE, None),
    ("POST", "/users/{id}/recovery-link/revoke"): (JEFE, None),
    ("PUT", "/users/{id}/addresses"): (JEFE, {"adicionales": []}),
}


def request_for(ids, operation):
    method, path = operation
    target, body = WRITES[operation]
    if path.endswith("/workers"):
        body = body | {"direccion_principal_id": ids["address"]}
    if path == "/users/{id}/addresses":
        body = body | {"principal_id": ids["address"]}
    return method, path.replace("{id}", str(ids.get(target))), body


def test_every_operation_that_changes_data_is_tested_here(app):
    """Un endpoint nuevo hace fallar esta prueba hasta que se añada a la lista."""
    found = {
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
        if method != "get" and not path.startswith("/auth/")
    }
    assert found == set(WRITES) | set(CASE_WRITES)
    assert not set(WRITES) & set(CASE_WRITES)


@pytest.mark.parametrize("operation", WRITES, ids=" ".join)
def test_nothing_is_saved_if_the_session_closes_while_waiting(
    admin, connect, staff, db, migrated_engine, operation
):
    """La persona cierra la sesión desde otro dispositivo."""
    other = connect(MOVIL, email(ADMIN))
    add_link(db, staff[JEFE])
    before = saved_data(db)

    def close():
        assert other.call("POST", "/auth/sessions/close-others").status_code == 204

    request = request_for(staff, operation)
    answer = while_waiting(
        migrated_engine,
        HOLD_PROVIDER,
        {"id": staff["id"]},
        lambda: admin.call(*request),
        close,
    )
    assert code(answer) == (401, "SESION_INVALIDA")
    assert saved_data(db) == before
    # La misma operación es válida con una sesión abierta.
    assert other.call(*request).status_code in (200, 201, 204)


@pytest.mark.parametrize(
    "operation",
    [
        ("POST", "/users/{id}/recovery-link"),
        ("POST", "/users/{id}/email-correction"),
        ("POST", "/users/{id}/deactivate"),
        ("POST", "/clients/{id}/deactivate"),
    ],
    ids=" ".join,
)
def test_the_session_is_checked_after_the_last_wait(
    admin, staff, db, migrated_engine, operation
):
    """Se cierra cuando ya se comprobó todo lo demás y falta la persona afectada."""
    before = saved_data(db)

    def close():
        assert admin.call("POST", "/auth/logout").status_code == 204

    answer = while_waiting(
        migrated_engine,
        HOLD_USER,
        {"id": staff[JEFE]},
        lambda: admin.call(*request_for(staff, operation)),
        close,
    )
    assert code(answer) == (401, "SESION_INVALIDA")
    assert saved_data(db) == before


def test_a_session_that_expires_while_waiting_saves_nothing(
    admin, staff, db, migrated_engine
):
    before = saved_data(db)
    answer = while_waiting(
        migrated_engine,
        HOLD_USER,
        {"id": staff[JEFE]},
        lambda: admin.call("POST", f"/users/{staff[JEFE]}/deactivate"),
        lambda: update(
            db,
            "UPDATE sesion_usuario SET fecha_creacion = fecha_creacion - interval '3h',"
            " fecha_ultima_actividad = fecha_ultima_actividad - interval '2h'",
        ),
    )
    assert code(answer) == (401, "SESION_INVALIDA")
    assert saved_data(db) == before


def test_correcting_an_email_stops_what_that_person_was_doing(
    admin, connect, staff, db, migrated_engine
):
    """Lo que cierra las sesiones es otra operación de la API, no una prueba."""
    technician = connect(MOVIL, email(TECNICO))

    def correct():
        path = f"/users/{staff[TECNICO]}/email-correction"
        assert admin.call("POST", path, FIX).status_code == 200

    answer = while_waiting(
        migrated_engine,
        "SELECT 1 FROM cliente_empresarial WHERE id = :id FOR UPDATE",
        {"id": staff["client"]},
        lambda: technician.call("POST", f"/users/{staff[JEFE]}/deactivate"),
        correct,
    )
    assert code(answer) == (401, "SESION_INVALIDA")
    assert user_of(db, staff[JEFE]).estado is True


# --- Vencimientos durante la espera ---


class Clock:
    """Hora real de PostgreSQL, que se puede adelantar.

    Se adelanta cuando la operación ya está esperando. Así el vencimiento ocurre siempre
    en ese momento, sin pausas y sin depender de la velocidad del equipo.
    """

    ahead = timedelta(0)

    def expire_everything(self):
        self.ahead = timedelta(days=31)


@pytest.fixture
def clock(monkeypatch):
    clock, real = Clock(), sessions.current_time
    for module in (sessions, recovery):
        monkeypatch.setattr(
            module, "current_time", lambda session: real(session) + clock.ahead
        )
    return clock


def test_the_time_is_the_real_one_and_not_that_of_the_transaction(db):
    """Dentro de una transacción, now() devolvería siempre la misma hora."""
    first = sessions.current_time(db)
    db.execute(text("SELECT pg_sleep(0.01)"))
    assert sessions.current_time(db) > first


def rename(device, name):
    body = {"contrasena_actual": CURRENT.get_secret_value(), "nombre_usuario": name}
    return device.call("POST", "/auth/username", body)


def test_a_username_is_not_saved_if_the_session_expires_while_waiting(
    app, connect, people, db, migrated_engine, separate_processes, clock
):
    """Espera al final: otra persona está guardando ese mismo nombre."""
    device = connect(MOVIL, email(TECNICO))
    before = everything(db)
    with ThreadPoolExecutor(1) as executor, Session(migrated_engine) as other:
        other.execute(
            text("UPDATE usuario SET nombre_usuario = 'nuevo' WHERE id = :id"),
            {"id": people[TRABAJADOR]},
        )
        pending = executor.submit(rename, device, "nuevo")
        wait_until_blocked(migrated_engine, "", pending)
        clock.expire_everything()
        # El nombre queda libre: solo la sesión impide guardarlo.
        other.rollback()
        assert code(pending.result(timeout=30)) == (401, "SESION_INVALIDA")
    assert everything(db) == before
    clock.ahead = timedelta(0)
    assert rename(device, "nuevo").status_code == 204


def close_one(session, actor, other, _token):
    sessions.close_own_session(session, actor, other.sesion)


def close_others(session, actor, _other, _token):
    sessions.close_other_sessions(session, actor)


def change_password(session, actor, _other, _token):
    authentication.change_password(
        session, actor.access.usuario_id, actual=CURRENT, nueva=NEW, current=actor
    )
    session.commit()


def recover_password(session, _actor, _other, token):
    authentication.recover_password(session, token, NEW)
    session.commit()


ROWS = "SELECT 1 FROM {} FOR UPDATE"
# Como al crear un índice: se puede leer y reservar filas, pero no escribir.
TABLE = "LOCK TABLE {} IN SHARE MODE"
HOLDS = {
    close_one: [(ROWS, "usuario"), (ROWS, "sesion_usuario"), (TABLE, "sesion_usuario")],
    close_others: [
        (ROWS, "usuario"),
        (ROWS, "sesion_usuario"),
        (TABLE, "sesion_usuario"),
    ],
    change_password: [
        (ROWS, "usuario"),
        (ROWS, "sesion_usuario"),
        (ROWS, "token_recuperacion"),
        (ROWS, "historial_contrasena"),
        (TABLE, "usuario"),
        (TABLE, "sesion_usuario"),
        (TABLE, "token_recuperacion"),
        (TABLE, "historial_contrasena"),
        (TABLE, "registro_actividad"),
    ],
    recover_password: [
        (ROWS, "usuario"),
        (ROWS, "sesion_usuario"),
        (ROWS, "token_recuperacion"),
        (ROWS, "historial_contrasena"),
        (TABLE, "usuario"),
        (TABLE, "sesion_usuario"),
        (TABLE, "token_recuperacion"),
        (TABLE, "historial_contrasena"),
    ],
}


@pytest.fixture
def jefe(admin, people, db, migrated_engine):
    """Dos sesiones, un enlace y contraseñas antiguas que habrá que borrar."""
    actor, other = (acting_as(migrated_engine, people[JEFE]) for _ in range(2))
    path = f"/users/{people[JEFE]}/recovery-link"
    token = SecretStr(admin.call("POST", path).json()["token"])
    # Los hashes de otra persona valen: ninguna de esas contraseñas es la nueva.
    used = user_of(db, people[TRABAJADOR]).contrasena_hash
    for _ in range(4):
        insert(
            db.connection(),
            "historial_contrasena",
            usuario_id=people[JEFE],
            contrasena_hash=used,
        )
    db.commit()
    return actor, other, token


CASES = [
    pytest.param(
        operation,
        hold.format(table),
        expired,
        id=f"{operation.__name__}-{hold.split()[0]}-{table}-{expired}",
    )
    for operation, holds in HOLDS.items()
    for hold, table in holds
    # Un enlace no tiene token de acceso.
    for expired in (("plazo",) if operation is recover_password else ("plazo", "token"))
]


@pytest.mark.parametrize(("operation", "hold", "expired"), CASES)
def test_nothing_changes_if_it_expires_during_any_wait(
    jefe,
    db,
    migrated_engine,
    separate_processes,
    clock,
    monkeypatch,
    operation,
    hold,
    expired,
):
    before = everything(db)

    def attempt(session):
        try:
            operation(session, *jefe)
        except (InvalidSession, InvalidLink) as error:
            session.rollback()
            return type(error)

    def expire():
        if expired == "plazo":
            clock.expire_everything()
        else:
            monkeypatch.setattr(AccessToken, "has_expired", lambda _: True)

    (result,) = at_the_same_time(
        migrated_engine,
        lambda session: session.execute(text(hold)),
        attempt,
        meanwhile=expire,
    )
    assert result is (InvalidLink if operation is recover_password else InvalidSession)
    assert everything(db) == before


@pytest.mark.parametrize("operation", HOLDS, ids=lambda value: value.__name__)
def test_the_same_operations_succeed_if_nothing_expires(
    jefe, people, db, migrated_engine, separate_processes, clock, operation
):
    """Solo el vencimiento impide las anteriores: esperar no basta."""
    before = everything(db)
    at_the_same_time(
        migrated_engine,
        lambda session: session.execute(text(TABLE.format("sesion_usuario"))),
        lambda session: operation(session, *jefe),
    )
    after = everything(db)
    assert after["sesion_usuario"] != before["sesion_usuario"]
    changes_password = operation in (change_password, recover_password)
    assert (after["usuario"] != before["usuario"]) is changes_password
    if changes_password:
        db.rollback()
        history = "SELECT count(*) FROM historial_contrasena WHERE usuario_id = :id"
        assert db.scalar(text(history), {"id": people[JEFE]}) == 4


# --- Permisos ---


def remove(admin, permiso, rol=TECNICO):
    return lambda session: change_role_permission(
        session, admin.access.usuario_id, rol=rol, permiso=permiso, habilitado=False
    )


NEEDED = [
    (TECNICO, Permiso.TRABAJADORES_CAMBIAR_ESTADO),
    # Sin este, los demás permisos del técnico no tienen efecto.
    (TECNICO, Permiso.CLIENTES_CONSULTAR),
    (JEFE, Permiso.TRABAJADORES_CAMBIAR_ESTADO),
]


@pytest.mark.parametrize(("rol", "permiso"), NEEDED)
def test_a_permission_being_removed_cannot_be_used(
    migrated_engine, staff, db, patient, acting, rol, permiso
):
    """El cambio todavía no se ha confirmado: hay que esperar a conocerlo."""
    actor = acting_as(migrated_engine, staff[rol])
    (result,) = at_the_same_time(
        migrated_engine,
        remove(acting[ADMIN], permiso, rol),
        refused(lambda s: users.deactivate_user(s, actor, staff[TRABAJADOR])),
    )
    assert result is AccessDenied
    assert user_of(db, staff[TRABAJADOR]).estado is True


@pytest.mark.parametrize(("rol", "permiso"), NEEDED)
def test_a_permission_in_use_is_removed_afterwards(
    migrated_engine, staff, db, patient, acting, rol, permiso
):
    """Quien lo retira espera. Nadie puede usarlo una vez confirmado el cambio."""
    actor = acting_as(migrated_engine, staff[rol])

    def removal(session):
        remove(acting[ADMIN], permiso, rol)(session)
        session.commit()

    at_the_same_time(
        migrated_engine,
        lambda s: s.execute(text(HOLD_USER), {"id": staff[TRABAJADOR]}),
        lambda s: users.deactivate_user(s, actor, staff[TRABAJADOR]),
        removal,
    )
    actions = [record.accion for record in records(db)]
    assert actions == ["CUENTA_DESACTIVADA", "PERMISO_MODIFICADO"]
    with Session(migrated_engine) as session:
        attempt = refused(lambda s: users.deactivate_user(s, actor, staff[TRABAJADOR]))
        assert attempt(session) is AccessDenied


# --- Lo que está fuera del alcance ---

BUSY = [
    "empresa_proveedora",
    "cliente_empresarial",
    "ruc",
    "direccion_ruc",
    "usuario",
]


@pytest.fixture
def beyond(staff, foreign, migrated_engine):
    """Para cada rol, lo que existe pero no puede gestionar, por tipo de registro."""
    with migrated_engine.begin() as connection:
        colleagues = {
            JEFE: insert(
                connection,
                "usuario",
                rol=JEFE,
                correo="otro.jefe@x.example",
                cliente_empresarial_id=staff["client"],
            ),
            TECNICO: insert(
                connection,
                "usuario",
                rol=TECNICO,
                correo="otro.tecnico@x.example",
                empresa_proveedora_id=staff["id"],
            ),
        }
    foreign_records = {
        "clients": [foreign["client"]],
        "rucs": [foreign["ruc"]],
        "addresses": [foreign["address"]],
        "users": [foreign[rol] for rol in Rol] + [staff[ADMIN], staff["second_admin"]],
    }
    others = {
        ADMIN: {},
        TECNICO: {"users": [staff[TECNICO], colleagues[TECNICO]]},
        JEFE: {
            "clients": [staff["other_client"]],
            "rucs": [staff["other_ruc"]],
            "addresses": [staff["other_address"]],
            "users": [staff[JEFE], colleagues[JEFE], staff[TECNICO]],
        },
    }
    return {
        rol: {
            kind: ids + others[rol].get(kind, [])
            for kind, ids in foreign_records.items()
        }
        for rol in others
    }


@pytest.mark.parametrize("rol", [ADMIN, TECNICO, JEFE])
def test_what_is_out_of_reach_looks_missing_even_if_it_is_busy(
    connect, staff, beyond, db, migrated_engine, monkeypatch, rol
):
    """Con todas las filas ocupadas, ninguna operación llega a esperar."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.3)
    device = connect(PC, email(rol))
    before = everything(db)
    db.rollback()
    with Session(migrated_engine) as holder:
        for table in BUSY:
            holder.execute(text(f"SELECT 1 FROM {table} FOR UPDATE"))
        for method, path in WRITES:
            if "{id}" not in path:
                continue
            _, _, body = request_for(staff, (method, path))
            url = path.replace("{id}", "{}").format
            missing = device.call(method, url(MISSING), body)
            assert code(missing) == (403, "SIN_AUTORIZACION")
            for id in beyond[rol][path.split("/")[1]]:
                answer = device.call(method, url(id), body)
                assert answer.status_code == 403, (method, path, id)
                assert answer.content == missing.content
                assert set(answer.headers) == set(missing.headers)
    assert everything(db) == before


@pytest.mark.parametrize("busy", ["cuenta", "proveedora"])
def test_a_busy_foreign_account_looks_like_a_missing_one(
    admin, staff, foreign, migrated_engine, monkeypatch, busy
):
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.3)
    query, id = {
        "cuenta": (HOLD_USER, foreign[TECNICO]),
        "proveedora": (HOLD_PROVIDER, staff["id"]),
    }[busy]
    with Session(migrated_engine) as holder:
        holder.execute(text(query), {"id": id})
        for operation in WRITES:
            if not operation[1].startswith("/users/"):
                continue
            method, path, body = request_for(staff | {JEFE: "ID"}, operation)
            theirs, missing = (
                admin.call(method, path.replace("ID", str(target)), body)
                for target in (foreign[TECNICO], MISSING)
            )
            assert code(theirs) == (403, "SIN_AUTORIZACION"), path
            assert theirs.content == missing.content


# --- Correo y nombre de usuario ---


@pytest.mark.parametrize("password", [CURRENT, WRONG], ids=["correcta", "incorrecta"])
def test_an_email_corrected_during_the_login_no_longer_works(
    app, admin, people, db, monkeypatch, password
):
    """Se corrige después de encontrar la cuenta y antes de reservarla."""
    real = authentication.verify_password

    def correct_first(*args):
        path = f"/users/{people[JEFE]}/email-correction"
        assert admin.call("POST", path, FIX).status_code == 200
        return real(*args)

    with monkeypatch.context() as patch:
        patch.setattr(authentication, "verify_password", correct_first)
        answer = Device(app, MOVIL).login(email(JEFE), password)

    assert code(answer) == (401, "CREDENCIALES_INVALIDAS")
    assert sessions_of(db, people[JEFE]) == []
    # Tampoco cuenta como intento fallido de esa cuenta.
    assert user_of(db, people[JEFE]).intentos_fallidos == 0
    assert Device(app, MOVIL).login(FIX["correo"]).status_code == 200


def test_a_login_waiting_for_the_correction_is_refused(
    app, migrated_engine, people, db, patient, separate_processes, acting
):
    with (
        ThreadPoolExecutor(1) as executor,
        Session(migrated_engine) as correction,
    ):
        in_progress(
            correction,
            lambda s: users.correct_email(
                s, acting[ADMIN], people[JEFE], FIX["correo"], confirma_identidad=True
            ),
        )
        pending = executor.submit(Device(app, MOVIL).login, email(JEFE))
        wait_until_blocked(migrated_engine, "", pending)
        correction.commit()
        assert code(pending.result(timeout=30)) == (401, "CREDENCIALES_INVALIDAS")
    assert sessions_of(db, people[JEFE]) == []


def test_a_username_given_to_someone_else_does_not_open_the_old_account(
    app, people, db, monkeypatch
):
    real = authentication.verify_password

    def swap(*args):
        change = "UPDATE usuario SET nombre_usuario = :name WHERE id = :id"
        update(db, change, name="otro.nombre", id=people[TECNICO])
        update(db, change, name=USERNAMES[TECNICO], id=people[TRABAJADOR])
        return real(*args)

    with monkeypatch.context() as patch:
        patch.setattr(authentication, "verify_password", swap)
        answer = Device(app, MOVIL).login(USERNAMES[TECNICO])
    assert code(answer) == (401, "CREDENCIALES_INVALIDAS")
    assert sessions_of(db, people[TECNICO]) == sessions_of(db, people[TRABAJADOR]) == []


# --- Enlace pendiente al cambiar la contraseña ---


def test_a_link_waiting_for_a_password_change_is_refused(
    app, admin, migrated_engine, people, db, patient, separate_processes
):
    """La contraseña recién elegida no se puede sustituir con el enlace anterior."""
    path = f"/users/{people[JEFE]}/recovery-link"
    token = admin.call("POST", path).json()["token"]

    def recover(session):
        try:
            authentication.recover_password(session, SecretStr(token), WRONG)
        except InvalidLink as error:
            session.rollback()
            return type(error)

    (result,) = at_the_same_time(
        migrated_engine,
        lambda s: authentication.change_password(
            s, people[JEFE], actual=CURRENT, nueva=NEW
        ),
        recover,
    )
    assert result is InvalidLink
    assert Device(app, MOVIL).login(email(JEFE), NEW).status_code == 200
