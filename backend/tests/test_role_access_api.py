"""Qué puede hacer cada rol, según la tabla de access_matrix, en la API real."""

import re
from pathlib import Path

import pytest
from access_effects import perform
from access_matrix import (
    ACCESS,
    ACTORS,
    ADMIN,
    ALWAYS,
    CASES,
    CONSULTAR,
    DENIED,
    JEFE,
    PERMISSIONS,
    TECNICO,
    TRABAJADOR,
    USED_EMAIL,
    Actor,
    needs,
    permitted,
    reason,
)
from api_tools import Device, everything, update
from sqlalchemy import text

from app.models import Rol
from app.services.permissions import Permiso

# --- La tabla está completa ---


def test_the_table_covers_every_endpoint(app):
    """Un endpoint nuevo hace fallar esta prueba hasta que se decida quién lo usa."""
    found = {
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
        # Las de /auth solo afectan a la propia persona; /prueba es de las pruebas.
        if not path.startswith("/auth/") and path not in ("/health", "/prueba")
    }
    assert found == set(ACCESS)
    assert len(found) == 48


def test_the_table_uses_every_permission_and_no_other():
    for rol, permissions in PERMISSIONS.items():
        used = {needs(rol, *case) for case in CASES} - {None, ALWAYS}
        assert used == permissions, rol
    assert [len(p) for p in PERMISSIONS.values()] == [14, 3]
    # El trabajador no tiene permisos configurables ni gestiona nada.
    for (_, path), target in CASES:
        if needs(Rol.TRABAJADOR, (_, path), target) is not None:
            assert needs(Rol.TRABAJADOR, (_, path), target) == ALWAYS
            assert path.split("/")[1] in ("conversations", "incidents", "notifications")


def test_every_account_operation_is_decided_for_the_four_roles():
    for (_, path), targets in ACCESS.items():
        if path.startswith("/users/"):
            assert set(targets) == set(Rol), path


def test_the_table_does_not_depend_on_the_permissions_of_the_code():
    """Si usara las reglas del código, un error en ellas parecería correcto."""
    source = Path(__file__).with_name("access_matrix.py").read_text(encoding="utf-8")
    assert not re.search(r"services\.permissions|CONFIGURABLE|Permiso\b", source)


# --- El escenario es el previsto ---


def test_the_two_providers_have_the_same_records(world, db):
    query = text(
        "SELECT p.razon_social, count(DISTINCT c.id), count(DISTINCT r.id),"
        " count(DISTINCT d.id) FROM empresa_proveedora p"
        " JOIN cliente_empresarial c ON c.empresa_proveedora_id = p.id"
        " JOIN ruc r ON r.cliente_empresarial_id = c.id"
        " JOIN direccion_ruc d ON d.ruc_id = r.id GROUP BY 1 ORDER BY 1"
    )
    assert db.execute(query).all() == [("Marca-A", 2, 4, 6), ("Marca-B", 2, 4, 6)]
    assert len({world.id_of(actor) for actor in ACTORS}) == len(ACTORS) == 12


@pytest.mark.parametrize("actor", ACTORS, ids=str)
def test_every_person_of_the_scenario_can_use_the_api(world, actor):
    me = world.device(actor).me()
    assert me.status_code == 200
    assert (me.json()["id"], me.json()["rol"]) == (world.id_of(actor), actor.rol)


# --- Los permisos configurables, uno a uno ---

CONFIGURABLE = [(rol, p) for rol, group in PERMISSIONS.items() for p in sorted(group)]


def person(rol, provider="A"):
    return Actor(provider, rol, 0 if rol in (JEFE, TRABAJADOR) else None)


def check(world, db, device, actor, granted):
    """Funciona solo lo que la tabla permite con esos permisos, y nada más cambia."""
    allowed = [case for case in CASES if permitted(actor.rol, case, granted)]
    before = everything(db)
    for operation, target in CASES:
        if (operation, target) not in allowed:
            id = world.own(actor, target)
            answer = device.call(*world.request(actor, operation, id))
            assert reason(answer) == DENIED, (operation, target)
    assert everything(db) == before
    for case in allowed:
        perform(world, db, device, actor, case)


@pytest.mark.parametrize(("rol", "permiso"), CONFIGURABLE)
def test_with_only_one_permission(world, db, rol, permiso):
    """Permite lo suyo. El técnico conserva «Consultar», que tiene su propia prueba."""
    granted = {permiso, CONSULTAR} if rol == TECNICO else {permiso}
    update(
        db,
        "UPDATE permiso_rol SET habilitado = (permiso = ANY(:granted))"
        " WHERE rol = :rol AND empresa_proveedora_id = :id",
        granted=sorted(granted),
        rol=rol,
        id=world.providers["A"].id,
    )
    actor = person(rol)
    check(world, db, world.device(actor), actor, granted | {ALWAYS})


@pytest.mark.parametrize(("rol", "permiso"), CONFIGURABLE)
def test_without_one_permission(world, db, rol, permiso):
    """Quitarlo afecta a la petición siguiente, a ese rol y solo a su proveedora."""
    actor = person(rol)
    device = world.device(actor)
    body = {"rol": rol, "permiso": permiso, "habilitado": False}
    administrator = world.device(person(ADMIN))
    assert administrator.call("PATCH", "/permissions", body).status_code == 200

    granted = PERMISSIONS[rol] - {permiso} | {ALWAYS}
    if permiso == CONSULTAR:
        # Sin él, los demás permisos del técnico no tienen efecto. Se aprobó con el plan
        # de la Fase 4 (sección 11.2); el documento maestro solo dice que hace falta
        # para ver.
        # Atender incidencias no depende de «Consultar» (5.5, v3.16).
        granted = {ALWAYS}
    check(world, db, device, actor, granted)

    # El mismo rol en la otra proveedora, y el otro rol en la misma, lo conservan.
    others = [person(rol, "B")]
    others += [person(r) for r in PERMISSIONS if r != rol and permiso in PERMISSIONS[r]]
    for other in others:
        cases = [case for case in CASES if needs(other.rol, *case) == permiso]
        assert cases
        device = world.device(other)
        for case in cases:
            perform(world, db, device, other, case)


@pytest.mark.parametrize("actor", [a for a in ACTORS if a.rol != TRABAJADOR], ids=str)
def test_only_the_administrator_corrects_the_email_of_a_used_account(world, db, actor):
    """La tabla general usa cuentas sin estrenar; aquí, las mismas ya usadas (10.5)."""
    operation = ("POST", "/users/{id}/email-correction")
    update(db, "UPDATE usuario SET debe_cambiar_contrasena = false")
    device = world.device(actor)
    before = everything(db)
    for target, by in USED_EMAIL.items():
        if actor.rol in by:
            continue
        request = world.request(actor, operation, world.own(actor, target))
        assert reason(device.call(*request)) == DENIED, target
    assert everything(db) == before
    for target, by in USED_EMAIL.items():
        if actor.rol in by:
            perform(world, db, device, actor, (operation, target))


# --- Límites que no se pueden cambiar ---


def test_the_limits_of_a_role_are_not_configurable(world, db):
    """Ni el administrador puede ampliar un rol ni recortar el suyo (5.5)."""
    device = world.device(person(ADMIN))
    before, refused = everything(db), 0
    for rol in Rol:
        for permiso in Permiso:
            if permiso in PERMISSIONS.get(rol, ()):
                continue
            for value in (True, False):
                body = {"rol": rol, "permiso": permiso, "habilitado": value}
                answer = device.call("PATCH", "/permissions", body)
                assert reason(answer) == (400, "PERMISO_NO_CONFIGURABLE"), body
            refused += 1
    assert refused == 68 - 17
    assert everything(db) == before


@pytest.mark.parametrize("rol", [TECNICO, JEFE, TRABAJADOR])
def test_rows_written_by_mistake_do_not_extend_a_role(world, db, rol):
    """Aunque la base diga que lo tiene todo, el rol no pasa de sus límites."""
    update(
        db,
        "INSERT INTO permiso_rol (empresa_proveedora_id, rol, permiso, habilitado)"
        " SELECT :id, :rol, p, true FROM unnest(CAST(:all AS text[])) p"
        " ON CONFLICT DO NOTHING",
        id=world.providers["A"].id,
        rol=rol,
        all=[*Permiso],
    )
    assert db.scalar(
        text(
            "SELECT count(*) FROM permiso_rol"
            " WHERE rol = :rol AND empresa_proveedora_id = :id AND habilitado"
        ),
        {"rol": rol, "id": world.providers["A"].id},
    ) == len(Permiso)
    actor = person(rol)
    granted = PERMISSIONS.get(rol, set()) | {ALWAYS}
    check(world, db, world.device(actor), actor, granted)


# --- Quién no puede usar nada ---

OWN = [
    ("GET", "/auth/sessions", None),
    ("POST", "/auth/sessions/close-others", None),
    ("POST", "/auth/sessions/00000000-0000-4000-8000-000000000000/close", None),
    (
        "POST",
        "/auth/username",
        {"nombre_usuario": "otro.nombre", "contrasena_actual": "Ficticia-1"},
    ),
]


def every_request(world, actor):
    """Todas las operaciones, sobre registros propios, y las de la propia cuenta."""
    for operation, target in CASES:
        yield world.request(actor, operation, world.own(actor, target))
    yield from OWN


def test_nothing_works_without_a_session(world, db):
    device, before = Device(world.app, "MOVIL"), everything(db)
    for request in every_request(world, person(ADMIN)):
        assert reason(device.call(*request)) == (401, "SESION_INVALIDA"), request
    assert everything(db) == before


@pytest.mark.parametrize("rol", Rol)
def test_a_temporary_password_only_allows_to_change_it(world, db, rol):
    actor = person(rol)
    device = world.device(actor)
    update(
        db,
        "UPDATE usuario SET debe_cambiar_contrasena = true WHERE id = :id",
        id=world.id_of(actor),
    )
    before = everything(db)
    for request in every_request(world, actor):
        assert reason(device.call(*request)) == (403, "CONTRASENA_TEMPORAL"), request
    assert everything(db) == before
    assert device.me().status_code == 200


SUSPENDED = [
    *(("usuario", rol) for rol in Rol),
    *(("cliente_empresarial", rol) for rol in (JEFE, TRABAJADOR)),
    *(("empresa_proveedora", rol) for rol in Rol),
]


@pytest.mark.parametrize(("table", "rol"), SUSPENDED)
def test_a_suspended_account_or_organization_has_no_access(world, db, table, rol):
    """Desde la petición siguiente, con la sesión todavía abierta (5.4)."""
    actor = person(rol)
    provider = world.providers["A"]
    id = {
        "usuario": world.id_of(actor),
        "cliente_empresarial": provider.companies[0].client,
        "empresa_proveedora": provider.id,
    }[table]
    device = world.device(actor)
    # Quien no depende de lo suspendido sigue trabajando.
    others = [person(rol, "B")]
    if table == "cliente_empresarial":
        others += [Actor("A", rol, 1), person(ADMIN)]
    others = {other: world.device(other) for other in others}
    update(db, f"UPDATE {table} SET estado = false WHERE id = :id", id=id)

    before = everything(db)
    for request in [*every_request(world, actor), ("GET", "/auth/me", None)]:
        assert reason(device.call(*request)) == (401, "SESION_INVALIDA"), request
    assert everything(db) == before
    for other, theirs in others.items():
        assert theirs.me().status_code == 200, other
