"""Cuentas, corrección del correo y direcciones asignadas, con PostgreSQL real."""

import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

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
    records,
    refused,
    sessions_of,
    update,
    user_of,
)
from integrity_tools import (
    CURRENT,
    NEW,
    at_the_same_time,
    email,
    insert,
    wait_until_blocked,
)
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.api.users import CreatedUser, RecoveryLinkResponse
from app.core.passwords import verify_password
from app.models import (
    Conversacion,
    HistorialContrasena,
    Rol,
    TokenRecuperacion,
    Usuario,
)
from app.models import UsuarioDireccion as Asignacion
from app.services import changes, users
from app.services.permissions import AccessDenied, Permiso

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
MISSING = 2**63 - 1

PERSON = {"nombres": " Iñigo ", "apellidos": "Peña", "correo": "inigo@x.example"}
FIX = {"correo": "bien@x.example", "confirma_identidad": True}


@pytest.fixture
def admin(connect):
    return connect(PC, email(ADMIN))


def worker(ids, **changes):
    return PERSON | {"direccion_principal_id": ids["address"]} | changes


def registrations(ids):
    return {
        TECNICO: ("POST", "/technicians", PERSON),
        JEFE: ("POST", f"/clients/{ids['client']}/managers", PERSON),
        TRABAJADOR: ("POST", f"/clients/{ids['client']}/workers", worker(ids)),
    }


def operations(user_id, address_id):
    """Todo lo que se puede hacer sobre una cuenta."""
    path = f"/users/{user_id}"
    return [
        ("GET", path, None),
        ("GET", path + "/addresses", None),
        ("PATCH", path, {"nombres": "Otra"}),
        ("POST", path + "/email-correction", FIX),
        ("PUT", path + "/addresses", {"principal_id": address_id, "adicionales": []}),
    ]


# --- Registrar ---


@pytest.mark.parametrize("rol", [TECNICO, JEFE, TRABAJADOR])
def test_a_new_account_starts_with_a_temporary_password(app, admin, staff, db, rol):
    response = admin.call(*registrations(staff)[rol])

    assert response.status_code == 201
    user, password = response.json()["usuario"], response.json()["contrasena_temporal"]
    assert (user["rol"], user["nombres"], user["activo"]) == (rol, "Iñigo", True)
    assert user["nombre_usuario"] is None
    saved = user_of(db, user["id"])
    assert saved.debe_cambiar_contrasena
    assert (saved.empresa_proveedora_id, saved.cliente_empresarial_id) == (
        (staff["id"], None) if rol == TECNICO else (None, staff["client"])
    )
    # Solo se guarda el hash, también en el historial.
    assert verify_password(SecretStr(password), saved.contrasena_hash)
    history = select(HistorialContrasena.contrasena_hash).filter_by(usuario_id=saved.id)
    assert db.scalars(history).all() == [saved.contrasena_hash]
    assert password not in str(everything(db))
    assert password not in admin.call("GET", f"/users/{user['id']}").text
    expected = [(staff["address"], True)] if rol == TRABAJADOR else []
    assert assigned(admin, user["id"]) == expected
    # Registrar no es un evento de auditoría aprobado.
    assert records(db) == []

    # La persona entra, pero solo para cambiar la contraseña.
    device = Device(app, MOVIL)
    login = device.login(PERSON["correo"], SecretStr(password))
    assert login.json()["debe_cambiar_contrasena"] is True
    assert code(device.call("GET", "/prueba")) == (403, "CONTRASENA_TEMPORAL")
    assert device.change_password(SecretStr(password), NEW).status_code == 204
    assert device.login(PERSON["correo"], NEW).status_code == 200


@pytest.mark.parametrize("rol", [TECNICO, JEFE, TRABAJADOR])
def test_only_client_accounts_start_with_a_conversation(admin, staff, db, rol):
    before = db.scalars(select(Conversacion.id)).all()

    id = admin.call(*registrations(staff)[rol]).json()["usuario"]["id"]

    db.rollback()
    new = db.scalars(select(Conversacion).where(Conversacion.id.not_in(before))).all()
    expected = [] if rol == TECNICO else [(id, staff["client"])]
    assert [(c.usuario_id, c.cliente_empresarial_id) for c in new] == expected


@pytest.mark.parametrize("rol", [JEFE, TRABAJADOR])
def test_an_account_is_not_saved_without_its_conversation(
    migrated_engine, acting, staff, db, monkeypatch, rol
):
    class Failure(Exception):
        pass

    def fail(**_):
        raise Failure

    monkeypatch.setattr(users, "Conversacion", fail)
    address = staff["address"] if rol == TRABAJADOR else None
    person = PERSON | {"telefono": None, "direccion_principal_id": address}
    before = everything(db)

    with Session(migrated_engine) as session, pytest.raises(Failure):
        users.register_user(session, acting[ADMIN], rol, staff["client"], **person)

    assert everything(db) == before


def test_a_worker_without_email_gets_a_username(app, admin, staff, monkeypatch):
    names = iter(["TRAB-X8K92", "TRAB-AAAAA"])
    monkeypatch.setattr(users, "_new_username", lambda: next(names))
    request = ("POST", f"/clients/{staff['client']}/workers")
    # El primer nombre ya existe (es el del trabajador de prueba): se usa otro.
    created = admin.call(*request, worker(staff, correo=None)).json()
    assert created["usuario"]["nombre_usuario"] == "TRAB-AAAAA"
    assert created["usuario"]["correo"] is None
    assert assigned(admin, created["usuario"]["id"]) == [(staff["address"], True)]
    password = SecretStr(created["contrasena_temporal"])
    assert Device(app, MOVIL).login("trab-aaaaa", password).status_code == 200


def test_generated_usernames_are_random_and_valid():
    names = {users._new_username() for _ in range(200)}
    assert len(names) > 190
    assert all(re.fullmatch("TRAB-[A-HJ-NP-Z2-9]{5}", name) for name in names)


@pytest.mark.parametrize("rol", [TECNICO, JEFE])
def test_staff_and_managers_need_an_email(admin, staff, db, rol):
    before = everything(db)
    method, path, body = registrations(staff)[rol]
    for correo in ("", None):
        answer = admin.call(method, path, body | {"correo": correo})
        assert code(answer) == (422, "DATOS_INVALIDOS")
    assert everything(db) == before


def test_an_email_belongs_to_a_single_account(admin, staff, foreign, db):
    before = everything(db)
    for request in registrations(staff).values():
        method, path, body = request
        for used in (email(JEFE).upper(), "tecnico.1@b.example"):
            answer = admin.call(method, path, body | {"correo": used})
            assert code(answer) == (409, "CORREO_DUPLICADO")
    assert everything(db) == before


def test_a_worker_needs_an_active_address_of_the_client(admin, staff, foreign, db):
    path = f"/clients/{staff['client']}/workers"
    deactivate(db, "direccion_ruc", staff["second"])
    before = everything(db)
    for address in (
        staff["second"],
        staff["other_address"],
        foreign["address"],
        MISSING,
    ):
        body = worker(staff, direccion_principal_id=address)
        assert code(admin.call("POST", path, body)) == (409, "DIRECCION_NO_DISPONIBLE")
    assert admin.call("POST", path, PERSON).status_code == 422
    deactivate(db, "ruc", staff["ruc"])
    before["ruc"] = everything(db)["ruc"]
    answer = admin.call("POST", path, worker(staff))
    assert code(answer) == (409, "DIRECCION_NO_DISPONIBLE")
    assert everything(db) == before


def test_an_inactive_client_is_read_only(admin, staff, db):
    deactivate(db, "cliente_empresarial", staff["client"])
    before = everything(db)
    requests = [registrations(staff)[JEFE], registrations(staff)[TRABAJADOR]]
    for rol in (JEFE, TRABAJADOR):
        requests += operations(staff[rol], staff["second"])[2:]
    for request in requests:
        assert code(admin.call(*request)) == (409, "REGISTRO_INACTIVO"), request
    assert everything(db) == before
    assert admin.call("GET", f"/users/{staff[JEFE]}").status_code == 200


# --- Quién puede hacer qué ---


def test_each_role_only_reaches_the_accounts_below(connect, staff, db):
    """Nadie gestiona a un administrador, a sus iguales ni a sí mismo."""
    before = everything(db)
    allowed = {
        ADMIN: {TECNICO, JEFE, TRABAJADOR},
        TECNICO: {JEFE, TRABAJADOR},
        JEFE: {TRABAJADOR},
        TRABAJADOR: set(),
    }
    for actor, reachable in allowed.items():
        device = connect(MOVIL, email(actor))
        before["sesion_usuario"] = everything(db)["sesion_usuario"]
        before["usuario"] = everything(db)["usuario"]  # Su último acceso.
        for target in Rol:
            get, addresses, *_ = operations(staff[target], staff["address"])
            seen = target in reachable
            assert (device.call(*get).status_code == 200) is seen, (actor, target)
            assert (device.call(*addresses).status_code == 200) is seen
            if not seen:
                for request in operations(staff[target], staff["address"]):
                    answer = code(device.call(*request))
                    assert answer == (403, "SIN_AUTORIZACION"), (actor, request)
        for rol, request in registrations(staff).items():
            if rol not in reachable:
                assert code(device.call(*request)) == (403, "SIN_AUTORIZACION")
    assert everything(db) == before


def test_lists_show_only_what_corresponds(connect, admin, staff, foreign):
    client = f"/clients/{staff['client']}"

    def ids(device, path):
        response = device.call("GET", path)
        if response.status_code == 403:
            return None
        assert response.json()["total"] == len(response.json()["elementos"])
        return [u["id"] for u in response.json()["elementos"]]

    technician, manager = connect(MOVIL, email(TECNICO)), connect(MOVIL, email(JEFE))
    paths = ("/technicians", f"{client}/managers", f"{client}/workers")
    everyone = [[staff[TECNICO]], [staff[JEFE]], [staff[TRABAJADOR]]]
    assert [ids(admin, path) for path in paths] == everyone
    assert [ids(technician, path) for path in paths] == [None, *everyone[1:]]
    assert [ids(manager, path) for path in paths] == [None, None, everyone[2]]
    other = f"/clients/{staff['other_client']}/workers"
    assert (ids(admin, other), ids(manager, other)) == ([], None)
    assert ids(admin, f"{client}/workers?activo=false") == []


def test_nothing_from_another_provider_is_visible(admin, staff, foreign, db):
    before = everything(db)
    for rol in Rol:
        for theirs, nobody in zip(
            operations(foreign[rol], foreign["address"]),
            operations(MISSING, foreign["address"]),
            strict=True,
        ):
            answer = admin.call(*theirs)
            assert code(answer) == (403, "SIN_AUTORIZACION"), theirs
            assert answer.content == admin.call(*nobody).content
    for rol in (JEFE, TRABAJADOR):
        request = registrations(foreign)[rol]
        assert code(admin.call(*request)) == (403, "SIN_AUTORIZACION")
        listed = admin.call("GET", request[1])
        assert code(listed) == (403, "SIN_AUTORIZACION")
    assert everything(db) == before


def test_a_manager_does_not_reach_another_client(connect, staff, db):
    update(
        db,
        "INSERT INTO usuario (rol, nombres, apellidos, correo, contrasena_hash,"
        " cliente_empresarial_id) SELECT rol, nombres, apellidos, 'otro@x.example',"
        " contrasena_hash, :other FROM usuario WHERE id = :id",
        other=staff["other_client"],
        id=staff[TRABAJADOR],
    )
    other = db.scalar(select(Usuario.id).filter_by(correo="otro@x.example"))
    device = connect(MOVIL, email(JEFE))
    for request in operations(other, staff["other_address"]):
        assert code(device.call(*request)) == (403, "SIN_AUTORIZACION")


@pytest.mark.parametrize("actor", [TECNICO, JEFE])
def test_each_operation_needs_its_own_permission(connect, staff, db, actor):
    device = connect(MOVIL, email(actor))
    # Cuentas todavía sin usar, para que también puedan corregir su correo.
    update(
        db,
        "UPDATE usuario SET debe_cambiar_contrasena = true WHERE rol <> :r",
        r=actor,
    )
    needed = {
        Permiso.TRABAJADORES_REGISTRAR_MODIFICAR: [
            registrations(staff)[TRABAJADOR],
            *operations(staff[TRABAJADOR], None)[2:4],
        ],
        Permiso.ASIGNACIONES_GESTIONAR: [
            operations(staff[TRABAJADOR], staff["second"])[4],
        ],
    }
    if actor == TECNICO:
        method, path, body = registrations(staff)[JEFE]
        edit, fix = operations(staff[JEFE], None)[2:4]
        needed[Permiso.JEFES_REGISTRAR_MODIFICAR] = [
            (method, path, body | {"correo": "jefe@x.example"}),
            edit,
            (*fix[:2], FIX | {"correo": "bien.jefe@x.example"}),
        ]
        needed[Permiso.ASIGNACIONES_GESTIONAR].append(
            operations(staff[JEFE], staff["second"])[4]
        )
    for permiso, requests in needed.items():
        others = [r for p, group in needed.items() if p != permiso for r in group]
        allow_only(db, permiso, Permiso.CLIENTES_CONSULTAR, rol=actor)
        for request in others:
            assert code(device.call(*request)) == (403, "SIN_AUTORIZACION"), request
        for request in requests:
            assert device.call(*request).status_code in (200, 201), request


def test_without_permission_no_hash_is_calculated(connect, staff, monkeypatch):
    device = connect(MOVIL, email(TRABAJADOR))
    monkeypatch.setattr(users, "hash_password", lambda _: 1 / 0)
    for request in registrations(staff).values():
        assert code(device.call(*request)) == (403, "SIN_AUTORIZACION")


# --- Modificar ---


def test_only_the_data_sent_changes(connect, staff, db):
    device = connect(MOVIL, email(JEFE))
    path = f"/users/{staff[TRABAJADOR]}"
    before = device.call("GET", path).json()
    changed = device.call("PATCH", path, {"nombres": " Ana ", "telefono": "9"}).json()
    assert changed == before | {"nombres": "Ana", "telefono": "9"}
    assert device.call("PATCH", path, {"telefono": None}).json()["telefono"] is None

    # El correo, el nombre de usuario, el rol y la empresa no se cambian aquí.
    snapshot = everything(db)
    forbidden = {
        "correo": "a@b.example",
        "nombre_usuario": "otro",
        "rol": "JEFE_MYPE",
        "cliente_empresarial_id": staff["other_client"],
        "estado": False,
        "contrasena_hash": "x",
    }
    assert device.call("PATCH", path, forbidden).status_code == 200
    assert code(device.call("PATCH", path, {"nombres": None}))[0] == 422
    assert everything(db) == snapshot
    assert records(db) == []


# --- Corregir el correo (T7) ---


def test_correcting_an_email_closes_every_access(app, admin, connect, staff, db):
    phone, pc = connect(MOVIL, email(JEFE)), connect(PC, email(JEFE))
    worker_phone = connect(MOVIL, email(TRABAJADOR))
    link = add_link(db, staff[JEFE])
    other_link = add_link(db, staff[TRABAJADOR])
    before = user_of(db, staff[JEFE])
    kept = (before.contrasena_hash, before.nombres, before.ultimo_acceso)

    answer = admin.call("POST", f"/users/{staff[JEFE]}/email-correction", FIX)

    assert answer.status_code == 200
    assert answer.json()["correo"] == "bien@x.example"
    assert phone.me().status_code == pc.me().status_code == 401
    assert worker_phone.me().status_code == 200
    motives = {s.motivo_revocacion for s in sessions_of(db, staff[JEFE])}
    assert motives == {"ADMINISTRATIVA"}
    assert db.get_one(TokenRecuperacion, link).fecha_revocacion is not None
    assert db.get_one(TokenRecuperacion, other_link).fecha_revocacion is None
    after = user_of(db, staff[JEFE])
    assert (after.contrasena_hash, after.nombres, after.ultimo_acceso) == kept
    history = select(HistorialContrasena).filter_by(usuario_id=staff[JEFE])
    assert len(db.scalars(history).all()) == 1

    revoked, corrected = records(db)
    assert (revoked.accion, revoked.entidad_id) == ("ENLACE_REVOCADO", link)
    assert revoked.detalle == {
        "usuario_afectado_id": staff[JEFE],
        "motivo": "CORREO_CORREGIDO",
    }
    assert (corrected.accion, corrected.entidad, corrected.entidad_id) == (
        "CORREO_CORREGIDO",
        "usuario",
        staff[JEFE],
    )
    assert corrected.usuario_id == revoked.usuario_id == staff[ADMIN]
    assert corrected.detalle == {
        "valor_anterior": email(JEFE),
        "valor_nuevo": "bien@x.example",
        "declaracion_responsable": users.EMAIL_STATEMENT,
    }
    # Con el correo nuevo y la misma contraseña.
    assert Device(app, MOVIL).login(email(JEFE)).status_code == 401
    assert Device(app, MOVIL).login("bien@x.example").status_code == 200


@pytest.mark.parametrize("sent", [{}, {"confirma_identidad": False}])
def test_the_identity_must_be_confirmed(admin, staff, db, sent):
    before = everything(db)
    path = f"/users/{staff[JEFE]}/email-correction"
    answer = admin.call("POST", path, {"correo": "bien@x.example"} | sent)
    assert code(answer) == (400, "IDENTIDAD_SIN_CONFIRMAR")
    assert users.EMAIL_STATEMENT in answer.json()["detail"]
    text_value = admin.call("POST", path, FIX | {"confirma_identidad": "true"})
    assert code(text_value) == (422, "DATOS_INVALIDOS")
    assert everything(db) == before


@pytest.mark.parametrize("actor", [TECNICO, JEFE])
@pytest.mark.parametrize(
    ("change", "allowed"),
    [
        ("debe_cambiar_contrasena = true", True),
        ("debe_cambiar_contrasena = true, ultimo_acceso = now()", False),
        # Contraseña ya definitiva, por ejemplo con un enlace, sin haber entrado.
        ("debe_cambiar_contrasena = false, ultimo_acceso = NULL", False),
    ],
    ids=["sin usar", "ya entró", "contraseña definitiva"],
)
def test_after_its_first_use_only_the_administrator_corrects(
    connect, admin, staff, db, actor, change, allowed
):
    device = connect(MOVIL, email(actor))
    update(db, f"UPDATE usuario SET {change} WHERE id = :id", id=staff[TRABAJADOR])
    before = everything(db)
    path = f"/users/{staff[TRABAJADOR]}/email-correction"
    answer = device.call("POST", path, FIX)
    if allowed:
        assert answer.status_code == 200
    else:
        assert code(answer) == (403, "SIN_AUTORIZACION")
        assert everything(db) == before
        assert admin.call("POST", path, FIX).status_code == 200


def test_an_inactive_account_can_be_corrected_without_reactivating_it(
    app, admin, connect, staff, db
):
    device = connect(MOVIL, email(JEFE))
    path = f"/users/{staff[JEFE]}"
    assert admin.call("POST", path + "/deactivate").status_code == 200

    changed = admin.call("PATCH", path, {"nombres": "Otra"})
    assert (changed.status_code, changed.json()["activo"]) == (200, False)
    fixed = admin.call("POST", path + "/email-correction", FIX)
    assert (fixed.status_code, fixed.json()["activo"]) == (200, False)

    assert (device.me().status_code, device.refresh().status_code) == (401, 401)
    assert all(s.fecha_revocacion for s in sessions_of(db, staff[JEFE]))
    assert Device(app, MOVIL).login("bien@x.example").status_code == 401

    # Con su organización inactiva, tampoco se corrigen sus datos.
    deactivate(db, "cliente_empresarial", staff["client"])
    before = everything(db)
    again = FIX | {"correo": "otro@x.example"}
    for request in (
        ("PATCH", path, {"nombres": "Eva"}),
        ("POST", path + "/email-correction", again),
    ):
        assert code(admin.call(*request)) == (409, "REGISTRO_INACTIVO")
    assert everything(db) == before


def test_secrets_are_not_part_of_the_representation():
    """Si alguien escribe el objeto en un registro, el secreto no aparece."""
    created = CreatedUser.model_construct(contrasena_temporal="secreto-visible")
    link = RecoveryLinkResponse(
        token="secreto-visible", fecha_expiracion=datetime.now(UTC)
    )
    for response in (created, link):
        assert "secreto-visible" not in f"{response!r} {response}"
        assert "secreto-visible" in response.model_dump_json()


def test_a_correction_never_adds_an_email_nor_takes_another(admin, staff, foreign, db):
    path = f"/users/{staff[TRABAJADOR]}/email-correction"
    same = admin.call("POST", path, FIX | {"correo": email(TRABAJADOR)})
    assert same.status_code == 200
    before = everything(db)
    for used in (email(JEFE).upper(), "tecnico.1@b.example"):
        answer = admin.call("POST", path, FIX | {"correo": used})
        assert code(answer) == (409, "CORREO_DUPLICADO")
    for empty in ("", None):
        assert admin.call("POST", path, FIX | {"correo": empty}).status_code == 422
    assert everything(db) == before
    assert records(db) == []

    update(db, "UPDATE usuario SET correo = NULL WHERE id = :id", id=staff[TRABAJADOR])
    assert code(admin.call("POST", path, FIX)) == (409, "CUENTA_SIN_CORREO")
    assert user_of(db, staff[TRABAJADOR]).correo is None


# --- Direcciones asignadas ---


def test_assignments_are_replaced_and_their_history_is_kept(admin, staff, db):
    user = staff[TRABAJADOR]
    path = f"/users/{user}/addresses"
    first, second = staff["address"], staff["second"]

    def put(principal, *others):
        body = {"principal_id": principal, "adicionales": others}
        answer = admin.call("PUT", path, body)
        assert answer.status_code == 200
        assert answer.json() == admin.call("GET", path).json()
        return assigned(admin, user)

    # Añadir una adicional no toca la principal. Repetirlo no cambia nada.
    assert put(first, second) == [(first, True), (second, False)]
    before = everything(db)
    assert put(first, second, first) == [(first, True), (second, False)]
    assert everything(db) == before
    # Intercambiarlas, y quedarse con una.
    assert put(second, first) == [(second, True), (first, False)]
    assert put(second) == [(second, True)]

    db.rollback()
    rows = db.scalars(select(Asignacion).order_by(Asignacion.id)).all()
    history = [(r.direccion_ruc_id, r.es_principal, r.fecha_fin is None) for r in rows]
    assert history[:2] == [(first, True, False), (second, False, False)]
    assert sorted(history[2:]) == sorted(
        [(second, True, True), (first, False, False)]
    )
    assert rows[0].id == staff["assignment"]
    assert records(db) == []


def test_a_manager_may_have_no_address_but_a_worker_may_not(admin, staff, db):
    none = {"principal_id": None, "adicionales": []}
    extra = {"principal_id": None, "adicionales": [staff["second"]]}
    manager, his_worker = (
        f"/users/{staff[rol]}/addresses" for rol in (JEFE, TRABAJADOR)
    )
    assert admin.call("PUT", manager, extra).status_code == 200
    assert assigned(admin, staff[JEFE]) == [(staff["second"], False)]
    assert admin.call("PUT", manager, none).json() == []
    before = everything(db)
    for body in (none, extra):
        answer = admin.call("PUT", his_worker, body)
        assert code(answer) == (409, "DIRECCION_PRINCIPAL_OBLIGATORIA")
    assert admin.call("PUT", his_worker, {}).status_code == 422
    assert everything(db) == before


def test_only_active_addresses_of_the_client_can_be_assigned(
    admin, staff, foreign, db
):
    path = f"/users/{staff[TRABAJADOR]}/addresses"
    deactivate(db, "direccion_ruc", staff["second"])
    before = everything(db)
    wrong = (staff["second"], staff["other_address"], foreign["address"], MISSING)
    for address in wrong:
        for body in (
            {"principal_id": address, "adicionales": []},
            {"principal_id": staff["address"], "adicionales": [address]},
        ):
            answer = admin.call("PUT", path, body)
            assert code(answer) == (409, "DIRECCION_NO_DISPONIBLE")
    assert everything(db) == before


def test_an_assignment_already_made_survives_an_inactive_ruc(
    admin, staff, db, migrated_engine
):
    """Se conserva sin poder usarse, y no se puede convertir en principal."""
    with migrated_engine.begin() as connection:
        ruc = insert(
            connection,
            "ruc",
            empresa_proveedora_id=staff["id"],
            cliente_empresarial_id=staff["client"],
            numero_ruc="20444444444",
        )
        address = insert(connection, "direccion_ruc", ruc_id=ruc)
    path = f"/users/{staff[TRABAJADOR]}/addresses"
    body = {"principal_id": staff["address"], "adicionales": [address]}
    assert admin.call("PUT", path, body).status_code == 200
    deactivate(db, "ruc", ruc)

    added = body | {"adicionales": [address, staff["second"]]}
    found = admin.call("PUT", path, added).json()
    active = {a["direccion"]["id"]: a["direccion"]["activo"] for a in found}
    assert active == {staff["address"]: True, address: False, staff["second"]: True}
    swapped = {"principal_id": address, "adicionales": []}
    answer = admin.call("PUT", path, swapped)
    assert code(answer) == (409, "DIRECCION_NO_DISPONIBLE")


# --- Operaciones simultáneas ---


def test_a_login_in_progress_does_not_survive_the_correction(
    app, migrated_engine, staff, db, patient, acting
):
    """La sesión que se está abriendo también se cierra."""

    def open_session(session):
        session.execute(
            text("SELECT 1 FROM usuario WHERE id = :id FOR UPDATE"), {"id": staff[JEFE]}
        )
        insert(session.connection(), "sesion_usuario", usuario_id=staff[JEFE])

    at_the_same_time(
        migrated_engine,
        open_session,
        lambda session: users.correct_email(
            session,
            acting[ADMIN],
            staff[JEFE],
            "bien@x.example",
            confirma_identidad=True,
        ),
    )
    (row,) = sessions_of(db, staff[JEFE])
    assert row.motivo_revocacion == "ADMINISTRATIVA"


def test_the_first_use_is_checked_after_waiting(
    migrated_engine, staff, db, patient, acting
):
    """Si la persona entra mientras tanto, el técnico ya no puede corregirlo."""
    update(
        db,
        "UPDATE usuario SET debe_cambiar_contrasena = true WHERE id = :id",
        id=staff[JEFE],
    )
    (result,) = at_the_same_time(
        migrated_engine,
        lambda session: session.execute(
            text("UPDATE usuario SET ultimo_acceso = now() WHERE id = :id"),
            {"id": staff[JEFE]},
        ),
        refused(
            lambda session: users.correct_email(
                session,
                acting[TECNICO],
                staff[JEFE],
                "bien@x.example",
                confirma_identidad=True,
            )
        ),
    )
    assert result is AccessDenied
    assert user_of(db, staff[JEFE]).correo == email(JEFE)


def test_two_people_registering_the_same_email(
    migrated_engine, staff, db, patient, acting
):
    (result,) = at_the_same_time(
        migrated_engine,
        lambda session: insert(
            session.connection(),
            "usuario",
            rol=JEFE,
            correo="IGUAL@x.example",
            cliente_empresarial_id=staff["other_client"],
        ),
        refused(
            lambda session: users.register_user(
                session,
                acting[TECNICO],
                JEFE,
                staff["client"],
                nombres="Ana",
                apellidos="Paz",
                correo="igual@x.example",
                telefono=None,
            )
        ),
    )
    assert result is changes.DuplicateEmail
    assert db.scalar(select(Usuario.id).filter_by(correo="igual@x.example")) is None


def test_a_busy_session_does_not_block_a_correction_forever(
    admin, connect, staff, db, migrated_engine, monkeypatch
):
    connect(MOVIL, email(JEFE), CURRENT)
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.3)
    before = everything(db)
    with migrated_engine.connect() as holder:
        holder.execute(
            text("SELECT 1 FROM sesion_usuario WHERE usuario_id = :id FOR UPDATE"),
            {"id": staff[JEFE]},
        )
        answer = admin.call("POST", f"/users/{staff[JEFE]}/email-correction", FIX)
        assert code(answer) == (503, "CUENTA_OCUPADA")
    assert everything(db) == before


def test_several_busy_sessions_share_one_limit(
    admin, connect, staff, db, migrated_engine, monkeypatch
):
    for _ in range(2):
        connect(MOVIL, email(JEFE))
    ids = [s.id for s in sessions_of(db, staff[JEFE])]
    db.rollback()
    monkeypatch.setattr(changes, "CHANGE_WAIT", 3)
    hold = text("SELECT 1 FROM sesion_usuario WHERE id = :id FOR UPDATE")
    request = ("POST", f"/users/{staff[JEFE]}/email-correction", FIX)
    with (
        ThreadPoolExecutor(1) as executor,
        migrated_engine.connect() as first,
        migrated_engine.connect() as second,
    ):
        first.execute(hold, {"id": ids[0]})
        second.execute(hold, {"id": ids[1]})
        start = time.monotonic()
        pending = executor.submit(admin.call, *request)
        wait_until_blocked(migrated_engine, "", pending)
        time.sleep(2.2 - (time.monotonic() - start))
        first.rollback()
        assert code(pending.result(timeout=30)) == (503, "CUENTA_OCUPADA")
        # Con un plazo por sesión tardaría al menos 5 segundos.
        assert time.monotonic() - start < 4.2
