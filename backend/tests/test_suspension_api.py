"""Un RUC, un cliente o un técnico desactivado: qué pasa con sus incidencias, por HTTP."""

from datetime import timedelta

import pytest
from api_tools import MOVIL, code, deactivate, everything, records
from incident_tools import (
    add_person,
    check_consistent,
    check_finished,
    envelope,
    fill,
    give,
    notices,
    offer,
    report,
    reported,
    row,
    rows,
    say,
)
from integrity_tools import CURRENT_HASH, email, insert
from sqlalchemy import text
from test_isolation_api import rows_of
from test_resolution_api import HOURS, act, confirm, let_pass, see

from app.models import Rol

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
SUSPENDED = (409, "INCIDENCIA_SUSPENDIDA")
INACTIVE = (409, "REGISTRO_INACTIVO")
LIMITS = ("fecha_limite_confirmacion", "fecha_limite_respuesta")
SECOND = "tecnico2@a.example"


@pytest.fixture(autouse=True)
def consistent(db, org):
    """Al terminar cada prueba, nada queda a medias."""
    yield
    check_consistent(db)


@pytest.fixture
def device(connect, org):
    return {rol: connect(MOVIL, email(rol)) for rol in Rol}.__getitem__


@pytest.fixture
def second(db, org):
    """Otro técnico de la misma proveedora."""
    return add_person(
        db,
        TECNICO,
        mail=SECOND,
        empresa_proveedora_id=org["id"],
        contrasena_hash=CURRENT_HASH,
    )


# --- Una incidencia en cada situación. La cerrada adelanta el tiempo: va la primera ---


@pytest.fixture
def closed(db, device, org):
    """Cerrada sola: se puede reabrir."""
    id = reported(device(TRABAJADOR), org["ruc"])
    give(db, id, org[TECNICO])
    assert act(device(TECNICO), id, "resolve").status_code == 200
    let_pass(db, 48 * HOURS)
    assert see(device(JEFE), id)["estado"] == "CERRADA"
    return id


@pytest.fixture
def reopened(device, closed):
    assert act(device(TRABAJADOR), closed, "reopen").status_code == 200
    return closed


@pytest.fixture
def waiting(device, org):
    return reported(device(TRABAJADOR), org["ruc"])


@pytest.fixture
def reserved(device, org):
    """En la bandeja, pero reservada para el técnico."""
    id = reported(device(TRABAJADOR), org["ruc"])
    body = {"tecnico_id": org[TECNICO]}
    assert act(device(ADMIN), id, "assignment", body).status_code == 200
    return id


@pytest.fixture
def attended(db, device, org):
    id = reported(device(TRABAJADOR), org["ruc"])
    give(db, id, org[TECNICO])
    return id


@pytest.fixture
def offered(db, device, org, second):
    """La atiende el técnico, que espera a que la acepte el segundo."""
    id = reported(device(TRABAJADOR), org["ruc"])
    give(db, id, org[TECNICO])
    body = {"tecnico_id": second, "motivo": "Red"}
    assert act(device(TECNICO), id, "transfer", body).status_code == 200
    return id


@pytest.fixture
def resolved(db, device, org):
    id = reported(device(TRABAJADOR), org["ruc"])
    give(db, id, org[TECNICO])
    assert act(device(TECNICO), id, "resolve").status_code == 200
    return id


@pytest.fixture
def switch(device):
    """Desactiva o reactiva un RUC, un cliente o una cuenta."""

    def _switch(what, id, on, who=ADMIN):
        step = "reactivate" if on else "deactivate"
        body = {"confirma_ultimo_ruc": True} if what == "rucs" and not on else None
        if what == "users" and on:
            body = {}
        answer = device(who).call("POST", f"/{what}/{id}/{step}", body)
        assert answer.status_code == 200, answer.text

    return _switch


@pytest.fixture(params=["rucs", "clients"])
def cause(request, switch, org):
    """Suspende y recupera por cada una de las dos causas."""
    id = org["ruc"] if request.param == "rucs" else org["client"]
    return lambda on: switch(request.param, id, on)


def second_ruc(db, org):
    db.rollback()
    ruc = insert(
        db.connection(),
        "ruc",
        empresa_proveedora_id=org["id"],
        cliente_empresarial_id=org["client"],
        numero_ruc="20444444444",
    )
    insert(db.connection(), "direccion_ruc", ruc_id=ruc)
    db.commit()
    return ruc


def edited(before, after):
    """Qué columnas cambiaron en cada incidencia."""
    return {
        old.id: {name for name in new._fields if getattr(new, name) != getattr(old, name)}
        for old, new in zip(before["incidencia"], after["incidencia"], strict=True)
    }


def left(db, deadline):
    """Cuánto falta para esa hora."""
    db.rollback()
    return deadline - db.scalar(text("SELECT clock_timestamp()"))


def events(db, incident_id):
    return [e.tipo for e in rows(db, "evento_incidencia", incidencia_id=incident_id)]


# --- Suspender y recuperar ---


def test_only_the_deadlines_are_lost(
    db, device, cause, connect, closed, waiting, reserved, attended, offered, resolved
):
    """Suspender conserva el resto, y al recuperarlas siguen donde estaban."""
    before = everything(db)
    kept = [
        "mensaje",
        "conversacion",
        "solicitud_atencion",
        "asignacion_incidencia",
        "derivacion_incidencia",
    ]
    cause(on=False)
    during = everything(db)
    assert [during[table] for table in kept] == [before[table] for table in kept]
    for incident, changed in zip(
        during["incidencia"], edited(before, during).values(), strict=True
    ):
        # Las cerradas no cambian. Las demás conservan su estado y todo lo suyo.
        expected = {
            closed: set(),
            resolved: {"fecha_suspension", "fecha_limite_confirmacion"},
        }.get(incident.id, {"fecha_suspension"})
        assert changed == expected
        assert not any(getattr(incident, name) for name in LIMITS)
    cause(on=True)
    after = everything(db)
    assert [after[table] for table in kept] == [before[table] for table in kept]
    assert edited(before, after) == {
        i.id: {"fecha_limite_confirmacion"} if i.id == resolved else set()
        for i in before["incidencia"]
    }
    # Lo que esperaba una respuesta la puede recibir.
    answer = act(device(TECNICO), reserved, "accept")
    assert (answer.status_code, answer.json()["estado"]) == (200, "EN_ATENCION")
    body = offer(db, offered, "transfer")
    answer = act(connect(MOVIL, SECOND), offered, "transfer/accept", body)
    assert (answer.status_code, answer.json()["estado"]) == (200, "EN_ATENCION")


def test_what_already_expired_is_applied_before_suspending(db, org, cause, reopened):
    """El plazo se cumplió antes: se aplica con su hora, no se cancela ahora."""
    let_pass(db, 2 * HOURS)
    fill(db, org, "RESUELTA", 1, "interval '-1 hour'")
    unanswered, unconfirmed = rows(db, "incidencia")
    assert unanswered.id == reopened
    assignments = {
        a.incidencia_id: a for a in rows(db, "asignacion_incidencia", estado="VIGENTE")
    }
    cause(on=False)
    # La reabierta volvió a la bandeja y, como sigue sin cerrar, se suspende.
    saved = row(db, "incidencia", reopened)
    assert (saved.estado, saved.fecha_suspension is None) == ("ABIERTA", False)
    limit = unanswered.fecha_limite_respuesta
    check_finished(db, assignments[reopened], "SIN_RESPUESTA", limit)
    assert events(db, reopened)[-3:] == [
        "DEVUELTA_A_BANDEJA",
        "ATENCION_SOLICITADA",
        "SUSPENDIDA",
    ]
    returned = rows(db, "evento_incidencia", incidencia_id=reopened)[-3]
    expected = {"tecnico_id": org[TECNICO], "motivo": "SIN_RESPUESTA"}
    assert (returned.usuario_id, returned.detalle) == (None, expected)
    # La resuelta se cerró: ya no hay nada que suspender.
    saved = row(db, "incidencia", unconfirmed.id)
    assert (saved.estado, saved.fecha_suspension) == ("CERRADA", None)
    limit = unconfirmed.fecha_limite_confirmacion
    assert saved.fecha_cierre == limit
    check_finished(db, assignments[saved.id], "CIERRE", limit)


def test_nothing_is_done_with_an_inactive_ruc(
    device, db, org, switch, closed, waiting, reserved, attended, offered, resolved
):
    switch("rucs", org["ruc"], False)
    before = everything(db)
    worker, technician, admin = device(TRABAJADOR), device(TECNICO), device(ADMIN)
    for answer in (
        say(worker, attended),
        act(worker, attended, "attention-request", envelope()),
        confirm(worker, resolved),
        act(worker, resolved, "continue"),
        act(worker, closed, "reopen"),
        *by_support(db, org, admin, technician, waiting, reserved, attended, offered),
    ):
        assert code(answer) == SUSPENDED, answer.request.url
    assert code(act(technician, waiting, "accept"))[0] == 409
    assert report(worker, org["ruc"], confirma_nueva=True).status_code == 409
    assert everything(db) == before
    for who in (worker, technician, admin):
        read_only(who, attended)
    assert admin.call("GET", "/attention/tray").json()["total"] == 0


def test_support_does_nothing_with_an_inactive_client(
    device, db, org, switch, waiting, reserved, attended, offered
):
    """Sus usuarios ya no tienen acceso. El personal de soporte solo puede consultar."""
    switch("clients", org["client"], False)
    before = everything(db)
    technician, admin = device(TECNICO), device(ADMIN)
    for answer in by_support(
        db, org, admin, technician, waiting, reserved, attended, offered
    ):
        assert code(answer) == INACTIVE, answer.request.url
    assert code(act(technician, waiting, "accept"))[0] == 409
    for rol in (JEFE, TRABAJADOR):
        assert say(device(rol), attended).status_code == 401
    assert everything(db) == before
    for who in (technician, admin):
        read_only(who, attended)
    assert admin.call("GET", "/attention/tray").json()["total"] == 0


def by_support(db, org, admin, technician, waiting, reserved, attended, offered):
    """Todo lo que el personal de soporte puede hacer con una incidencia."""
    technician_id = {"tecnico_id": org[TECNICO]}
    reservation = offer(db, reserved, "assignment")
    priority = {"prioridad": "ALTA", "motivo": "No pueden cobrar."}
    path = f"/incidents/{attended}"
    return (
        say(technician, attended),
        say(admin, attended),
        act(technician, attended, "resolve"),
        act(technician, attended, "interventions", {"descripcion": "Llamada"}),
        technician.call("PUT", f"{path}/priority", priority),
        technician.call("PATCH", path, {"titulo": "Otro título"}),
        act(admin, waiting, "assignment", technician_id),
        act(admin, reserved, "assignment/cancel", reservation),
        act(technician, reserved, "assignment/reject", reservation),
        act(admin, attended, "transfer", technician_id | {"motivo": "Red"}),
        act(technician, offered, "transfer/cancel", offer(db, offered, "transfer")),
    )


def read_only(who, incident_id):
    assert see(who, incident_id)["suspendida"] is True
    answer = who.call("GET", f"/incidents/{incident_id}/messages")
    assert (answer.status_code, len(answer.json()["elementos"])) == (200, 1)


def test_only_that_ruc_is_suspended(device, db, org, switch, attended):
    other = reported(device(TRABAJADOR), second_ruc(db, org))
    switch("rucs", org["ruc"], False)
    assert row(db, "incidencia", attended).fecha_suspension is not None
    assert row(db, "incidencia", other).fecha_suspension is None
    assert say(device(TRABAJADOR), other).status_code == 201


def test_others_are_not_affected(db, org, foreign, cause, switch, attended):
    """Ni otro cliente de la misma proveedora, ni nada de otra proveedora."""
    worker = add_person(
        db, TRABAJADOR, mail="otro@a.example", cliente_empresarial_id=org["other_client"]
    )
    neighbour = org | {
        "client": org["other_client"],
        "ruc": org["other_ruc"],
        TRABAJADOR: worker,
    }
    for owner in (neighbour, foreign):
        for kind in ("RESUELTA", "REABIERTA"):
            fill(db, owner, kind, 2, assigned=True)
    theirs = {"cliente_empresarial_id": org["other_client"]}
    near, far = rows(db, "incidencia", **theirs), rows_of(db, foreign["id"])
    for on in (False, True):
        cause(on=on)
        assert rows(db, "incidencia", **theirs) == near
        assert rows_of(db, foreign["id"]) == far
    # El técnico sí atendía también a ese otro cliente.
    switch("users", org[TECNICO], False)
    states = [i.estado for i in rows(db, "incidencia", **theirs)]
    assert states == ["RESUELTA", "RESUELTA", "ABIERTA", "ABIERTA"]
    assert rows_of(db, foreign["id"]) == far


def test_the_48_hours_start_again(db, device, cause, connect, resolved):
    let_pass(db, 47 * HOURS)
    cause(on=False)
    let_pass(db, 100 * HOURS)
    cause(on=True)
    saved = row(db, "incidencia", resolved)
    assert saved.estado == "RESUELTA"
    remaining = left(db, saved.fecha_limite_confirmacion)
    assert timedelta(hours=47, minutes=59) < remaining <= 48 * HOURS
    worker = connect(MOVIL, email(TRABAJADOR))
    assert confirm(worker, resolved).status_code == 200


def test_the_2_hours_start_again(db, org, device, cause, reopened):
    let_pass(db, HOURS)
    cause(on=False)
    let_pass(db, 100 * HOURS)
    cause(on=True)
    saved = row(db, "incidencia", reopened)
    assert (saved.estado, saved.tecnico_responsable_id) == ("EN_ATENCION", org[TECNICO])
    remaining = left(db, saved.fecha_limite_respuesta)
    assert timedelta(hours=1, minutes=59) < remaining <= 2 * HOURS
    # Un aviso por la reapertura y otro porque empieza de nuevo.
    assert notices(db, reopened).count(("INCIDENCIA_REABIERTA", org[TECNICO])) == 2
    assert say(device(TECNICO), reopened).status_code == 201
    assert row(db, "incidencia", reopened).fecha_limite_respuesta is None


@pytest.mark.parametrize("which", ["attended", "resolved", "reopened"])
def test_it_returns_to_the_tray_if_its_technician_is_gone(
    db, org, second, cause, switch, request, which
):
    id = request.getfixturevalue(which)
    (assignment,) = rows(db, "asignacion_incidencia", incidencia_id=id, estado="VIGENTE")
    cause(on=False)
    before = everything(db)
    switch("users", org[TECNICO], False)
    # Suspendida, no cambia: se decide al recuperarla.
    after = everything(db)
    for table in ("incidencia", "asignacion_incidencia", "evento_incidencia"):
        assert after[table] == before[table]
    assert after["notificacion"] == before["notificacion"]
    cause(on=True)
    saved = row(db, "incidencia", id)
    assert (saved.estado, saved.tecnico_responsable_id) == ("ABIERTA", None)
    assert (saved.fecha_suspension, saved.fecha_resolucion) == (None, None)
    assert not any(getattr(saved, name) for name in LIMITS)
    ended = row(db, "asignacion_incidencia", assignment.id).fecha_fin
    check_finished(db, assignment, "TECNICO_DESACTIVADO", ended)
    assert events(db, id)[-4:] == [
        "SUSPENDIDA",
        "RECUPERADA",
        "DEVUELTA_A_BANDEJA",
        "ATENCION_SOLICITADA",
    ]
    returned = rows(db, "evento_incidencia", incidencia_id=id)[-2]
    expected = {"tecnico_id": org[TECNICO], "motivo": "TECNICO_DESACTIVADO"}
    assert (returned.usuario_id, returned.detalle) == (None, expected)
    told = [n for n in rows(db, "notificacion") if n not in before["notificacion"]]
    assert {n.usuario_id for n in told if n.incidencia_id == id} == {
        org[ADMIN],
        org["second_admin"],
        second,
    }
    assert {n.tipo for n in told if n.incidencia_id == id} == {"INCIDENCIA_EN_BANDEJA"}


def test_a_client_does_not_recover_what_its_ruc_keeps_suspended(
    db, org, switch, device, attended
):
    other = reported(device(TRABAJADOR), second_ruc(db, org))
    switch("rucs", org["ruc"], False)
    since = row(db, "incidencia", attended).fecha_suspension
    switch("clients", org["client"], False)
    assert row(db, "incidencia", other).fecha_suspension > since
    switch("clients", org["client"], True)
    assert row(db, "incidencia", other).fecha_suspension is None
    assert row(db, "incidencia", attended).fecha_suspension == since
    switch("rucs", org["ruc"], True)
    assert row(db, "incidencia", attended).fecha_suspension is None
    # Una sola vez cada cosa, aunque las dos causas coincidieran.
    assert events(db, attended)[-2:] == ["SUSPENDIDA", "RECUPERADA"]


def test_repeating_it_changes_nothing(db, cause, reopened, attended):
    for on in (False, True):
        cause(on=on)
        before = everything(db)
        cause(on=on)
        assert everything(db) == before


# --- Avisos, historial y auditoría ---


@pytest.mark.parametrize("who", [ADMIN, TECNICO])
def test_only_those_affected_are_told_about_a_ruc(db, org, second, switch, attended, who):
    """También a quien lo hace, si es uno de ellos."""
    owner = {"cliente_empresarial_id": org["client"]}
    boss, former_boss = (
        add_person(db, JEFE, mail=f"jefe{n}@a.example", **owner) for n in (1, 2)
    )
    there, gone, moved, elsewhere = (
        add_person(db, TRABAJADOR, mail=f"persona{n}@a.example", **owner)
        for n in range(4)
    )
    for person in (former_boss, gone):
        deactivate(db, "usuario", person)
    here = {"ruc_id": org["ruc"], "direccion_ruc_id": org["address"]}
    ruc = second_ruc(db, org)
    address = rows(db, "direccion_ruc", ruc_id=ruc)[0].id
    past = {"fecha_asignacion": "2026-01-01", "fecha_fin": "2026-01-02"}
    db.rollback()
    for person, assignment in (
        (there, here),
        (moved, here | past),
        (elsewhere, {"ruc_id": ruc, "direccion_ruc_id": address}),
        (gone, here),
    ):
        values = {"usuario_id": person, "es_principal": False} | owner | assignment
        insert(db.connection(), "usuario_direccion", **values)
    db.commit()
    before = len(rows(db, "notificacion"))
    for on, aviso in ((False, "RUC_DESACTIVADO"), (True, "RUC_REACTIVADO")):
        switch("rucs", org["ruc"], on, who)
        told = rows(db, "notificacion")[before:]
        found = sorted((n.usuario_id, n.tipo, n.ruc_id, n.incidencia_id) for n in told)
        people = sorted((org[JEFE], boss, there, org[TECNICO]))
        assert found == [(person, aviso, org["ruc"], None) for person in people]
        before += len(told)


def test_nobody_is_told_about_a_client(
    db, org, device, switch, waiting, reserved, attended, resolved
):
    """Tampoco se repite el aviso de lo que ya estaba en la bandeja."""
    body = offer(db, reserved, "assignment")
    answer = act(device(ADMIN), reserved, "assignment/cancel", body)
    assert answer.status_code == 200
    before = rows(db, "notificacion")
    for on in (False, True):
        switch("clients", org["client"], on)
    assert rows(db, "notificacion") == before


@pytest.mark.parametrize(("what", "causa"), [("rucs", "RUC"), ("clients", "CLIENTE")])
def test_the_audit_and_the_history_say_what_happened(
    db, org, switch, closed, waiting, attended, what, causa
):
    for on in (False, True):
        switch(what, org["ruc" if what == "rucs" else "client"], on)
    found = [r for r in records(db) if r.accion.startswith("INCIDENCIA_")]
    assert [
        (r.accion, r.entidad, r.entidad_id, r.usuario_id, r.empresa_proveedora_id)
        for r in found
    ] == [
        (accion, "incidencia", id, org[ADMIN], org["id"])
        for accion in ("INCIDENCIA_SUSPENDIDA", "INCIDENCIA_RECUPERADA")
        for id in (waiting, attended)
    ]
    assert all(r.detalle == {"causa": causa} for r in found)
    for id in (waiting, attended):
        suspended, recovered = rows(db, "evento_incidencia", incidencia_id=id)[-2:]
        assert (suspended.tipo, recovered.tipo) == ("SUSPENDIDA", "RECUPERADA")
        assert suspended.usuario_id == recovered.usuario_id == org[ADMIN]
        assert suspended.detalle == recovered.detalle == {"causa": causa}
    assert not {"SUSPENDIDA", "RECUPERADA"} & set(events(db, closed))


# --- Desactivar a un técnico ---


def test_what_a_technician_attends_returns_to_the_tray(
    db, device, org, second, connect, switch, closed, waiting, attended, resolved
):
    (assignment,) = rows(
        db, "asignacion_incidencia", incidencia_id=attended, estado="VIGENTE"
    )
    before = everything(db)
    switch("users", org[TECNICO], False)
    after = everything(db)
    assert after["mensaje"] == before["mensaje"]
    assert edited(before, after) == {
        closed: set(),
        waiting: set(),
        attended: {"estado", "tecnico_responsable_id"},
        resolved: set(),
    }
    ended = row(db, "asignacion_incidencia", assignment.id).fecha_fin
    check_finished(db, assignment, "TECNICO_DESACTIVADO", ended)
    admins = (org[ADMIN], org["second_admin"])
    told = [n for n in after["notificacion"] if n not in before["notificacion"]]
    assert sorted((n.incidencia_id, n.tipo, n.usuario_id) for n in told) == sorted(
        [
            *((attended, "TECNICO_DESACTIVADO", id) for id in admins),
            *((attended, "INCIDENCIA_EN_BANDEJA", id) for id in (*admins, second)),
        ]
    )
    # Quien la acepta continúa con todo lo anterior.
    other = connect(MOVIL, SECOND)
    assert act(other, attended, "accept").status_code == 200
    messages = other.call("GET", f"/incidents/{attended}/messages").json()
    assert len(messages["elementos"]) == 2


def test_an_expired_answer_is_applied_first(db, org, switch, reopened):
    """Ya no la atendía: vuelve por no responder, y no por desactivar la cuenta."""
    let_pass(db, 2 * HOURS)
    limit = row(db, "incidencia", reopened).fecha_limite_respuesta
    (assignment,) = rows(
        db, "asignacion_incidencia", incidencia_id=reopened, estado="VIGENTE"
    )
    switch("users", org[TECNICO], False)
    check_finished(db, assignment, "SIN_RESPUESTA", limit)
    kinds = [tipo for tipo, _ in notices(db, reopened)]
    assert "TECNICO_DESACTIVADO" not in kinds
    assert events(db, reopened).count("DEVUELTA_A_BANDEJA") == 1


@pytest.mark.parametrize("ending", ["CONFIRMADA", "FALTA_DE_CONFIRMACION", None])
def test_a_solved_one_goes_on_as_usual_without_its_technician(
    db, device, org, switch, resolved, ending
):
    """Conserva su plazo original. Se confirma, vence o, si el problema sigue, vuelve."""
    before = row(db, "incidencia", resolved)
    switch("users", org[TECNICO], False)
    assert row(db, "incidencia", resolved) == before
    if ending == "CONFIRMADA":
        assert confirm(device(TRABAJADOR), resolved).status_code == 200
    elif ending:
        let_pass(db, 48 * HOURS)
        assert see(device(TRABAJADOR), resolved)["estado"] == "CERRADA"
    else:
        assert act(device(TRABAJADOR), resolved, "continue").status_code == 200
    saved = row(db, "incidencia", resolved)
    expected = "CERRADA" if ending else "ABIERTA"
    assert (saved.estado, saved.motivo_cierre) == (expected, ending)


def test_reopening_without_its_technician_goes_to_the_tray(
    db, device, org, switch, closed
):
    switch("users", org[TECNICO], False)
    assert act(device(TRABAJADOR), closed, "reopen").status_code == 200
    saved = row(db, "incidencia", closed)
    assert (saved.estado, saved.fecha_limite_respuesta) == ("ABIERTA", None)


@pytest.mark.parametrize("suspended", [False, True])
def test_what_was_reserved_for_them_is_for_anyone(
    db, device, org, second, switch, connect, reserved, suspended
):
    if suspended:
        switch("rucs", org["ruc"], False)
    before = notices(db, reserved)

    def told():
        found = notices(db, reserved)
        for notice in before:
            found.remove(notice)
        return found

    switch("users", org[TECNICO], False)
    (reservation,) = rows(db, "asignacion_incidencia")
    assert (reservation.estado, reservation.motivo_fin) == ("CANCELADA", None)
    assert events(db, reserved)[-1] == "ASIGNACION_CANCELADA"
    people = sorted([org[ADMIN], org["second_admin"], second])
    team = [("INCIDENCIA_EN_BANDEJA", id) for id in people]
    if suspended:
        # Nadie puede aceptarla todavía: se avisa cuando se recupera.
        assert told() == []
        switch("rucs", org["ruc"], True)
    assert told() == team
    assert act(connect(MOVIL, SECOND), reserved, "accept").status_code == 200


@pytest.mark.parametrize("suspended", [False, True])
@pytest.mark.parametrize("leaves", ["origen", "destino"])
def test_a_transfer_is_cancelled_if_either_technician_leaves(
    db, org, second, switch, offered, leaves, suspended
):
    if suspended:
        switch("rucs", org["ruc"], False)
    switch("users", org[TECNICO] if leaves == "origen" else second, False)
    (transfer,) = rows(db, "derivacion_incidencia")
    assert transfer.estado == "CANCELADA"
    assert ("DERIVACION_CANCELADA", transfer.destino_usuario_id) in notices(db, offered)
    # Mientras está suspendida, conserva a su responsable.
    keeps = leaves == "destino" or suspended
    expected = org[TECNICO] if keeps else None
    assert row(db, "incidencia", offered).tecnico_responsable_id == expected


def test_coming_back_does_not_return_the_incidents(db, org, switch, attended):
    switch("users", org[TECNICO], False)
    before = everything(db)
    switch("users", org[TECNICO], True)
    after = everything(db)
    assert {table for table in after if after[table] != before[table]} == {
        "usuario",
        "registro_actividad",
    }


def test_only_losing_its_technician_returns_it(db, device, org, switch, attended):
    """Ni que él cierre su sesión, ni desactivar a quien la reportó o a su jefe."""
    before = [rows(db, table) for table in ("incidencia", "asignacion_incidencia")]
    assert device(TECNICO).call("POST", "/auth/logout").status_code < 300
    for rol in (TRABAJADOR, JEFE):
        switch("users", org[rol], False)
    after = [rows(db, table) for table in ("incidencia", "asignacion_incidencia")]
    assert after == before
