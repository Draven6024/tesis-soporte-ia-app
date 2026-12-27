"""Desactivar y reactivar clientes, RUC, direcciones y cuentas (secciones 5.4 y 5.6)."""

import pytest
from api_tools import (
    MOVIL,
    PC,
    Device,
    add_link,
    allow_only,
    assigned,
    code,
    deactivate,
    everything,
    in_progress,
    records,
    refused,
    sessions_of,
    update,
    user_of,
)
from integrity_tools import at_the_same_time, email, insert
from sqlalchemy import select, text

from app.models import Rol, Ruc, TokenRecuperacion, Usuario
from app.services import changes, organizations, users
from app.services.permissions import AccessDenied, Permiso

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
MISSING = 2**63 - 1


@pytest.fixture
def admin(connect):
    return connect(PC, email(ADMIN))


@pytest.fixture
def places(staff, migrated_engine):
    """staff, con un segundo RUC del mismo cliente y su dirección."""
    with migrated_engine.begin() as connection:
        ruc = insert(
            connection,
            "ruc",
            empresa_proveedora_id=staff["id"],
            cliente_empresarial_id=staff["client"],
            numero_ruc="20444444444",
        )
        address = insert(connection, "direccion_ruc", ruc_id=ruc)
    return staff | {"ruc_2": ruc, "address_2": address}


def turn_off(device, kind, id, body=None):
    return device.call("POST", f"/{kind}/{id}/deactivate", body)


def turn_on(device, kind, id, body=None):
    return device.call("POST", f"/{kind}/{id}/reactivate", body)


def actions(db):
    return [(r.accion, r.entidad, r.entidad_id) for r in records(db)]


def assign(device, user_id, principal, *others):
    body = {"principal_id": principal, "adicionales": others}
    path = f"/users/{user_id}/addresses"
    assert device.call("PUT", path, body).status_code == 200


def active_addresses(device, ruc):
    found = device.call("GET", f"/rucs/{ruc}/addresses?activo=true").json()
    return [a["id"] for a in found["elementos"]]


# --- Clientes ---


def test_suspending_a_client_closes_every_access(app, admin, connect, places, db):
    manager, worker = connect(PC, email(JEFE)), connect(MOVIL, email(TRABAJADOR))
    technician = connect(MOVIL, email(TECNICO))
    links = {rol: add_link(db, places[rol]) for rol in (JEFE, TRABAJADOR, TECNICO)}
    update(db, "UPDATE usuario SET estado = false WHERE id = :id", id=places[JEFE])
    before = everything(db)

    answer = turn_off(admin, "clients", places["client"])

    assert (answer.status_code, answer.json()["activo"]) == (200, False)
    assert manager.me().status_code == worker.me().status_code == 401
    assert technician.me().status_code == 200
    for rol in (JEFE, TRABAJADOR):
        (row,) = sessions_of(db, places[rol])
        assert row.motivo_revocacion == "ADMINISTRATIVA"
        assert db.get_one(TokenRecuperacion, links[rol]).fecha_revocacion
    assert db.get_one(TokenRecuperacion, links[TECNICO]).fecha_revocacion is None
    # Las cuentas, los RUC, las direcciones y las asignaciones no cambian.
    after = everything(db)
    for table in ("usuario", "ruc", "direccion_ruc", "usuario_direccion"):
        assert after[table] == before[table]
    *revoked, suspended = records(db)
    assert [r.detalle["motivo"] for r in revoked] == ["CLIENTE_DESACTIVADO"] * 2
    assert (suspended.accion, suspended.entidad_id, suspended.usuario_id) == (
        "CLIENTE_DESACTIVADO",
        places["client"],
        places[ADMIN],
    )
    assert Device(app, MOVIL).login(email(TRABAJADOR)).status_code == 401

    # Al reactivarlo, las sesiones no vuelven: hay que iniciar otra.
    assert turn_on(admin, "clients", places["client"]).json()["activo"] is True
    assert worker.me().status_code == 401
    assert worker.refresh().status_code == 401
    assert Device(app, MOVIL).login(email(TRABAJADOR)).status_code == 200
    # La cuenta que ya estaba inactiva sigue inactiva.
    assert Device(app, PC).login(email(JEFE)).status_code == 401
    assert actions(db)[-1][::2] == ("CLIENTE_REACTIVADO", places["client"])


def test_an_inactive_client_only_admits_its_reactivation(admin, places, db):
    deactivate(db, "ruc", places["ruc_2"])
    deactivate(db, "usuario", places[JEFE])
    deactivate(db, "cliente_empresarial", places["client"])
    before = everything(db)
    for answer in (
        turn_off(admin, "rucs", places["ruc"]),
        turn_on(admin, "rucs", places["ruc_2"]),
        turn_off(admin, "addresses", places["second"]),
        turn_off(admin, "users", places[TRABAJADOR]),
        turn_on(admin, "users", places[JEFE]),
    ):
        assert code(answer) == (409, "REGISTRO_INACTIVO")
    assert everything(db) == before
    assert turn_on(admin, "clients", places["client"]).status_code == 200


# --- RUC ---


def test_a_ruc_with_active_main_addresses_cannot_be_deactivated(admin, places, db):
    assign(admin, places[JEFE], places["second"])
    before = everything(db)
    answer = turn_off(admin, "rucs", places["ruc"], {"confirma_ultimo_ruc": True})
    assert code(answer) == (409, "USUARIOS_AFECTADOS")
    people = answer.json()["usuarios"]
    assert {(p["id"], p["rol"]) for p in people} == {
        (places[JEFE], "JEFE_MYPE"),
        (places[TRABAJADOR], "TRABAJADOR"),
    }
    assert set(people[0]) == {"id", "rol", "nombres", "apellidos"}
    assert everything(db) == before

    # Uno se reasigna y el otro se desactiva: ya se puede.
    assign(admin, places[TRABAJADOR], places["address_2"], places["address"])
    assert turn_off(admin, "users", places[JEFE]).status_code == 200
    assert turn_off(admin, "rucs", places["ruc"]).status_code == 200


def test_a_ruc_and_its_addresses_recover_their_state(admin, places, db):
    """Vuelven solo las direcciones que estaban activas, con sus asignaciones."""
    assign(admin, places[TRABAJADOR], places["address_2"], places["address"])
    assert turn_off(admin, "addresses", places["second"]).status_code == 200
    before = everything(db)

    assert turn_off(admin, "rucs", places["ruc"]).json()["activo"] is False
    assert active_addresses(admin, places["ruc"]) == []
    # Solo se puede reactivar el RUC: sus direcciones son de solo lectura.
    for answer in (
        turn_on(admin, "addresses", places["second"]),
        turn_off(admin, "addresses", places["address"]),
    ):
        assert code(answer) == (409, "REGISTRO_INACTIVO")

    assert turn_on(admin, "rucs", places["ruc"]).json()["activo"] is True
    assert active_addresses(admin, places["ruc"]) == [places["address"]]
    assert assigned(admin, places[TRABAJADOR]) == [
        (places["address_2"], True),
        (places["address"], False),
    ]
    after = everything(db)
    for table in ("ruc", "direccion_ruc", "usuario_direccion"):
        assert after[table] == before[table]
    assert actions(db) == [
        ("DIRECCION_DESACTIVADA", "direccion_ruc", places["second"]),
        ("RUC_DESACTIVADO", "ruc", places["ruc"]),
        ("RUC_REACTIVADO", "ruc", places["ruc"]),
    ]


@pytest.mark.parametrize("sent", [None, {}, {"confirma_ultimo_ruc": False}])
def test_the_last_ruc_needs_a_confirmation(app, admin, connect, places, db, sent):
    deactivate(db, "usuario", places[TRABAJADOR])
    manager = connect(PC, email(JEFE))
    assert turn_off(admin, "rucs", places["ruc_2"]).status_code == 200
    before = everything(db)
    answer = turn_off(admin, "rucs", places["ruc"], sent)
    assert code(answer) == (409, "ULTIMO_RUC_SIN_CONFIRMAR")
    text_value = {"confirma_ultimo_ruc": "true"}
    assert turn_off(admin, "rucs", places["ruc"], text_value).status_code == 422
    assert everything(db) == before

    confirmed = turn_off(admin, "rucs", places["ruc"], {"confirma_ultimo_ruc": True})
    assert confirmed.status_code == 200
    # Ni el cliente ni sus cuentas se desactivan.
    client = admin.call("GET", f"/clients/{places['client']}").json()
    assert client["activo"] is True
    assert manager.me().status_code == 200


# --- Direcciones ---


def test_an_address_in_use_or_the_last_one_cannot_be_deactivated(admin, places, db):
    before = everything(db)
    in_use = turn_off(admin, "addresses", places["address"])
    assert code(in_use) == (409, "USUARIOS_AFECTADOS")
    assert [p["id"] for p in in_use.json()["usuarios"]] == [places[TRABAJADOR]]
    last = turn_off(admin, "addresses", places["address_2"])
    assert code(last) == (409, "ULTIMA_DIRECCION")
    assert everything(db) == before


def test_an_additional_or_unused_address_can_be_deactivated(admin, places, db):
    assign(admin, places[TRABAJADOR], places["address"], places["second"])
    kept = everything(db)["usuario_direccion"]

    answer = turn_off(admin, "addresses", places["second"])
    assert (answer.status_code, answer.json()["activo"]) == (200, False)
    assert everything(db)["usuario_direccion"] == kept
    assert turn_on(admin, "addresses", places["second"]).json()["activo"] is True
    assert actions(db) == [
        ("DIRECCION_DESACTIVADA", "direccion_ruc", places["second"]),
        ("DIRECCION_REACTIVADA", "direccion_ruc", places["second"]),
    ]


def test_the_main_address_of_inactive_users_can_be_deactivated(admin, places):
    assert turn_off(admin, "users", places[TRABAJADOR]).status_code == 200
    assert turn_off(admin, "addresses", places["address"]).status_code == 200


def test_an_inactive_address_does_not_count_as_another_one(admin, places, db):
    turn_off(admin, "users", places[TRABAJADOR])
    assert turn_off(admin, "addresses", places["second"]).status_code == 200
    answer = turn_off(admin, "addresses", places["address"])
    assert code(answer) == (409, "ULTIMA_DIRECCION")


# --- Cuentas ---


@pytest.mark.parametrize("rol", [TECNICO, JEFE, TRABAJADOR])
def test_deactivating_an_account_closes_its_access(app, admin, connect, places, db, rol):
    phone, pc = connect(MOVIL, email(rol)), connect(PC, email(rol))
    link = add_link(db, places[rol])
    before = everything(db)

    answer = turn_off(admin, "users", places[rol])

    assert (answer.status_code, answer.json()["activo"]) == (200, False)
    assert phone.me().status_code == pc.me().status_code == 401
    motives = {s.motivo_revocacion for s in sessions_of(db, places[rol])}
    assert motives == {"CUENTA_DESACTIVADA"}
    assert db.get_one(TokenRecuperacion, link).fecha_revocacion
    assert Device(app, MOVIL).login(email(rol)).status_code == 401
    assert everything(db)["usuario_direccion"] == before["usuario_direccion"]

    assert turn_on(admin, "users", places[rol]).json()["activo"] is True
    assert phone.me().status_code == phone.refresh().status_code == 401
    assert Device(app, MOVIL).login(email(rol)).status_code == 200
    assert actions(db) == [
        ("ENLACE_REVOCADO", "token_recuperacion", link),
        ("CUENTA_DESACTIVADA", "usuario", places[rol]),
        ("CUENTA_REACTIVADA", "usuario", places[rol]),
    ]


def test_a_worker_needs_a_main_address_to_come_back(admin, places, db):
    worker = places[TRABAJADOR]
    assign(admin, worker, places["address"], places["address_2"])
    assert turn_off(admin, "users", worker).status_code == 200
    assert turn_off(admin, "rucs", places["ruc"]).status_code == 200
    before = everything(db)

    assert code(turn_on(admin, "users", worker)) == (
        409,
        "DIRECCION_PRINCIPAL_OBLIGATORIA",
    )
    for address in (places["address"], places["other_address"], MISSING):
        answer = turn_on(admin, "users", worker, {"direccion_principal_id": address})
        assert answer.status_code == 409
    assert everything(db) == before

    # Con otra activa de su cliente, que además era una adicional.
    body = {"direccion_principal_id": places["address_2"]}
    assert turn_on(admin, "users", worker, body).json()["activo"] is True
    assert assigned(admin, worker) == [(places["address_2"], True)]
    assert db.get_one(Ruc, places["ruc"]).estado is False


def test_reactivating_keeps_the_additional_addresses(admin, places):
    worker = places[TRABAJADOR]
    assign(admin, worker, places["address"], places["address_2"])
    turn_off(admin, "users", worker)
    body = {"direccion_principal_id": places["second"]}
    assert turn_on(admin, "users", worker, body).status_code == 200
    assert assigned(admin, worker) == [
        (places["second"], True),
        (places["address_2"], False),
    ]


def test_an_active_worker_is_not_reassigned_by_reactivating(admin, places, db):
    """Si no, bastaría ese permiso para cambiar sus direcciones."""
    before = everything(db)
    body = {"direccion_principal_id": places["second"]}
    assert turn_on(admin, "users", places[TRABAJADOR], body).status_code == 200
    assert everything(db) == before


# --- Reglas comunes ---


def test_repeating_an_operation_records_nothing(admin, places, db):
    before = everything(db)
    for kind, id in (
        ("clients", places["client"]),
        ("rucs", places["ruc"]),
        ("addresses", places["address"]),
        ("users", places[JEFE]),
    ):
        assert turn_on(admin, kind, id).status_code == 200
    assert everything(db) == before

    turn_off(admin, "users", places[JEFE])
    turn_off(admin, "addresses", places["second"])
    turn_off(admin, "rucs", places["ruc_2"])
    turn_off(admin, "clients", places["other_client"])
    before = everything(db)
    assert len(records(db)) == 4
    turn_off(admin, "users", places[JEFE])
    turn_off(admin, "addresses", places["second"])
    turn_off(admin, "rucs", places["ruc_2"])
    turn_off(admin, "clients", places["other_client"])
    assert everything(db) == before


def test_without_its_record_nothing_changes(admin, places, db, monkeypatch):
    monkeypatch.setattr(changes, "record_activity", lambda *_, **__: 1 / 0)
    before = everything(db)
    for kind, id in (
        ("clients", places["client"]),
        ("rucs", places["ruc_2"]),
        ("addresses", places["second"]),
        ("users", places[JEFE]),
    ):
        assert code(turn_off(admin, kind, id)) == (500, "ERROR_INTERNO")
    assert everything(db) == before


def every_target(ids):
    return [
        ("clients", ids["client"]),
        ("rucs", ids["ruc"]),
        ("addresses", ids["address"]),
        *(("users", ids[rol]) for rol in Rol),
    ]


def test_nothing_from_another_provider_can_be_changed(admin, foreign, db):
    before = everything(db)
    for kind, id in every_target(foreign):
        for operation in (turn_off, turn_on):
            answer = operation(admin, kind, id)
            assert code(answer) == (403, "SIN_AUTORIZACION")
            assert answer.content == operation(admin, kind, MISSING).content
    assert everything(db) == before


def test_each_role_only_changes_what_corresponds(connect, places, db):
    allowed = {
        ADMIN: {places[TECNICO], places[JEFE], places[TRABAJADOR]},
        TECNICO: {places[JEFE], places[TRABAJADOR]},
        JEFE: {places[TRABAJADOR]},
        TRABAJADOR: set(),
    }
    devices = {rol: connect(MOVIL, email(rol)) for rol in Rol}
    before = everything(db)
    for rol, device in devices.items():
        for kind, id in every_target(places):
            if rol in (ADMIN, TECNICO) and kind != "users":
                continue
            if kind == "users" and id in allowed[rol]:
                continue
            for operation in (turn_off, turn_on):
                answer = code(operation(device, kind, id))
                assert answer == (403, "SIN_AUTORIZACION"), (rol, kind)
    assert everything(db) == before
    worker = places[TRABAJADOR]
    assert turn_off(devices[JEFE], "users", worker).status_code == 200
    assert turn_on(devices[JEFE], "users", worker).status_code == 200


def test_each_state_change_needs_its_own_permission(connect, places, db):
    device = connect(MOVIL, email(TECNICO))
    needed = {
        Permiso.RUC_CAMBIAR_ESTADO: ("rucs", places["ruc_2"]),
        Permiso.DIRECCIONES_CAMBIAR_ESTADO: ("addresses", places["second"]),
        Permiso.JEFES_CAMBIAR_ESTADO: ("users", places[JEFE]),
        Permiso.TRABAJADORES_CAMBIAR_ESTADO: ("users", places[TRABAJADOR]),
        Permiso.CLIENTES_CAMBIAR_ESTADO: ("clients", places["client"]),
    }
    for permiso, target in needed.items():
        allow_only(db, *(p for p in Permiso if p != permiso))
        for operation in (turn_off, turn_on):
            assert code(operation(device, *target)) == (403, "SIN_AUTORIZACION")
        allow_only(db, permiso, Permiso.CLIENTES_CONSULTAR)
        for operation in (turn_off, turn_on):
            assert operation(device, *target).status_code == 200, permiso


# --- Operaciones simultáneas ---


def test_a_login_in_progress_does_not_survive_the_suspension(
    migrated_engine, places, db, patient, acting
):
    """La sesión que se está abriendo también se cierra."""

    def open_session(session):
        session.execute(
            text("SELECT 1 FROM usuario WHERE id = :id FOR UPDATE"),
            {"id": places[TRABAJADOR]},
        )
        insert(session.connection(), "sesion_usuario", usuario_id=places[TRABAJADOR])

    at_the_same_time(
        migrated_engine,
        open_session,
        lambda session: organizations.change_client_state(
            session, acting[ADMIN], places["client"], activo=False
        ),
    )
    (row,) = sessions_of(db, places[TRABAJADOR])
    assert row.motivo_revocacion == "ADMINISTRATIVA"


@pytest.mark.parametrize("first", ["asignar", "desactivar"])
def test_an_address_is_never_assigned_and_deactivated_at_once(
    migrated_engine, places, db, patient, acting, first
):
    """Gane quien gane, nadie activo queda con una dirección principal inactiva."""

    def assign_it(session):
        users.set_assignments(
            session,
            acting[ADMIN],
            places[TRABAJADOR],
            principal_id=places["second"],
            adicionales=set(),
        )

    def deactivate_it(session):
        organizations.change_address_state(
            session, acting[TECNICO], places["second"], activo=False
        )

    def run(action):
        def attempt(session):
            try:
                return action(session)
            except (organizations.UsersAffected, users.AddressNotAvailable) as error:
                return type(error)

        return attempt

    winner, loser = (
        (assign_it, deactivate_it) if first == "asignar" else (deactivate_it, assign_it)
    )
    (result,) = at_the_same_time(
        migrated_engine, lambda session: in_progress(session, winner), run(loser)
    )
    assert result is (
        organizations.UsersAffected
        if first == "asignar"
        else users.AddressNotAvailable
    )


def test_the_two_last_rucs_are_not_deactivated_without_a_warning(
    migrated_engine, places, db, patient, acting
):
    """Cada uno parecía no ser el último al empezar."""
    deactivate(db, "usuario", places[TRABAJADOR])

    def off(ruc):
        return lambda session: organizations.change_ruc_state(
            session, acting[ADMIN], ruc, activo=False
        )

    def attempt(session):
        try:
            return off(places["ruc"])(session)
        except organizations.LastRucNotConfirmed as error:
            return type(error)

    (result,) = at_the_same_time(
        migrated_engine,
        lambda session: in_progress(session, off(places["ruc_2"])),
        attempt,
    )
    assert result is organizations.LastRucNotConfirmed


def test_an_account_cannot_appear_while_its_client_is_suspended(
    migrated_engine, places, db, patient, acting
):
    (result,) = at_the_same_time(
        migrated_engine,
        lambda session: in_progress(
            session,
            lambda s: organizations.change_client_state(
                s, acting[ADMIN], places["client"], activo=False
            ),
        ),
        refused(
            lambda session: users.register_user(
                session,
                acting[TECNICO],
                JEFE,
                places["client"],
                nombres="Ana",
                apellidos="Paz",
                correo="nueva@x.example",
                telefono=None,
            )
        ),
    )
    assert result is changes.InactiveRecord
    assert db.scalar(select(Usuario.id).filter_by(correo="nueva@x.example")) is None


def test_whoever_acts_can_be_deactivated_meanwhile(
    migrated_engine, places, db, patient, acting
):
    """El técnico pierde el acceso mientras espera: su operación se rechaza."""
    (result,) = at_the_same_time(
        migrated_engine,
        lambda session: in_progress(
            session, lambda s: users.deactivate_user(s, acting[ADMIN], places[TECNICO])
        ),
        refused(
            lambda session: users.deactivate_user(session, acting[TECNICO], places[JEFE])
        ),
    )
    assert result is AccessDenied
    assert user_of(db, places[JEFE]).estado is True
