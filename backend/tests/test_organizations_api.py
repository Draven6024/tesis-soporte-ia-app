"""Clientes, RUC y direcciones, por HTTP y con PostgreSQL real."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from api_tools import (
    MOVIL,
    PC,
    RUC_1,
    RUC_2,
    RUC_3,
    acting_as,
    allow_only,
    code,
    deactivate,
    everything,
    records,
    refused,
    update,
)
from incident_tools import reported
from integrity_tools import (
    RUC_A,
    RUC_X,
    at_the_same_time,
    email,
    insert,
    wait_until_blocked,
)
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models import (
    ClienteEmpresarial,
    DireccionRuc,
    PermisoRol,
    Rol,
    Ruc,
)
from app.services import changes, organizations
from app.services.permissions import AccessDenied, Permiso, change_role_permission

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
MISSING = 2**63 - 1

NEW_RUC = {
    "numero_ruc": RUC_1,
    "razon_social": "Peña E.I.R.L.",
    "direccion": "Jr. Uno 1",
}
NEW_CLIENT = {"nombre": "Panadería Peña", "correo": "hola@pena.example", "ruc": NEW_RUC}
CORRECTION = {"numero_ruc": RUC_2, "confirma_correccion": True}


@pytest.fixture
def admin(connect):
    return connect(PC, email(ADMIN))


def reads(ids):
    return [
        ("GET", f"/clients/{ids['client']}", None),
        ("GET", f"/clients/{ids['client']}/rucs", None),
        ("GET", f"/rucs/{ids['ruc']}/addresses", None),
    ]


def writes(ids):
    return [
        ("PATCH", f"/clients/{ids['client']}", {"nombre": "Otro"}),
        ("POST", f"/clients/{ids['client']}/rucs", NEW_RUC | {"numero_ruc": RUC_2}),
        ("PATCH", f"/rucs/{ids['ruc']}", {"razon_social": "Otra"}),
        ("PATCH", f"/rucs/{ids['ruc']}", CORRECTION),
        ("POST", f"/rucs/{ids['ruc']}/addresses", {"direccion": "Otra"}),
        ("PATCH", f"/addresses/{ids['address']}", {"direccion": "Otra"}),
    ]


# --- Registrar ---


def test_a_client_is_created_with_its_ruc_and_address(admin, people, db):
    response = admin.call("POST", "/clients", NEW_CLIENT | {"telefono": " 999 "})

    assert response.status_code == 201
    body = response.json()
    client, ruc, address = body["cliente"], body["ruc"], body["direccion"]
    assert (client["nombre"], client["telefono"]) == ("Panadería Peña", "999")
    assert (ruc["numero_ruc"], ruc["cliente_empresarial_id"]) == (RUC_1, client["id"])
    assert (address["direccion"], address["ruc_id"]) == ("Jr. Uno 1", ruc["id"])
    assert client["activo"] and ruc["activo"] and address["activo"]
    saved = db.get_one(Ruc, ruc["id"])
    assert saved.empresa_proveedora_id == people["id"]
    # Lo devuelto al crear coincide con lo que se consulta después.
    assert admin.call("GET", f"/clients/{client['id']}").json() == client
    rucs = admin.call("GET", f"/clients/{client['id']}/rucs").json()
    assert (rucs["elementos"], rucs["total"]) == ([ruc], 1)
    addresses = admin.call("GET", f"/rucs/{ruc['id']}/addresses").json()
    assert (addresses["elementos"], addresses["total"]) == ([address], 1)
    # Registrar no es un evento de auditoría aprobado.
    assert records(db) == []


def test_more_rucs_and_addresses_can_be_added(admin, org):
    path = f"/clients/{org['client']}/rucs"
    created = admin.call("POST", path, NEW_RUC)
    assert created.status_code == 201
    ruc = created.json()["ruc"]["id"]
    address = admin.call("POST", f"/rucs/{ruc}/addresses", {"direccion": " Jr. Dos 2 "})

    assert address.status_code == 201
    assert address.json()["direccion"] == "Jr. Dos 2"
    numbers = [r["numero_ruc"] for r in admin.call("GET", path).json()["elementos"]]
    assert numbers == [RUC_X, RUC_1]
    found = admin.call("GET", f"/rucs/{ruc}/addresses").json()["elementos"]
    assert [a["direccion"] for a in found] == ["Jr. Uno 1", "Jr. Dos 2"]


@pytest.mark.parametrize("missing", ["ruc", "numero_ruc", "razon_social", "direccion"])
def test_a_client_needs_a_complete_ruc(admin, db, missing):
    body = {k: v for k, v in NEW_CLIENT.items() if k != missing}
    if "ruc" in body:
        body["ruc"] = {k: v for k, v in NEW_RUC.items() if k != missing}
    before = everything(db)
    assert code(admin.call("POST", "/clients", body)) == (422, "DATOS_INVALIDOS")
    assert everything(db) == before


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"nombre": "BODEGA SOL"}, "CLIENTE_DUPLICADO"),
        ({"ruc": NEW_RUC | {"numero_ruc": RUC_X}}, "RUC_DUPLICADO"),
        ({"ruc": NEW_RUC | {"numero_ruc": RUC_A}}, "RUC_DE_LA_PROVEEDORA"),
    ],
)
def test_a_refused_client_leaves_nothing_behind(admin, org, db, change, expected):
    before = everything(db)
    assert code(admin.call("POST", "/clients", NEW_CLIENT | change)) == (409, expected)
    assert everything(db) == before


def test_nothing_is_kept_if_the_last_part_fails(admin, db, monkeypatch):
    """El cliente y su RUC se deshacen si no se puede guardar la dirección."""
    monkeypatch.setattr(organizations, "DireccionRuc", lambda **_: 1 / 0)
    before = everything(db)
    assert code(admin.call("POST", "/clients", NEW_CLIENT)) == (500, "ERROR_INTERNO")
    assert everything(db) == before


@pytest.mark.parametrize(
    ("number", "expected"),
    [(RUC_X, "RUC_DUPLICADO"), (RUC_3, "RUC_DUPLICADO"), (RUC_A, "RUC_DE_LA_PROVEEDORA")],
)
def test_a_ruc_number_is_unique_in_the_provider(admin, org, db, number, expected):
    before = everything(db)
    added = admin.call(
        "POST", f"/clients/{org['client']}/rucs", NEW_RUC | {"numero_ruc": number}
    )
    corrected = admin.call(
        "PATCH", f"/rucs/{org['ruc']}", CORRECTION | {"numero_ruc": number}
    )
    assert code(added) == (409, expected)
    if number == RUC_X:
        assert corrected.status_code == 200  # Es el suyo: no cambia nada.
    else:
        assert code(corrected) == (409, expected)
    assert everything(db) == before


def test_another_provider_can_have_the_same_data(admin, foreign):
    """Y no se puede elegir la proveedora: el campo se ignora."""
    body = NEW_CLIENT | {"empresa_proveedora_id": foreign["id"]}
    created = admin.call("POST", "/clients", body)
    assert created.status_code == 201
    names = [c["nombre"] for c in admin.call("GET", "/clients").json()["elementos"]]
    assert names == ["Bodega Sol", "Ferretería Luna", "Panadería Peña"]


# --- Textos ---


@pytest.mark.parametrize(
    ("change", "field", "reason"),
    [
        ({"nombre": "  "}, "body.nombre", "Es obligatorio."),
        ({"nombre": "a\tb"}, "body.nombre", "Contiene caracteres no válidos."),
        ({"nombre": "a" * 256}, "body.nombre", "Admite como máximo 255 caracteres."),
        ({"correo": "x"}, "body.correo", "Debe tener la forma nombre@dominio."),
        ({"telefono": "9" * 21}, "body.telefono", "Admite como máximo 20 caracteres."),
        (
            {"ruc": NEW_RUC | {"numero_ruc": "2011111111٣"}},
            "body.ruc.numero_ruc",
            "Debe tener exactamente 11 dígitos.",
        ),
        ({"ruc": NEW_RUC | {"direccion": ""}}, "body.ruc.direccion", "Es obligatorio."),
    ],
)
def test_the_answer_says_which_text_is_wrong(admin, db, change, field, reason):
    before = everything(db)
    response = admin.call("POST", "/clients", NEW_CLIENT | change)
    assert code(response) == (422, "DATOS_INVALIDOS")
    assert response.json()["errores"] == [
        {"campo": field, "tipo": "value_error", "mensaje": reason}
    ]
    assert everything(db) == before


def test_names_written_in_two_ways_are_the_same(admin):
    assert admin.call("POST", "/clients", NEW_CLIENT).status_code == 201
    same = NEW_CLIENT | {
        "nombre": "Panaderi\u0301a Pen\u0303a",
        "ruc": NEW_RUC | {"numero_ruc": RUC_2},
    }
    assert code(admin.call("POST", "/clients", same)) == (409, "CLIENTE_DUPLICADO")


@pytest.mark.parametrize("id", ["0", "-1", "x", str(2**63)])
def test_impossible_identifiers_are_refused(admin, id):
    for path in (f"/clients/{id}", f"/clients/{id}/rucs", f"/rucs/{id}/addresses"):
        assert code(admin.call("GET", path)) == (422, "DATOS_INVALIDOS")


# --- Modificar ---


def test_only_the_data_sent_changes(admin, org, db):
    path = f"/clients/{org['client']}"
    before = admin.call("PATCH", path, {"telefono": "123"}).json()
    assert before["telefono"] == "123"

    changed = admin.call("PATCH", path, {"nombre": " BODEGA Sol "}).json()
    assert changed == before | {"nombre": "BODEGA Sol"}
    assert admin.call("PATCH", path, {}).json() == changed
    cleared = admin.call("PATCH", path, {"telefono": None}).json()
    assert cleared == changed | {"telefono": None}
    assert admin.call("GET", path).json() == cleared

    assert code(admin.call("PATCH", path, {"nombre": None}))[0] == 422
    duplicated = admin.call("PATCH", path, {"nombre": "ferretería luna"})
    assert code(duplicated) == (409, "CLIENTE_DUPLICADO")
    assert admin.call("GET", path).json() == cleared
    assert records(db) == []


def test_a_business_name_and_an_address_can_be_corrected(admin, org, db):
    ruc = admin.call("PATCH", f"/rucs/{org['ruc']}", {"razon_social": "Sol S.A.C."})
    address = admin.call(
        "PATCH", f"/addresses/{org['address']}", {"direccion": "Jr. Bien 1"}
    )
    assert ruc.json()["razon_social"] == "Sol S.A.C."
    assert ruc.json()["numero_ruc"] == RUC_X
    assert address.json()["direccion"] == "Jr. Bien 1"
    db.rollback()
    assert db.get_one(Ruc, org["ruc"]).razon_social == "Sol S.A.C."
    assert db.get_one(DireccionRuc, org["address"]).direccion == "Jr. Bien 1"
    assert db.get_one(DireccionRuc, org["other_address"]).direccion != "Jr. Bien 1"
    assert records(db) == []


# --- Corregir el número de un RUC (T8) ---


def test_a_corrected_number_is_recorded_with_the_statement(connect, org, db):
    device = connect(MOVIL, email(TECNICO))
    response = device.call("PATCH", f"/rucs/{org['ruc']}", CORRECTION)

    assert response.status_code == 200
    assert response.json()["numero_ruc"] == RUC_2
    (record,) = records(db)
    assert (record.accion, record.entidad, record.entidad_id) == (
        "RUC_CORREGIDO",
        "ruc",
        org["ruc"],
    )
    assert (record.usuario_id, record.empresa_proveedora_id) == (
        org[TECNICO],
        org["id"],
    )
    assert record.detalle == {
        "valor_anterior": RUC_X,
        "valor_nuevo": RUC_2,
        "declaracion_responsable": organizations.CORRECTION_STATEMENT,
    }


WITH_HISTORY = "RUC_CORREGIR_CON_INCIDENCIAS"


@pytest.fixture
def used_ruc(connect, org):
    """El RUC de org, con una incidencia registrada."""
    reported(connect(MOVIL, email(TRABAJADOR)), org["ruc"])
    return org["ruc"]


def test_a_technician_needs_another_permission_if_there_are_incidents(
    connect, org, db, used_ruc
):
    """Empieza deshabilitado, y no sustituye a los otros dos (M8)."""
    device = connect(MOVIL, email(TECNICO))
    path = f"/rucs/{used_ruc}"
    everyday = ["CLIENTES_CONSULTAR", "RUC_REGISTRAR_MODIFICAR"]
    before = everything(db)
    assert code(device.call("PATCH", path, CORRECTION)) == (403, "SIN_AUTORIZACION")
    assert everything(db) == before
    for granted in (everyday, [WITH_HISTORY, everyday[0]], [WITH_HISTORY, everyday[1]]):
        allow_only(db, *granted)
        before = everything(db)
        answer = device.call("PATCH", path, CORRECTION)
        assert code(answer) == (403, "SIN_AUTORIZACION"), granted
        assert everything(db) == before

    # Lo demás del RUC, y los que no tienen incidencias, siguen las reglas de siempre.
    allow_only(db, *everyday)
    assert device.call("PATCH", path, {"razon_social": "Sol"}).status_code == 200
    unused = f"/rucs/{org['other_ruc']}"
    other = CORRECTION | {"numero_ruc": RUC_1}
    assert device.call("PATCH", unused, other).status_code == 200

    allow_only(db, *everyday, WITH_HISTORY)
    before = everything(db)
    answer = device.call("PATCH", path, CORRECTION)
    assert (answer.status_code, answer.json()["numero_ruc"]) == (200, RUC_2)
    after = everything(db)
    # Ni los mensajes, ni la incidencia, ni su historial cambian.
    changed = {table for table in after if after[table] != before[table]}
    assert changed == {"ruc", "registro_actividad"}
    record = records(db)[-1]
    assert record.usuario_id == org[TECNICO]
    assert record.detalle == {
        "valor_anterior": RUC_X,
        "valor_nuevo": RUC_2,
        "declaracion_responsable": organizations.CORRECTION_STATEMENT,
        "tenia_incidencias": True,
    }


def test_without_that_permission_nobody_waits_for_a_busy_client(
    connect, org, db, migrated_engine, used_ruc
):
    """Se rechaza antes de ocupar al cliente, y no con un «inténtalo de nuevo»."""
    device = connect(MOVIL, email(TECNICO))
    before = everything(db)
    db.rollback()
    with Session(migrated_engine) as holder:
        holder.execute(
            text("SELECT 1 FROM cliente_empresarial WHERE id = :id FOR UPDATE"),
            {"id": org["client"]},
        )
        answer = device.call("PATCH", f"/rucs/{used_ruc}", CORRECTION)
    assert code(answer) == (403, "SIN_AUTORIZACION")
    assert everything(db) == before


def test_the_permission_is_checked_again_after_waiting(
    org, db, migrated_engine, patient, used_ruc
):
    """Lo tenía al empezar, y se le retira mientras espera."""
    everyday = ["CLIENTES_CONSULTAR", "RUC_REGISTRAR_MODIFICAR"]
    allow_only(db, *everyday, WITH_HISTORY)
    actor = acting_as(migrated_engine, org[TECNICO])
    before = everything(db)["ruc"]
    db.rollback()
    (result,) = at_the_same_time(
        migrated_engine,
        lambda s: s.execute(
            text("SELECT 1 FROM cliente_empresarial WHERE id = :id FOR UPDATE"),
            {"id": org["client"]},
        ),
        refused(
            lambda s: organizations.change_ruc(
                s, actor, used_ruc, numero_ruc=RUC_2, confirma_correccion=True
            )
        ),
        meanwhile=lambda: allow_only(db, *everyday),
    )
    assert result is AccessDenied
    assert everything(db)["ruc"] == before


def test_the_other_rules_also_apply_with_incidents(admin, org, db, used_ruc):
    """El administrador no necesita el permiso, pero sí cumplir lo demás."""
    path = f"/rucs/{used_ruc}"
    assert code(admin.call("PATCH", path, {"numero_ruc": RUC_2})) == (
        400,
        "CORRECCION_SIN_CONFIRMAR",
    )
    taken = CORRECTION | {"numero_ruc": RUC_3}
    assert code(admin.call("PATCH", path, taken)) == (409, "RUC_DUPLICADO")
    for table, id in (("ruc", used_ruc), ("cliente_empresarial", org["client"])):
        deactivate(db, table, id)
        refused = admin.call("PATCH", path, CORRECTION)
        assert code(refused) == (409, "REGISTRO_INACTIVO"), table
        update(db, f"UPDATE {table} SET estado = true WHERE id = :id", id=id)
    assert admin.call("PATCH", path, CORRECTION).status_code == 200


@pytest.mark.parametrize("sent", [{}, {"confirma_correccion": False}])
def test_a_number_does_not_change_without_the_statement(admin, org, db, sent):
    before = everything(db)
    body = {"numero_ruc": RUC_2, "razon_social": "Otra"} | sent
    response = admin.call("PATCH", f"/rucs/{org['ruc']}", body)
    assert code(response) == (400, "CORRECCION_SIN_CONFIRMAR")
    assert organizations.CORRECTION_STATEMENT in response.json()["detail"]
    assert everything(db) == before


@pytest.mark.parametrize("value", ["true", 1, None])
def test_the_statement_must_be_exactly_true(admin, org, db, value):
    before = everything(db)
    body = CORRECTION | {"confirma_correccion": value}
    response = admin.call("PATCH", f"/rucs/{org['ruc']}", body)
    assert code(response) == (422, "DATOS_INVALIDOS")
    assert everything(db) == before


def test_sending_the_same_number_records_nothing(admin, org, db):
    before = everything(db)
    body = CORRECTION | {"numero_ruc": RUC_X}
    assert admin.call("PATCH", f"/rucs/{org['ruc']}", body).status_code == 200
    assert everything(db) == before


def test_without_its_record_the_number_does_not_change(admin, org, db, monkeypatch):
    monkeypatch.setattr(changes, "record_activity", lambda *_, **__: 1 / 0)
    before = everything(db)
    response = admin.call("PATCH", f"/rucs/{org['ruc']}", CORRECTION)
    assert code(response) == (500, "ERROR_INTERNO")
    assert everything(db) == before


# --- Registros inactivos ---


def test_an_inactive_client_is_read_only(admin, org, db):
    deactivate(db, "cliente_empresarial", org["client"])
    before = everything(db)
    for request in writes(org):
        assert code(admin.call(*request)) == (409, "REGISTRO_INACTIVO"), request
    assert everything(db) == before
    for request in reads(org):
        assert admin.call(*request).status_code == 200


def test_an_inactive_ruc_and_its_addresses_are_read_only(admin, org, db):
    deactivate(db, "ruc", org["ruc"])
    before = everything(db)
    for request in writes(org)[2:]:
        assert code(admin.call(*request)) == (409, "REGISTRO_INACTIVO"), request
    assert everything(db) == before
    # La dirección conserva su estado, pero no está activa mientras no lo esté su RUC.
    path = f"/rucs/{org['ruc']}/addresses"
    (address,) = admin.call("GET", path).json()["elementos"]
    assert address["activo"] is False
    assert admin.call("GET", path + "?activo=true").json()["total"] == 0
    assert admin.call("GET", path + "?activo=false").json()["total"] == 1


def test_an_inactive_address_cannot_be_changed(admin, org, db):
    deactivate(db, "direccion_ruc", org["address"])
    path = f"/addresses/{org['address']}"
    response = admin.call("PATCH", path, {"direccion": "Otra"})
    assert code(response) == (409, "REGISTRO_INACTIVO")


# --- Listas ---


def test_lists_have_pages_and_a_filter(admin, org, db):
    first = admin.call("GET", "/clients?por_pagina=1").json()
    second = admin.call("GET", "/clients?por_pagina=1&pagina=2").json()
    assert [first["elementos"][0]["nombre"], second["elementos"][0]["nombre"]] == [
        "Bodega Sol",
        "Ferretería Luna",
    ]
    assert first["total"] == second["total"] == 2

    deactivate(db, "cliente_empresarial", org["other_client"])
    deactivate(db, "ruc", org["ruc"])
    for path, id in (
        ("/clients", org["other_client"]),
        (f"/clients/{org['client']}/rucs", org["ruc"]),
    ):
        everyone = admin.call("GET", path).json()
        active = admin.call("GET", path + "?activo=true").json()
        inactive = admin.call("GET", path + "?activo=false").json()
        assert active["total"] + inactive["total"] == everyone["total"]
        assert [e["id"] for e in inactive["elementos"]] == [id]
        assert id not in [e["id"] for e in active["elementos"]]


# --- Quién puede hacer qué ---


def test_nothing_from_another_provider_is_visible(admin, connect, foreign, org, db):
    """Un registro ajeno y uno inexistente reciben exactamente la misma respuesta."""
    missing = dict.fromkeys(("client", "ruc", "address"), MISSING)
    devices = (admin, connect(MOVIL, email(TECNICO)))
    before = everything(db)
    for device in devices:
        for theirs, nobody in zip(
            reads(foreign) + writes(foreign),
            reads(missing) + writes(missing),
            strict=True,
        ):
            answer = device.call(*theirs)
            assert code(answer) == (403, "SIN_AUTORIZACION"), theirs
            assert answer.content == device.call(*nobody).content
        seen = {c["id"] for c in device.call("GET", "/clients").json()["elementos"]}
        assert seen == {org["client"], org["other_client"]}
    assert everything(db) == before


def test_a_manager_only_sees_their_own_company(connect, org, db):
    device = connect(MOVIL, email(JEFE))
    # Aunque alguien habilitara el permiso en la tabla, el límite se mantiene.
    update(
        db,
        "UPDATE permiso_rol SET permiso = :p WHERE rol = 'JEFE_MYPE'"
        " AND permiso = 'ASIGNACIONES_GESTIONAR'",
        p=Permiso.CLIENTES_MODIFICAR,
    )
    before = everything(db)

    listed = device.call("GET", "/clients").json()
    assert ([c["id"] for c in listed["elementos"]], listed["total"]) == (
        [org["client"]],
        1,
    )
    for request in reads(org):
        assert device.call(*request).status_code == 200
    others = {k: org["other_" + k] for k in ("client", "ruc", "address")}
    for request in [
        *reads(others),
        *writes(others),
        *writes(org),
        ("POST", "/clients", NEW_CLIENT),
    ]:
        assert code(device.call(*request)) == (403, "SIN_AUTORIZACION"), request
    assert everything(db) == before


def test_a_worker_has_no_access(connect, org, db):
    device = connect(MOVIL, email(TRABAJADOR))
    before = everything(db)
    for request in [
        ("GET", "/clients", None),
        ("POST", "/clients", NEW_CLIENT),
        *reads(org),
        *writes(org),
    ]:
        assert code(device.call(*request)) == (403, "SIN_AUTORIZACION"), request
    assert everything(db) == before


def test_each_operation_needs_its_own_permission(connect, org, db):
    """Cada permiso, junto a «Consultar», abre solo sus operaciones (T5)."""
    device = connect(MOVIL, email(TECNICO))
    name, new_ruc, business, number, new_address, address = writes(org)
    create = ("POST", "/clients", NEW_CLIENT)
    allowed = {
        Permiso.CLIENTES_REGISTRAR: [create],
        Permiso.CLIENTES_MODIFICAR: [name],
        Permiso.RUC_REGISTRAR_MODIFICAR: [
            ("POST", new_ruc[1], NEW_RUC | {"numero_ruc": "20444444444"}),
            business,
            number,
        ],
        Permiso.DIRECCIONES_REGISTRAR_MODIFICAR: [new_address, address],
    }
    for permiso, requests in allowed.items():
        others = [r for p, group in allowed.items() if p != permiso for r in group]
        # Sin «Consultar», ninguno de los demás tiene efecto.
        allow_only(db, permiso)
        for request in [*requests, *others, *reads(org), ("GET", "/clients", None)]:
            assert code(device.call(*request)) == (403, "SIN_AUTORIZACION"), request
        allow_only(db, permiso, Permiso.CLIENTES_CONSULTAR)
        for request in others:
            assert code(device.call(*request)) == (403, "SIN_AUTORIZACION"), request
        for request in requests:
            assert device.call(*request).status_code in (200, 201), request


# --- Operaciones simultáneas ---


def service_ruc(number):
    return organizations.NewRuc(number, "Ficticia S.A.C.", "Jr. Uno 1")


def register(user, name, number):
    return refused(
        lambda session: organizations.register_client(
            session,
            user,
            nombre=name,
            correo="a@b.example",
            telefono=None,
            ruc=service_ruc(number),
        )
    )


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        (("Igual", RUC_1), ("IGUAL", RUC_2), changes.DuplicateClient),
        (("Uno", RUC_1), ("Dos", RUC_1), changes.DuplicateRuc),
    ],
)
def test_two_people_registering_the_same(
    migrated_engine, people, db, patient, acting, first, second, expected
):
    """La segunda espera, y recibe un aviso claro cuando la primera termina."""

    def insert_first(session):
        connection = session.connection()
        client = insert(
            connection,
            "cliente_empresarial",
            empresa_proveedora_id=people["id"],
            nombre=first[0],
        )
        insert(
            connection,
            "ruc",
            empresa_proveedora_id=people["id"],
            cliente_empresarial_id=client,
            numero_ruc=first[1],
        )

    (result,) = at_the_same_time(
        migrated_engine, insert_first, register(acting[TECNICO], *second)
    )

    assert result is expected
    names = db.scalars(select(ClienteEmpresarial.nombre)).all()
    assert first[0] in names and second[0] not in names


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (
            "UPDATE cliente_empresarial SET estado = false WHERE id = :client",
            changes.InactiveRecord,
        ),
        ("UPDATE usuario SET estado = false WHERE id = :user", AccessDenied),
        ("UPDATE empresa_proveedora SET estado = false WHERE id = :id", AccessDenied),
    ],
    ids=["cliente", "usuario", "proveedora"],
)
def test_everything_is_checked_again_after_waiting(
    migrated_engine, org, db, patient, acting, change, expected
):
    values = {"client": org["client"], "user": org[TECNICO], "id": org["id"]}
    (result,) = at_the_same_time(
        migrated_engine,
        lambda session: session.execute(text(change), values),
        refused(
            lambda session: organizations.register_ruc(
                session, acting[TECNICO], org["client"], service_ruc(RUC_1)
            )
        ),
    )
    assert result is expected
    assert db.scalar(select(Ruc.id).where(Ruc.numero_ruc == RUC_1)) is None


def test_a_permission_removed_while_waiting_is_respected(
    migrated_engine, org, db, patient, acting
):
    def hold_client(session):
        session.execute(
            text("SELECT 1 FROM cliente_empresarial WHERE id = :id FOR UPDATE"),
            {"id": org["client"]},
        )

    def remove():
        with Session(migrated_engine) as session, session.begin():
            change_role_permission(
                session,
                org[ADMIN],
                rol=TECNICO,
                permiso=Permiso.CLIENTES_MODIFICAR,
                habilitado=False,
            )

    (result,) = at_the_same_time(
        migrated_engine,
        hold_client,
        refused(
            lambda session: organizations.change_client(
                session, acting[TECNICO], org["client"], {"nombre": "Otro"}
            )
        ),
        meanwhile=remove,
    )
    assert result is AccessDenied
    assert db.get_one(ClienteEmpresarial, org["client"]).nombre == "Bodega Sol"
    disabled = select(PermisoRol.permiso).where(~PermisoRol.habilitado)
    assert set(db.scalars(disabled)) == {
        Permiso.CLIENTES_MODIFICAR,
        Permiso.RUC_CORREGIR_CON_INCIDENCIAS,  # Así empieza siempre.
    }


def test_the_previous_number_is_the_real_one(
    migrated_engine, org, db, patient, acting
):
    """Dos correcciones a la vez: la auditoría encadena los valores."""

    def correct(number):
        return lambda session: organizations.change_ruc(
            session,
            acting[TECNICO],
            org["ruc"],
            numero_ruc=number,
            confirma_correccion=True,
        )

    def hold(session):
        session.execute(text("SELECT 1 FROM cliente_empresarial FOR UPDATE"))

    at_the_same_time(migrated_engine, hold, correct(RUC_1), correct(RUC_2))

    first, second = sorted(records(db), key=lambda r: r.id)
    assert first.detalle["valor_anterior"] == RUC_X
    assert second.detalle["valor_anterior"] == first.detalle["valor_nuevo"]
    db.rollback()
    assert db.get_one(Ruc, org["ruc"]).numero_ruc == second.detalle["valor_nuevo"]


HOLD = {
    "proveedora": "SELECT 1 FROM empresa_proveedora FOR UPDATE",
    "cliente": "SELECT 1 FROM cliente_empresarial FOR UPDATE",
    "usuario": "SELECT 1 FROM usuario FOR UPDATE",
    "ruc": "SELECT 1 FROM ruc FOR UPDATE",
}


@pytest.mark.parametrize("query", HOLD.values(), ids=HOLD)
def test_a_busy_row_is_reported_and_nothing_changes(
    admin, org, migrated_engine, db, monkeypatch, query
):
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.3)
    before = everything(db)
    request = ("PATCH", f"/rucs/{org['ruc']}", CORRECTION)
    with ThreadPoolExecutor(1) as executor, Session(migrated_engine) as holder:
        holder.execute(text(query))
        response = executor.submit(admin.call, *request).result(timeout=30)
        assert code(response) == (503, "CUENTA_OCUPADA")
    assert everything(db) == before


@pytest.mark.parametrize(
    ("released", "kept"),
    [("proveedora", "cliente"), ("cliente", "usuario"), ("usuario", "ruc")],
)
def test_all_the_waits_share_one_limit(
    admin, org, migrated_engine, monkeypatch, released, kept
):
    """Si una fila se libera casi al final, no empieza otro plazo para la siguiente."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 3)
    request = ("PATCH", f"/rucs/{org['ruc']}", CORRECTION)
    with (
        ThreadPoolExecutor(1) as executor,
        Session(migrated_engine) as first,
        Session(migrated_engine) as second,
    ):
        first.execute(text(HOLD[released]))
        second.execute(text(HOLD[kept]))
        start = time.monotonic()
        pending = executor.submit(admin.call, *request)
        wait_until_blocked(migrated_engine, "", pending)
        time.sleep(2.2 - (time.monotonic() - start))
        first.rollback()
        assert code(pending.result(timeout=30)) == (503, "CUENTA_OCUPADA")
        # Con un plazo por fila tardaría al menos 5 segundos.
        assert time.monotonic() - start < 4.2


def test_changes_to_different_clients_do_not_wait(admin, org, migrated_engine):
    with ThreadPoolExecutor(1) as executor, Session(migrated_engine) as holder:
        holder.execute(
            text("SELECT 1 FROM cliente_empresarial WHERE id = :id FOR UPDATE"),
            {"id": org["other_client"]},
        )
        request = ("PATCH", f"/clients/{org['client']}", {"nombre": "Otro"})
        response = executor.submit(admin.call, *request).result(timeout=30)
        assert response.status_code == 200


def test_a_foreign_client_never_uses_its_turn(admin, foreign, monkeypatch):
    """Nadie puede entorpecer a otra proveedora con peticiones que se rechazan."""
    monkeypatch.setattr(changes, "reserved", lambda *_: 1 / 0)
    for request in writes(foreign):
        assert code(admin.call(*request)) == (403, "SIN_AUTORIZACION"), request


def test_two_operations_waiting_for_each_other_end(
    admin, org, migrated_engine, db, monkeypatch
):
    """PostgreSQL cancela una. Si es la de la API, responde 503 y no guarda nada."""
    # Con un plazo largo, solo puede terminar porque PostgreSQL la cancela.
    monkeypatch.setattr(changes, "CHANGE_WAIT", 25)
    before = everything(db)
    request = ("PATCH", f"/clients/{org['client']}", {"nombre": "Ferretería Luna"})
    rename = text("UPDATE cliente_empresarial SET nombre = :name WHERE id = :id")
    with ThreadPoolExecutor(1) as executor, Session(migrated_engine) as other:
        other.execute(rename, {"name": "Temporal", "id": org["other_client"]})
        pending = executor.submit(admin.call, *request)
        wait_until_blocked(migrated_engine, "", pending)
        # La API empezó a esperar antes, así que PostgreSQL la cancela a ella.
        other.execute(rename, {"name": "x", "id": org["client"]})
        assert code(pending.result(timeout=30)) == (503, "CUENTA_OCUPADA")
        other.rollback()
    assert everything(db) == before
