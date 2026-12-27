"""Recuperar la contraseña y cambiar el nombre de usuario, con PostgreSQL real."""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from api_tools import (
    MOVIL,
    PC,
    Client,
    Device,
    code,
    deactivate,
    everything,
    records,
    sessions_of,
    update,
    user_of,
)
from integrity_tools import (
    CURRENT,
    NEW,
    USERNAMES,
    WRONG,
    at_the_same_time,
    email,
    wait_until_blocked,
)
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.models import HistorialContrasena, Rol, TokenRecuperacion
from app.services import authentication, recovery, users
from app.services.recovery import InvalidLink
from app.services.reservations import AccountBusy
from scripts import enlace_administrador, inicializar

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
MISSING = 2**63 - 1


@pytest.fixture
def admin(connect):
    return connect(PC, email(ADMIN))


def generate(device, user_id):
    return device.call("POST", f"/users/{user_id}/recovery-link")


def revoke(device, user_id):
    return device.call("POST", f"/users/{user_id}/recovery-link/revoke")


def link_for(device, user_id):
    response = generate(device, user_id)
    assert response.status_code == 201
    return response.json()["token"]


def recover(app, token, password=NEW):
    body = {"token": token, "contrasena_nueva": password.get_secret_value()}
    return Client(app).request("POST", "/auth/recovery", json=body)


def links(db):
    db.rollback()
    query = select(TokenRecuperacion).order_by(TokenRecuperacion.id)
    return db.scalars(query).all()


def age_links(db, elapsed):
    update(
        db,
        "UPDATE token_recuperacion SET fecha_creacion = fecha_creacion - :t,"
        " fecha_expiracion = fecha_expiracion - :t",
        t=elapsed,
    )


# --- Usar el enlace ---


@pytest.mark.parametrize("rol", [TECNICO, JEFE, TRABAJADOR])
def test_a_link_sets_a_new_password_once(app, admin, connect, people, db, rol):
    phone, pc = connect(MOVIL, email(rol)), connect(PC, email(rol))
    update(
        db,
        "UPDATE usuario SET debe_cambiar_contrasena = true WHERE id = :id",
        id=people[rol],
    )
    response = generate(admin, people[rol])
    assert response.status_code == 201
    token = response.json()["token"]
    (link,) = links(db)
    assert link.fecha_expiracion - link.fecha_creacion == timedelta(hours=24)
    # Generarlo no cambia nada todavía.
    assert Device(app, MOVIL).login(email(rol)).status_code == 200

    assert recover(app, token).status_code == 204

    assert phone.me().status_code == pc.me().status_code == 401
    motives = {s.motivo_revocacion for s in sessions_of(db, people[rol])}
    assert motives == {"RECUPERACION_CONTRASENA"}
    assert Device(app, MOVIL).login(email(rol)).status_code == 401
    login = Device(app, MOVIL).login(email(rol), NEW)
    assert login.json()["debe_cambiar_contrasena"] is False
    history = select(HistorialContrasena).filter_by(usuario_id=people[rol])
    assert len(db.scalars(history).all()) == 2
    # Una segunda vez ya no sirve.
    other = SecretStr("Ficticia-Otra-9")
    assert code(recover(app, token, other)) == (400, "ENLACE_INVALIDO")
    assert Device(app, MOVIL).login(email(rol), NEW).status_code == 200


def test_the_link_is_never_stored(app, admin, people, db, caplog):
    token = link_for(admin, people[JEFE])
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
    recover(app, token)
    assert token not in str(everything(db))
    assert token not in caplog.text
    created = records(db)[0]
    assert (created.accion, created.usuario_id, created.entidad_id) == (
        "ENLACE_GENERADO",
        people[ADMIN],
        links(db)[0].id,
    )
    assert created.detalle == {"usuario_afectado_id": people[JEFE]}


def test_an_unusable_link_always_gives_the_same_answer(
    app, admin, people, db, monkeypatch
):
    """Y nunca llega a calcular un hash."""
    monkeypatch.setattr(authentication, "hash_password", lambda _: 1 / 0)
    answers = [recover(app, token) for token in ("", "x", "ñ\0", "a" * 43)]

    token = link_for(admin, people[JEFE])
    for column in ("fecha_uso", "fecha_revocacion"):
        update(db, f"UPDATE token_recuperacion SET {column} = now()")
        answers.append(recover(app, token))
        update(db, f"UPDATE token_recuperacion SET {column} = NULL")
    age_links(db, timedelta(hours=24))
    answers.append(recover(app, token))
    age_links(db, timedelta(hours=-24))
    for table, id in (
        ("usuario", people[JEFE]),
        ("cliente_empresarial", people["client"]),
        ("empresa_proveedora", people["id"]),
    ):
        deactivate(db, table, id)
        answers.append(recover(app, token))
        update(db, f"UPDATE {table} SET estado = true WHERE id = :id", id=id)

    assert len(answers) == 10
    assert {code(answer) for answer in answers} == {(400, "ENLACE_INVALIDO")}
    assert len({answer.content for answer in answers}) == 1
    # Con todo en orden, el mismo enlace sí llega a calcularlo.
    assert recover(app, token).status_code == 500


def test_a_link_lasts_almost_a_day(app, admin, people, db):
    token = link_for(admin, people[JEFE])
    age_links(db, timedelta(hours=23, minutes=59))
    assert recover(app, token).status_code == 204


def test_a_refused_password_does_not_spend_the_link(app, admin, people, db):
    token = link_for(admin, people[JEFE])
    before = everything(db)
    weak = recover(app, token, SecretStr("corta"))
    assert code(weak) == (400, "CONTRASENA_NO_CUMPLE")
    assert code(recover(app, token, CURRENT)) == (400, "CONTRASENA_REPETIDA")
    assert everything(db) == before
    assert recover(app, token).status_code == 204


def test_recovering_does_not_lift_a_lock(app, admin, people, db):
    """T3: hay que esperar a que termine el bloqueo por intentos."""
    for _ in range(5):
        Device(app, MOVIL).login(email(JEFE), WRONG)
    locked_until = user_of(db, people[JEFE]).bloqueado_hasta
    assert locked_until
    assert recover(app, link_for(admin, people[JEFE])).status_code == 204
    assert Device(app, MOVIL).login(email(JEFE), NEW).status_code == 401
    assert user_of(db, people[JEFE]).bloqueado_hasta == locked_until


@pytest.mark.parametrize("temporary", [False, True], ids=["voluntario", "temporal"])
def test_changing_the_password_revokes_the_pending_link(
    app, admin, connect, people, db, temporary
):
    device = connect(MOVIL, email(JEFE))
    token, other = (link_for(admin, people[rol]) for rol in (JEFE, TRABAJADOR))
    update(
        db,
        "UPDATE usuario SET debe_cambiar_contrasena = :t WHERE id = :id",
        t=temporary,
        id=people[JEFE],
    )
    assert device.change_password().status_code == 204

    *_, last = records(db)
    assert (last.accion, last.usuario_id) == ("ENLACE_REVOCADO", people[JEFE])
    assert last.detalle == {
        "usuario_afectado_id": people[JEFE],
        "motivo": "CAMBIO_CONTRASENA",
    }
    assert code(recover(app, token, SecretStr("Ficticia-Otra-9"))) == (
        400,
        "ENLACE_INVALIDO",
    )
    assert Device(app, MOVIL).login(email(JEFE), NEW).status_code == 200
    # El de otra persona sigue sirviendo.
    assert recover(app, other).status_code == 204


def test_the_password_and_the_link_change_together(
    admin, connect, people, db, monkeypatch
):
    """Si no se puede revocar el enlace, tampoco cambia la contraseña."""
    device = connect(MOVIL, email(JEFE))
    link_for(admin, people[JEFE])
    before = everything(db)
    with monkeypatch.context() as patch:
        patch.setattr(recovery, "record_activity", lambda *_, **__: 1 / 0)
        assert device.change_password().status_code == 500
    assert everything(db) == before
    assert device.change_password(WRONG).status_code == 400
    assert everything(db) == before


# --- Generar y revocar ---


def test_a_new_link_replaces_the_previous_one(app, admin, people, db):
    first, second = (link_for(admin, people[JEFE]) for _ in range(2))
    assert code(recover(app, first)) == (400, "ENLACE_INVALIDO")
    assert recover(app, second).status_code == 204
    generated, revoked, _ = records(db)
    assert (revoked.accion, revoked.entidad_id) == (
        "ENLACE_REVOCADO",
        generated.entidad_id,
    )
    assert revoked.detalle["motivo"] == "NUEVO_ENLACE"


def test_a_link_can_be_revoked(app, admin, people, db):
    token = link_for(admin, people[JEFE])
    other = link_for(admin, people[TRABAJADOR])
    assert revoke(admin, people[JEFE]).status_code == 204
    assert code(recover(app, token)) == (400, "ENLACE_INVALIDO")
    *_, last = records(db)
    assert (last.accion, last.usuario_id) == ("ENLACE_REVOCADO", people[ADMIN])
    assert last.detalle == {"usuario_afectado_id": people[JEFE], "motivo": "MANUAL"}
    before = everything(db)
    assert revoke(admin, people[JEFE]).status_code == 204
    assert everything(db) == before
    assert recover(app, other).status_code == 204


def test_three_links_every_fifteen_minutes(app, admin, people, db):
    """También cuentan los revocados y los usados. Cada cuenta, por separado."""
    link_for(admin, people[JEFE])
    revoke(admin, people[JEFE])
    recover(app, link_for(admin, people[JEFE]))
    link_for(admin, people[JEFE])
    before = everything(db)
    assert code(generate(admin, people[JEFE])) == (429, "DEMASIADOS_ENLACES")
    assert everything(db) == before
    assert generate(admin, people[TRABAJADOR]).status_code == 201
    age_links(db, timedelta(minutes=14))
    assert generate(admin, people[JEFE]).status_code == 429
    age_links(db, timedelta(minutes=1))
    assert generate(admin, people[JEFE]).status_code == 201


def test_only_the_administrator_generates_links(connect, admin, people, foreign, db):
    devices = [connect(MOVIL, email(rol)) for rol in (TECNICO, JEFE, TRABAJADOR)]
    before = everything(db)
    for device in devices:
        for rol in Rol:
            for operation in (generate, revoke):
                answer = operation(device, people[rol])
                assert code(answer) == (403, "SIN_AUTORIZACION")
    # Ni el administrador para sí mismo, para otro o para otra proveedora.
    targets = (people[ADMIN], people["second_admin"], *map(foreign.get, Rol))
    for target in targets:
        for operation in (generate, revoke):
            answer = operation(admin, target)
            assert code(answer) == (403, "SIN_AUTORIZACION")
            assert answer.content == operation(admin, MISSING).content
    assert everything(db) == before


def test_an_inactive_account_gets_no_link(admin, people, db):
    deactivate(db, "usuario", people[TECNICO])
    deactivate(db, "cliente_empresarial", people["client"])
    before = everything(db)
    for rol in (TECNICO, JEFE):
        assert code(generate(admin, people[rol])) == (409, "REGISTRO_INACTIVO")
    assert everything(db) == before


# --- Operaciones simultáneas ---


def recover_refused(token):
    def run(session):
        try:
            authentication.recover_password(session, SecretStr(token), NEW)
            session.commit()
        except (InvalidLink, AccountBusy) as error:
            session.rollback()
            return type(error)

    return run


def test_a_link_only_works_once_even_at_the_same_time(
    app, admin, migrated_engine, people, db, patient, separate_processes
):
    token = link_for(admin, people[JEFE])
    first, second = SecretStr("Ficticia-Una-1"), SecretStr("Ficticia-Dos-2")

    def use(session):
        authentication.recover_password(session, SecretStr(token), first)

    def use_again(session):
        try:
            authentication.recover_password(session, SecretStr(token), second)
        except InvalidLink as error:
            session.rollback()
            return type(error)

    (result,) = at_the_same_time(migrated_engine, use, use_again)
    assert result is InvalidLink
    assert Device(app, MOVIL).login(email(JEFE), first).status_code == 200


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("UPDATE token_recuperacion SET fecha_revocacion = now()", InvalidLink),
        ("UPDATE usuario SET estado = false WHERE id = :id", InvalidLink),
        # Su dueño la cambió a la vez: habría que comparar la nueva otra vez.
        ("UPDATE usuario SET contrasena_hash = contrasena_hash || 'x'", AccountBusy),
    ],
    ids=["revocado", "cuenta inactiva", "otra contraseña"],
)
def test_everything_is_checked_again_after_waiting(
    admin, migrated_engine, people, db, separate_processes, change, expected
):
    token = link_for(admin, people[JEFE])

    def hold(session):
        session.execute(
            text("SELECT 1 FROM usuario WHERE id = :id FOR UPDATE"), {"id": people[JEFE]}
        )
        values = {"id": people[JEFE]} if ":id" in change else {}
        session.execute(text(change), values)

    (result,) = at_the_same_time(migrated_engine, hold, recover_refused(token))
    assert result is expected
    assert links(db)[0].fecha_uso is None


def test_two_administrators_leave_a_single_link(
    migrated_engine, people, db, patient, acting
):
    def by(admin):
        return lambda session: users.generate_link(session, admin, people[JEFE])

    def hold(session):
        session.execute(text("SELECT 1 FROM cliente_empresarial FOR UPDATE"))

    at_the_same_time(
        migrated_engine, hold, by(acting[ADMIN]), by(acting["second_admin"])
    )
    assert [link.fecha_revocacion is None for link in links(db)] == [False, True]


# --- Nombre de usuario ---


def rename(device, name, password=CURRENT):
    body = {
        "contrasena_actual": password.get_secret_value(),
        "nombre_usuario": name,
    }
    return device.call("POST", "/auth/username", body)


@pytest.mark.parametrize("rol", [TECNICO, TRABAJADOR])
def test_a_username_can_be_changed(app, connect, people, db, rol):
    device = connect(MOVIL, email(rol))
    assert rename(device, " Nuevo.nombre_1 ").status_code == 204
    # Se aplica enseguida y no cierra la sesión.
    assert device.me().json()["nombre_usuario"] == "Nuevo.nombre_1"
    assert Device(app, MOVIL).login("nuevo.NOMBRE_1").status_code == 200
    assert Device(app, MOVIL).login(USERNAMES[rol]).status_code == 401
    assert records(db) == []


def test_a_technician_can_remove_it_and_add_it_again(connect, people):
    device = connect(MOVIL, email(TECNICO))
    assert rename(device, None).status_code == 204
    assert device.me().json()["nombre_usuario"] is None
    assert rename(device, "tecnico.sol").status_code == 204


def test_a_worker_only_changes_the_one_they_have(connect, people, db):
    device = connect(MOVIL, email(TRABAJADOR))
    assert code(rename(device, None)) == (409, "NOMBRE_USUARIO_NO_PERMITIDO")
    update(
        db,
        "UPDATE usuario SET nombre_usuario = NULL WHERE id = :id",
        id=people[TRABAJADOR],
    )
    assert code(rename(device, "nuevo")) == (409, "NOMBRE_USUARIO_NO_PERMITIDO")
    assert user_of(db, people[TRABAJADOR]).nombre_usuario is None


@pytest.mark.parametrize("rol", [ADMIN, JEFE])
def test_the_other_roles_have_no_username(connect, people, db, rol):
    device = connect(PC, email(rol))
    assert code(rename(device, "nuevo")) == (403, "SIN_AUTORIZACION")
    assert user_of(db, people[rol]).nombre_usuario is None


def test_a_username_needs_the_password_and_must_be_free(connect, people, db):
    device = connect(MOVIL, email(TECNICO))
    before = everything(db)
    for _ in range(6):
        wrong = rename(device, "nuevo", WRONG)
        assert code(wrong) == (400, "CONTRASENA_ACTUAL_INCORRECTA")
    taken = rename(device, USERNAMES[TRABAJADOR].lower())
    assert code(taken) == (409, "NOMBRE_USUARIO_DUPLICADO")
    for name in ("", "ab", "a" * 51, "peña", "a b", "a@b.example"):
        assert code(rename(device, name)) == (422, "DATOS_INVALIDOS"), name
    # No cuenta para el bloqueo por intentos.
    assert everything(db) == before


def test_a_closed_session_does_not_change_the_username(
    connect, migrated_engine, people, db, separate_processes
):
    """La sesión se comprueba otra vez después de los cálculos."""
    device = connect(MOVIL, email(TECNICO))

    # La API no da nombre a su conexión: se busca con "".
    with ThreadPoolExecutor(1) as executor, Session(migrated_engine) as holder:
        holder.execute(
            text("SELECT 1 FROM usuario WHERE id = :id FOR UPDATE"),
            {"id": people[TECNICO]},
        )
        pending = executor.submit(rename, device, "nuevo")
        wait_until_blocked(migrated_engine, "", pending)
        holder.execute(
            text(
                "UPDATE sesion_usuario SET fecha_revocacion = now(),"
                " motivo_revocacion = 'LOGOUT'"
            )
        )
        holder.commit()
        assert code(pending.result(timeout=30)) == (401, "SESION_INVALIDA")
    assert user_of(db, people[TECNICO]).nombre_usuario == USERNAMES[TECNICO]


# --- Script para el administrador (T2) ---


@pytest.fixture
def script(migrated_engine, people, monkeypatch, capsys):
    """Ejecuta la conversación con esas respuestas. Devuelve su código y su salida."""

    def _script(*answers):
        pending = iter(answers)

        def answer(prompt=""):
            value = next(pending)
            if isinstance(value, type):
                raise value
            return value

        monkeypatch.setattr("builtins.input", answer)
        return enlace_administrador.generate(migrated_engine), capsys.readouterr().out

    return _script


def test_the_script_gives_a_link_for_the_administrator(app, script, people, db):
    status, output = script("soporte_test", email(ADMIN).upper(), "si")
    assert status == 0
    (token,) = re.findall(r"^    ([\w-]{43})$", output, re.MULTILINE)
    (record,) = records(db)
    # Nadie del sistema es el responsable.
    assert (record.accion, record.usuario_id) == ("ENLACE_GENERADO", None)
    assert record.empresa_proveedora_id == people["id"]
    assert record.detalle == {"usuario_afectado_id": people[ADMIN]}
    assert recover(app, token).status_code == 204
    assert Device(app, PC).login(email(ADMIN), NEW).status_code == 200


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        (("otra",), "Cancelado"),
        (("soporte_test", KeyboardInterrupt), "Cancelado"),
        (("soporte_test", email(ADMIN), "no"), "Cancelado"),
        (("soporte_test", "mal", "si"), "nombre@dominio"),
        (("soporte_test", email(JEFE), "si"), "No hay un administrador activo"),
        (("soporte_test", "nadie@x.example", "si"), "No hay un administrador activo"),
    ],
)
def test_the_script_creates_nothing_otherwise(script, db, answers, message):
    before = everything(db)
    status, output = script(*answers)
    assert status == 1
    assert message in output and "Token" not in output
    assert everything(db) == before


def test_the_script_respects_the_state_and_the_limit(script, people, db):
    answers = ("soporte_test", email(ADMIN), "si")
    for table, id in (
        ("usuario", people[ADMIN]),
        ("empresa_proveedora", people["id"]),
    ):
        deactivate(db, table, id)
        assert "No hay un administrador activo" in script(*answers)[1]
        update(db, f"UPDATE {table} SET estado = true WHERE id = :id", id=id)
    for _ in range(recovery.MAX_LINKS):
        assert script(*answers)[0] == 0
    status, output = script(*answers)
    assert (status, "Token" in output) == (1, False)
    assert "Ya se generaron 3 enlaces" in output


def test_the_script_shows_nothing_if_it_cannot_save(script, db, monkeypatch):
    def fail(session):
        raise OperationalError("COMMIT", None, Exception("dato-visible"))

    before = everything(db)
    monkeypatch.setattr(Session, "commit", fail)
    status, output = script("soporte_test", email(ADMIN), "si")
    assert status == 1
    assert "No se muestra ningún enlace" in output
    assert "Token" not in output and "dato-visible" not in output
    assert everything(db) == before


def test_an_interruption_while_saving_is_not_reported_as_cancelled(
    script, db, monkeypatch
):
    """PostgreSQL pudo guardarlo antes de la interrupción: aquí, sí lo hizo."""
    real = Session.commit

    def commit(session):
        real(session)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", commit)
        status, output = script("soporte_test", email(ADMIN), "si")
    assert len(links(db)) == 1
    assert status == 1
    assert "No se muestra ningún enlace" in output and "cuenta para el máximo" in output
    assert "Cancelado" not in output and "Token" not in output


def test_the_script_only_runs_in_a_terminal_and_without_arguments(monkeypatch, capsys):
    def forbidden(*_):
        raise AssertionError("No debía conectarse")

    monkeypatch.setattr(inicializar, "create_database_engine", forbidden)
    run = inicializar.run
    monkeypatch.setattr("sys.argv", ["enlace", "secreto-visible"])
    assert run(forbidden, enlace_administrador.NO_ARGUMENTS) == 2
    assert capsys.readouterr().out == f"{enlace_administrador.NO_ARGUMENTS}\n"
    monkeypatch.setattr("sys.argv", ["enlace"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)
    assert run(forbidden, "") == 1
