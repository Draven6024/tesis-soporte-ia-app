"""Consultar y cambiar los permisos por rol, por HTTP y con PostgreSQL real."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from api_tools import MOVIL, PC, code, update
from integrity_tools import RUC_B, create_provider, email, wait_until_blocked
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models import PermisoRol, RegistroActividad, Rol
from app.services import changes
from app.services.permissions import (
    CONFIGURABLE,
    AccessDenied,
    Permiso,
    require_permission,
)

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
PATH = "/permissions"
ADDRESSES = Permiso.ASIGNACIONES_GESTIONAR
WITH_HISTORY = Permiso.RUC_CORREGIR_CON_INCIDENCIAS


@pytest.fixture
def admin(connect):
    return connect(PC, email(ADMIN))


def values(device):
    response = device.call("GET", PATH)
    assert response.status_code == 200
    return {(p["rol"], p["permiso"]): p["habilitado"] for p in response.json()}


def disabled(device):
    return [key for key, enabled in values(device).items() if not enabled]


def change(device, permiso=ADDRESSES, habilitado=False, rol=TECNICO):
    body = {"rol": rol, "permiso": permiso, "habilitado": habilitado}
    return device.call("PATCH", PATH, body)


def records(db):
    db.rollback()
    return db.scalars(select(RegistroActividad)).all()


def test_the_administrator_sees_every_configurable_permission(admin):
    found = admin.call("GET", PATH).json()

    assert len(found) == 17
    # El único que empieza deshabilitado (M8).
    assert values(admin) == {
        (r, p): p != WITH_HISTORY for r in CONFIGURABLE for p in CONFIGURABLE[r]
    }
    # Siempre en el mismo orden, para que la pantalla no cambie al consultarla otra vez.
    assert found == admin.call("GET", PATH).json()


def test_a_change_applies_to_the_next_request_and_is_recorded(
    admin, people, db, migrated_engine
):
    client = {"cliente_empresarial_id": people["client"]}
    with Session(migrated_engine) as session:
        require_permission(session, people[TECNICO], ADDRESSES, **client)
    before = values(admin)

    response = change(admin)

    assert response.status_code == 200
    assert response.json() == {
        "rol": "TECNICO",
        "permiso": "ASIGNACIONES_GESTIONAR",
        "habilitado": False,
    }
    changed = {key for key, enabled in values(admin).items() if enabled != before[key]}
    # El mismo permiso del jefe no cambia.
    assert changed == {("TECNICO", "ASIGNACIONES_GESTIONAR")}
    with Session(migrated_engine) as session, pytest.raises(AccessDenied):
        require_permission(session, people[TECNICO], ADDRESSES, **client)

    (record,) = records(db)
    assert (record.accion, record.usuario_id) == ("PERMISO_MODIFICADO", people[ADMIN])
    assert record.empresa_proveedora_id == people["id"]
    assert record.detalle["valor_anterior"] is True
    assert record.detalle["valor_nuevo"] is False


def test_repeating_a_change_records_nothing(admin, db):
    assert change(admin, habilitado=True).status_code == 200
    assert records(db) == []


@pytest.mark.parametrize("rol", [TECNICO, JEFE, TRABAJADOR])
def test_only_the_administrator_has_access(connect, db, rol):
    device = connect(MOVIL, email(rol))

    assert code(device.call("GET", PATH)) == (403, "SIN_AUTORIZACION")
    assert code(change(device, habilitado=False)) == (403, "SIN_AUTORIZACION")
    assert records(db) == []
    off = select(PermisoRol.permiso).where(~PermisoRol.habilitado)
    assert db.scalars(off).all() == [WITH_HISTORY]


def test_each_provider_has_its_own_permissions(admin, migrated_engine, db, people):
    with Session(migrated_engine) as session, session.begin():
        other = create_provider(session, "b", RUC_B)
        session.execute(
            text(
                "UPDATE permiso_rol SET habilitado = false"
                " WHERE empresa_proveedora_id = :id"
                " AND (rol, permiso) <> ('JEFE_MYPE', :kept)"
            ),
            {"id": other["id"], "kept": ADDRESSES},
        )

    assert disabled(admin) == [(TECNICO, WITH_HISTORY)]
    # No se puede indicar otra proveedora: el campo se ignora.
    body = {"rol": "JEFE_MYPE", "permiso": ADDRESSES, "habilitado": False}
    admin.call("PATCH", PATH, body | {"empresa_proveedora_id": other["id"]})
    assert values(admin)["JEFE_MYPE", ADDRESSES] is False
    # En la otra proveedora ese permiso sigue habilitado, y es el único.
    db.rollback()
    enabled = select(PermisoRol.rol, PermisoRol.permiso).where(
        PermisoRol.empresa_proveedora_id == other["id"], PermisoRol.habilitado
    )
    assert db.execute(enabled).all() == [("JEFE_MYPE", ADDRESSES)]
    (record,) = records(db)
    assert record.empresa_proveedora_id == people["id"]


@pytest.mark.parametrize(
    ("rol", "permiso"),
    [
        (ADMIN, Permiso.PERMISOS_GESTIONAR),
        (TECNICO, Permiso.TECNICOS_GESTIONAR),
        (TECNICO, Permiso.ENLACES_RECUPERACION_GENERAR),
        (JEFE, Permiso.CLIENTES_REGISTRAR),
        (TRABAJADOR, ADDRESSES),
    ],
)
def test_the_limits_of_each_role_cannot_be_changed(admin, db, rol, permiso):
    for enabled in (True, False):
        response = change(admin, permiso, enabled, rol)
        assert code(response) == (400, "PERMISO_NO_CONFIGURABLE")
    assert records(db) == []


@pytest.mark.parametrize(
    "wrong",
    [{"rol": "OTRO"}, {"permiso": "OTRO"}, {"habilitado": "off"}, {"habilitado": None}],
)
def test_invalid_data_is_refused(admin, db, wrong):
    body = {"rol": "TECNICO", "permiso": ADDRESSES, "habilitado": False} | wrong
    assert code(admin.call("PATCH", PATH, body)) == (422, "DATOS_INVALIDOS")
    assert records(db) == []


def test_a_missing_or_unknown_row_is_shown_as_it_works(admin, db):
    """Lo que se muestra coincide con lo que se aplica."""
    update(
        db,
        "DELETE FROM permiso_rol WHERE rol = 'JEFE_MYPE' AND permiso = :p",
        p=ADDRESSES,
    )
    update(
        db,
        "UPDATE permiso_rol SET permiso = 'OTRO' WHERE rol = 'TECNICO'"
        " AND permiso = :p",
        p=ADDRESSES,
    )

    found = values(admin)

    assert len(found) == 17
    assert {key for key, enabled in found.items() if not enabled} == {
        ("JEFE_MYPE", ADDRESSES),
        ("TECNICO", ADDRESSES),
        ("TECNICO", WITH_HISTORY),
    }


HOLD = {
    "proveedora": "SELECT 1 FROM empresa_proveedora FOR UPDATE",
    "administrador": "SELECT 1 FROM usuario FOR UPDATE",
    "permiso": "SELECT 1 FROM permiso_rol FOR UPDATE",
}


@pytest.mark.parametrize("query", HOLD.values(), ids=HOLD)
def test_a_busy_row_is_reported_and_nothing_changes(
    admin, migrated_engine, db, monkeypatch, query
):
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.3)
    with ThreadPoolExecutor(1) as executor, Session(migrated_engine) as holder:
        holder.execute(text(query))
        response = executor.submit(change, admin).result(timeout=30)
        assert code(response) == (503, "CUENTA_OCUPADA")

    assert records(db) == []
    assert disabled(admin) == [(TECNICO, WITH_HISTORY)]


@pytest.mark.parametrize(
    ("released", "kept"), [("proveedora", "administrador"), ("administrador", "permiso")]
)
def test_all_the_waits_share_one_limit(
    admin, migrated_engine, monkeypatch, released, kept
):
    """Si una fila se libera casi al final, no empieza otro plazo para la siguiente."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 3)
    with (
        ThreadPoolExecutor(1) as executor,
        Session(migrated_engine) as first,
        Session(migrated_engine) as second,
    ):
        first.execute(text(HOLD[released]))
        second.execute(text(HOLD[kept]))
        start = time.monotonic()
        pending = executor.submit(change, admin)
        wait_until_blocked(migrated_engine, "", pending)
        time.sleep(2.2 - (time.monotonic() - start))
        first.rollback()
        assert code(pending.result(timeout=30)) == (503, "CUENTA_OCUPADA")
        # Con un plazo por fila tardaría al menos 5 segundos.
        assert time.monotonic() - start < 4.2
