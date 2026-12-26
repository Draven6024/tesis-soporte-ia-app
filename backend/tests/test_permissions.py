"""Permisos por rol: quién puede hacer qué, quién puede cambiarlo y qué se anota."""

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from integrity_tools import RUC_A, RUC_B, TOO_LONG, delete_all_rows, insert
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.models import PermisoRol, RegistroActividad, Rol, Usuario
from app.services import permissions
from app.services.permissions import (
    ADMIN_ONLY,
    CONFIGURABLE,
    PROVIDER_WIDE,
    AccessDenied,
    Permiso,
    PermissionNotConfigurable,
    PermissionsNotInitialized,
    change_role_permission,
    create_default_permissions,
    require_permission,
)

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol

# Se escriben aquí, y no se toman del código, para detectar cambios en la lista aprobada
# (documento maestro, sección 5.5).
TECHNICIAN_PERMISSIONS = {
    "CLIENTES_CONSULTAR",
    "CLIENTES_REGISTRAR",
    "CLIENTES_MODIFICAR",
    "CLIENTES_CAMBIAR_ESTADO",
    "RUC_REGISTRAR_MODIFICAR",
    "RUC_CAMBIAR_ESTADO",
    "DIRECCIONES_REGISTRAR_MODIFICAR",
    "DIRECCIONES_CAMBIAR_ESTADO",
    "JEFES_REGISTRAR_MODIFICAR",
    "JEFES_CAMBIAR_ESTADO",
    "TRABAJADORES_REGISTRAR_MODIFICAR",
    "TRABAJADORES_CAMBIAR_ESTADO",
    "ASIGNACIONES_GESTIONAR",
}
MANAGER_PERMISSIONS = {
    "TRABAJADORES_REGISTRAR_MODIFICAR",
    "TRABAJADORES_CAMBIAR_ESTADO",
    "ASIGNACIONES_GESTIONAR",
}
ADMIN_PERMISSIONS = {
    "PERMISOS_GESTIONAR",
    "TECNICOS_GESTIONAR",
    "ENLACES_RECUPERACION_GENERAR",
}

# El permiso que cambian las pruebas a las que les da igual cuál.
CHANGE = {"rol": TECNICO, "permiso": Permiso.RUC_CAMBIAR_ESTADO}
ALL_CONFIGURABLE = [(rol, p) for rol, group in CONFIGURABLE.items() for p in group]


def create_provider(session, label, ruc):
    """Proveedora con dos clientes y un usuario de cada rol en el primero."""
    connection = session.connection()
    provider = insert(connection, "empresa_proveedora", ruc=ruc)
    client, other_client = (
        insert(
            connection,
            "cliente_empresarial",
            empresa_proveedora_id=provider,
            nombre=name,
        )
        for name in ("Bodega Sol", "Ferretería Luna")
    )

    def create_user(rol, number=1):
        staff = rol in (ADMIN, TECNICO)
        owner = (
            {"empresa_proveedora_id": provider}
            if staff
            else {"cliente_empresarial_id": client}
        )
        email = f"{rol}.{number}@{label}.example"
        return insert(connection, "usuario", rol=rol, correo=email, **owner)

    users = {rol: create_user(rol) for rol in Rol}
    second_admin = create_user(ADMIN, 2)
    create_default_permissions(session, provider)
    return users | {
        "id": provider,
        "client": client,
        "other_client": other_client,
        "second_admin": second_admin,
    }


@pytest.fixture
def session(connection):
    """Sesión cuyos cambios se deshacen, aunque la prueba los confirme."""
    # Con una transacción ya abierta en la conexión, los commit() de la sesión solo
    # confirman un punto intermedio.
    connection.begin()
    with Session(connection, join_transaction_mode="create_savepoint") as session:
        yield session


@pytest.fixture
def a(session):
    return create_provider(session, "a", RUC_A)


@pytest.fixture
def b(session, a):
    return create_provider(session, "b", RUC_B)


def allowed(session, provider, user, permiso, client="client"):
    """Si el usuario puede ejercer el permiso, sobre un cliente si hace falta."""
    target = None if permiso in PROVIDER_WIDE else provider[client]
    try:
        require_permission(session, user, permiso, cliente_empresarial_id=target)
    except AccessDenied:
        return False
    return True


def granted(session, provider, rol):
    return {p for p in Permiso if allowed(session, provider, provider[rol], p)}


def audit(session):
    query = select(RegistroActividad).order_by(RegistroActividad.id)
    return session.scalars(query).all()


def state(session):
    """Todos los permisos guardados y cuántas anotaciones hay."""
    query = select(PermisoRol.id, PermisoRol.habilitado).order_by(PermisoRol.id)
    entries = session.scalar(select(func.count()).select_from(RegistroActividad))
    return session.execute(query).all(), entries


@contextmanager
def unchanged(session):
    before = state(session)
    yield
    assert state(session) == before


# --- Catálogo y valores por defecto ---


def test_catalog_is_the_approved_one():
    assert CONFIGURABLE == {
        TECNICO: TECHNICIAN_PERMISSIONS,
        JEFE: MANAGER_PERMISSIONS,
        TRABAJADOR: set(),
    }
    assert ADMIN_ONLY == ADMIN_PERMISSIONS
    assert set(Permiso) == TECHNICIAN_PERMISSIONS | ADMIN_PERMISSIONS


def test_new_providers_start_with_everything_enabled(session, a):
    rows = session.scalars(select(PermisoRol)).all()

    assert {(r.rol, r.permiso) for r in rows} == set(ALL_CONFIGURABLE)
    assert len(rows) == 16
    assert all(r.habilitado and r.empresa_proveedora_id == a["id"] for r in rows)


def test_permissions_of_each_role(session, a):
    assert granted(session, a, ADMIN) == set(Permiso)
    assert granted(session, a, TECNICO) == TECHNICIAN_PERMISSIONS
    assert granted(session, a, JEFE) == MANAGER_PERMISSIONS
    assert granted(session, a, TRABAJADOR) == set()


# --- Permisos vigentes ---


@pytest.mark.parametrize(("rol", "permiso"), ALL_CONFIGURABLE)
def test_each_permission_is_independent(session, a, rol, permiso):
    before = {r: granted(session, a, r) for r in Rol}

    target = {"rol": rol, "permiso": permiso}
    change_role_permission(session, a[ADMIN], **target, habilitado=False)

    # Sin consultar clientes, los demás permisos del técnico no tienen efecto.
    lost = before[rol] if permiso == "CLIENTES_CONSULTAR" else {permiso}
    assert granted(session, a, rol) == before[rol] - lost
    # Ni siquiera cambia el mismo permiso de otro rol.
    for other in set(Rol) - {rol}:
        assert granted(session, a, other) == before[other]

    change_role_permission(session, a[ADMIN], **target, habilitado=True)
    assert granted(session, a, rol) == before[rol]


def test_a_missing_permission_is_denied(session, a):
    session.execute(text("DELETE FROM permiso_rol WHERE permiso LIKE 'RUC%'"))

    assert not allowed(session, a, a[TECNICO], Permiso.RUC_CAMBIAR_ESTADO)
    assert allowed(session, a, a[TECNICO], Permiso.CLIENTES_MODIFICAR)
    # No se da por bueno al cambiarlo: la proveedora está incompleta.
    with unchanged(session), pytest.raises(PermissionsNotInitialized):
        change_role_permission(session, a[ADMIN], **CHANGE, habilitado=True)


def test_rows_written_by_mistake_grant_nothing(session, a):
    """La base admite cualquier nombre de permiso; el código, solo los aprobados."""
    for rol, permiso in [
        (TECNICO, Permiso.PERMISOS_GESTIONAR),
        (JEFE, Permiso.CLIENTES_CONSULTAR),
        (TRABAJADOR, Permiso.TRABAJADORES_CAMBIAR_ESTADO),
    ]:
        insert(
            session.connection(),
            "permiso_rol",
            empresa_proveedora_id=a["id"],
            rol=rol,
            permiso=permiso,
        )
        assert not allowed(session, a, a[rol], permiso)


@pytest.mark.parametrize("permiso", sorted(set(Permiso) - PROVIDER_WIDE))
def test_forgetting_the_client_is_an_error(session, a, permiso):
    with pytest.raises(ValueError, match="cliente"):
        require_permission(session, a[ADMIN], permiso)


# --- Aislamiento ---


def test_staff_reach_every_client_of_their_provider_only(session, a, b):
    permiso = Permiso.TRABAJADORES_CAMBIAR_ESTADO

    for rol in (ADMIN, TECNICO):
        assert allowed(session, a, a[rol], permiso)
        assert allowed(session, a, a[rol], permiso, "other_client")
        assert not allowed(session, b, a[rol], permiso)
        assert allowed(session, b, b[rol], permiso)


def test_managers_reach_only_their_own_company(session, a, b):
    for permiso in CONFIGURABLE[JEFE]:
        assert allowed(session, a, a[JEFE], permiso)
        assert not allowed(session, a, a[JEFE], permiso, "other_client")
        assert not allowed(session, b, a[JEFE], permiso)


def test_optional_client_is_checked_too(session, a, b):
    def consult(client):
        return require_permission(
            session,
            a[TECNICO],
            Permiso.CLIENTES_CONSULTAR,
            cliente_empresarial_id=client,
        )

    assert consult(a["client"])
    # Uno ajeno y uno inexistente dan el mismo error: no se revela cuál existe.
    messages = set()
    for client in (b["client"], b["client"] + 1000):
        with pytest.raises(AccessDenied) as caught:
            consult(client)
        messages.add(str(caught.value))
    assert len(messages) == 1


def test_access_tells_the_scope_of_the_user(session, a):
    permiso = Permiso.ASIGNACIONES_GESTIONAR
    target = {"cliente_empresarial_id": a["client"]}

    technician = require_permission(session, a[TECNICO], permiso, **target)
    manager = require_permission(session, a[JEFE], permiso, **target)

    assert technician.empresa_proveedora_id == manager.empresa_proveedora_id == a["id"]
    assert technician.cliente_empresarial_id is None
    assert manager.cliente_empresarial_id == a["client"]


def test_changes_affect_only_the_provider_of_the_administrator(session, a, b):
    # Empieza la segunda: sus filas se guardaron después. Si no se filtrara por
    # proveedora, se encontrarían antes las de la primera.
    for provider, other in ((b, a), (a, b)):
        before = granted(session, other, TECNICO)

        change_role_permission(session, provider[ADMIN], **CHANGE, habilitado=False)

        assert CHANGE["permiso"] not in granted(session, provider, TECNICO)
        assert granted(session, other, TECNICO) == before
        assert audit(session)[-1].empresa_proveedora_id == provider["id"]
        change_role_permission(session, provider[ADMIN], **CHANGE, habilitado=True)


# --- Quién puede cambiar los permisos y cuáles ---


@pytest.mark.parametrize("rol", [TECNICO, JEFE, TRABAJADOR])
def test_only_administrators_change_permissions(session, a, rol):
    for value in (False, True):
        with unchanged(session), pytest.raises(AccessDenied):
            change_role_permission(session, a[rol], **CHANGE, habilitado=value)


def test_unknown_users_are_denied(session, a):
    unknown = max(a.values()) + 1000

    assert not allowed(session, a, unknown, Permiso.CLIENTES_CONSULTAR)
    with unchanged(session), pytest.raises(AccessDenied):
        change_role_permission(session, unknown, **CHANGE, habilitado=False)


NOT_CONFIGURABLE = [
    (rol, p) for rol in Rol for p in Permiso if p not in CONFIGURABLE.get(rol, ())
]


@pytest.mark.parametrize("value", [True, False])
def test_fixed_and_forbidden_permissions_cannot_be_changed(session, a, value):
    """Incluye todos los del administrador y los límites de cada rol."""
    assert len(NOT_CONFIGURABLE) == 16 * 4 - 16

    before = {rol: granted(session, a, rol) for rol in Rol}
    with unchanged(session):
        for rol, permiso in NOT_CONFIGURABLE:
            with pytest.raises(PermissionNotConfigurable):
                change_role_permission(
                    session, a[ADMIN], rol=rol, permiso=permiso, habilitado=value
                )
    assert {rol: granted(session, a, rol) for rol in Rol} == before


# --- Cuentas suspendidas ---


def set_active(session, table, row_id, value):
    query = text(f"UPDATE {table} SET estado = :value WHERE id = :id")
    session.execute(query, {"value": value, "id": row_id})


@pytest.mark.parametrize("rol", [ADMIN, TECNICO, JEFE])
def test_inactive_users_can_do_nothing(session, a, rol):
    before = granted(session, a, rol)
    # La sesión ya tiene al usuario en memoria, todavía activo.
    assert session.get(Usuario, a[rol]).estado

    set_active(session, "usuario", a[rol], False)

    assert granted(session, a, rol) == set()
    with unchanged(session), pytest.raises(AccessDenied):
        change_role_permission(session, a[rol], **CHANGE, habilitado=False)
    set_active(session, "usuario", a[rol], True)
    assert granted(session, a, rol) == before


def test_an_inactive_client_suspends_its_users_but_not_support(session, a):
    set_active(session, "cliente_empresarial", a["client"], False)

    assert granted(session, a, JEFE) == set()
    # El personal de soporte sigue llegando al cliente: debe poder reactivarlo.
    assert granted(session, a, TECNICO) == TECHNICIAN_PERMISSIONS
    assert granted(session, a, ADMIN) == set(Permiso)


def test_an_inactive_provider_suspends_everyone(session, a, b):
    set_active(session, "empresa_proveedora", a["id"], False)

    assert all(granted(session, a, rol) == set() for rol in Rol)
    with unchanged(session), pytest.raises(AccessDenied):
        change_role_permission(session, a[ADMIN], **CHANGE, habilitado=False)
    assert granted(session, b, TECNICO) == TECHNICIAN_PERMISSIONS


# --- Auditoría ---


def test_each_change_is_recorded_completely(session, a):
    assert change_role_permission(session, a[ADMIN], **CHANGE, habilitado=False)
    assert change_role_permission(session, a["second_admin"], **CHANGE, habilitado=True)

    row_id = session.scalar(select(PermisoRol.id).filter_by(**CHANGE))
    first, second = audit(session)
    expected = [(first, a[ADMIN], False), (second, a["second_admin"], True)]
    for entry, user, new in expected:
        assert entry.empresa_proveedora_id == a["id"]
        assert entry.usuario_id == user
        assert entry.accion == "PERMISO_MODIFICADO"
        assert (entry.entidad, entry.entidad_id) == ("permiso_rol", row_id)
        assert entry.detalle == {
            "rol": "TECNICO",
            "permiso": "RUC_CAMBIAR_ESTADO",
            "valor_anterior": not new,
            "valor_nuevo": new,
        }
    assert first.fecha_hora < second.fecha_hora


def test_repeating_a_value_records_nothing(session, a):
    with unchanged(session):
        assert not change_role_permission(session, a[ADMIN], **CHANGE, habilitado=True)

    assert change_role_permission(session, a[ADMIN], **CHANGE, habilitado=False)
    with unchanged(session):
        for user in (a[ADMIN], a["second_admin"]):
            assert not change_role_permission(session, user, **CHANGE, habilitado=False)
    assert len(audit(session)) == 1


def test_without_a_record_there_is_no_change(session, a, monkeypatch):
    """Aunque quien llama capture el error y confirme, no queda el cambio solo."""

    def fail_in_python(*args, **kwargs):
        raise RuntimeError("fallo ficticio")

    real = permissions.record_activity

    def fail_in_postgresql(session, **values):
        real(session, **values | {"entidad": "x" * 51})

    for failure, error in [
        (fail_in_python, RuntimeError),
        (fail_in_postgresql, DBAPIError),
    ]:
        monkeypatch.setattr(permissions, "record_activity", failure)
        with unchanged(session):
            with pytest.raises(error) as caught:
                change_role_permission(session, a[ADMIN], **CHANGE, habilitado=False)
            session.commit()
        if error is DBAPIError:
            assert caught.value.orig.sqlstate == TOO_LONG


# --- Con datos guardados: transacciones reales y operaciones simultáneas ---


@pytest.fixture
def saved(migrated_engine, database_lock):
    try:
        with Session(migrated_engine) as session, session.begin():
            data = create_provider(session, "a", RUC_A)
        yield data
    finally:
        if not database_lock.lost:
            delete_all_rows(migrated_engine)


def saved_state(engine):
    with Session(engine) as session:
        return state(session)


def test_the_change_and_its_record_are_saved_or_discarded_together(
    migrated_engine, saved
):
    before = saved_state(migrated_engine)
    with Session(migrated_engine) as session:
        assert change_role_permission(session, saved[ADMIN], **CHANGE, habilitado=False)
        # Nadie más ve nada todavía.
        assert saved_state(migrated_engine) == before
        session.rollback()
        assert saved_state(migrated_engine) == before

        assert change_role_permission(session, saved[ADMIN], **CHANGE, habilitado=False)
        session.commit()
    rows, entries = saved_state(migrated_engine)
    assert [enabled for _, enabled in rows].count(False) == entries == 1


def test_a_change_applies_to_sessions_already_open(migrated_engine, saved):
    with Session(migrated_engine) as technician, Session(migrated_engine) as admin:
        # Tiene los permisos en memoria y su transacción sigue abierta.
        assert len(technician.scalars(select(PermisoRol)).all()) == 16
        assert allowed(technician, saved, saved[TECNICO], CHANGE["permiso"])

        change_role_permission(admin, saved[ADMIN], **CHANGE, habilitado=False)
        assert allowed(technician, saved, saved[TECNICO], CHANGE["permiso"])
        admin.commit()
        assert not allowed(technician, saved, saved[TECNICO], CHANGE["permiso"])


def wait_until_blocked(engine, name):
    """Espera a que la conexión con ese nombre se detenga en un bloqueo."""
    query = text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE wait_event_type = 'Lock' AND application_name = :name"
    )
    deadline = time.monotonic() + 8
    with engine.connect() as monitor:
        while not monitor.scalar(query, {"name": name}):
            monitor.rollback()
            assert time.monotonic() < deadline, f"{name} no llegó a esperar"
            time.sleep(0.05)


def run_while_waiting(engine, first, second):
    """Ejecuta first sin confirmar, espera a que second se bloquee y confirma first.

    Devuelve el resultado de second o relanza su error.
    """

    def run_second():
        with Session(engine) as session, session.begin():
            # Lo que ya tenga en memoria no debe influir. Hay que conservarlo en una
            # variable: SQLAlchemy olvida los objetos que nadie usa.
            in_memory = session.scalars(select(PermisoRol)).all()
            assert in_memory
            session.execute(text("SET LOCAL lock_timeout = '10s'"))
            session.execute(text("SET LOCAL application_name = 'segunda'"))
            result = second(session)
            del in_memory
            return result

    with ThreadPoolExecutor(1) as executor, Session(engine) as session:
        first(session)
        future = executor.submit(run_second)
        wait_until_blocked(engine, "segunda")
        session.commit()
        return future.result(timeout=15)


def change(user, value):
    return lambda s: change_role_permission(s, user, **CHANGE, habilitado=value)


def test_two_administrators_making_the_same_change_record_it_once(
    migrated_engine, saved
):
    admins = saved[ADMIN], saved["second_admin"]

    assert not run_while_waiting(migrated_engine, *(change(u, False) for u in admins))

    with Session(migrated_engine) as session:
        assert [e.usuario_id for e in audit(session)] == [saved[ADMIN]]


def test_opposite_changes_record_the_real_previous_value(migrated_engine, saved):
    first, second = saved[ADMIN], saved["second_admin"]

    # El permiso empieza habilitado: el segundo cambio solo lo es tras el primero.
    assert run_while_waiting(
        migrated_engine, change(first, False), change(second, True)
    )

    with Session(migrated_engine) as session:
        entries = audit(session)
        assert [
            (e.usuario_id, e.detalle["valor_anterior"], e.detalle["valor_nuevo"])
            for e in entries
        ] == [(first, True, False), (second, False, True)]
        assert entries[0].fecha_hora < entries[1].fecha_hora
        assert session.scalar(select(PermisoRol.habilitado).filter_by(**CHANGE))


# Lo que puede suspender al administrador: su cuenta o su proveedora.
SUSPENSIONS = [("usuario", ADMIN), ("empresa_proveedora", "id")]


@pytest.mark.parametrize(("table", "key"), SUSPENSIONS)
def test_an_administrator_suspended_meanwhile_cannot_change(
    migrated_engine, saved, table, key
):
    before = saved_state(migrated_engine)

    with pytest.raises(AccessDenied):
        run_while_waiting(
            migrated_engine,
            lambda s: set_active(s, table, saved[key], False),
            change(saved[ADMIN], False),
        )
    assert saved_state(migrated_engine) == before


@pytest.mark.parametrize(("table", "key"), SUSPENSIONS)
def test_suspending_waits_for_a_change_in_progress(migrated_engine, saved, table, key):
    run_while_waiting(
        migrated_engine,
        change(saved[ADMIN], False),
        lambda s: set_active(s, table, saved[key], False),
    )

    with Session(migrated_engine) as session:
        assert len(audit(session)) == 1
        assert not allowed(session, saved, saved[ADMIN], Permiso.PERMISOS_GESTIONAR)


def test_a_provider_cannot_be_suspended_while_a_change_waits(migrated_engine, saved):
    """El cambio espera por el usuario; la suspensión no puede adelantarse."""

    def run(name, action):
        with Session(migrated_engine) as session, session.begin():
            session.execute(text("SET LOCAL lock_timeout = '10s'"))
            session.execute(text(f"SET LOCAL application_name = '{name}'"))
            result = action(session)
            # Sigue dentro de la transacción, así que conserva sus bloqueos.
            return result, len(audit(session))

    with ThreadPoolExecutor(2) as executor, Session(migrated_engine) as other:
        other.execute(
            text("UPDATE usuario SET telefono = '1' WHERE id = :id"),
            {"id": saved[ADMIN]},
        )
        changing = executor.submit(run, "cambio", change(saved[ADMIN], False))
        wait_until_blocked(migrated_engine, "cambio")
        suspending = executor.submit(
            run,
            "suspension",
            lambda s: set_active(s, "empresa_proveedora", saved["id"], False),
        )
        wait_until_blocked(migrated_engine, "suspension")
        other.commit()

        assert changing.result(timeout=15) == (True, 1)
        # Al suspenderse, el cambio ya estaba guardado con su anotación.
        assert suspending.result(timeout=15) == (None, 1)


def test_different_permissions_can_change_at_the_same_time(migrated_engine, saved):
    other = {"rol": JEFE, "permiso": Permiso.TRABAJADORES_CAMBIAR_ESTADO}

    with Session(migrated_engine) as first, Session(migrated_engine) as second:
        second.execute(text("SET LOCAL lock_timeout = '5s'"))
        assert change(saved[ADMIN], False)(first)
        assert change_role_permission(second, saved[ADMIN], **other, habilitado=False)
        second.commit()
        first.commit()
    assert saved_state(migrated_engine)[1] == 2
