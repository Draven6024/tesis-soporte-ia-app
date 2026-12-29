"""Resolver, confirmar con estrellas, continuar y reabrir, por HTTP."""

from datetime import datetime, timedelta
from itertools import product
from time import monotonic

import pytest
from api_tools import MOVIL, acting_as, code, deactivate, everything, update
from incident_tools import (
    add_person,
    check_finished,
    envelope,
    fill,
    give,
    notices,
    offer,
    reported,
    row,
    rows,
    say,
)
from integrity_tools import CURRENT_HASH, email
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api import security
from app.models import Rol
from app.services import changes, deadlines, incidents
from app.services.incidents import DeQuien

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
DENIED = (403, "SIN_AUTORIZACION")
CLOSED = (409, "INCIDENCIA_CERRADA")
NOT_RESOLVED = (409, "INCIDENCIA_SIN_RESOLVER")
HOURS = timedelta(hours=1)


@pytest.fixture
def device(connect, org):
    """El teléfono de cada rol, con la sesión abierta desde el principio."""
    return {rol: connect(MOVIL, email(rol)) for rol in Rol}.__getitem__


@pytest.fixture
def incident(db, device, org):
    """Una incidencia del trabajador, atendida por el técnico."""
    id = reported(device(TRABAJADOR), org["ruc"])
    give(db, id, org[TECNICO])
    return id


@pytest.fixture
def resolved(device, incident):
    assert act(device(TECNICO), incident, "resolve").status_code == 200
    return incident


@pytest.fixture
def expired(db, device, resolved):
    """Cerrada sola: pasaron las 48 horas."""
    let_pass(db, 48 * HOURS)
    assert see(device(JEFE), resolved)["estado"] == "CERRADA"
    return resolved


def act(who, incident_id, step, body=None):
    """Como la aplicación: al responder, indica la solución que está viendo."""
    if step == "resolve":
        body = envelope() | (body or {})
    if step in ("confirm", "continue"):
        seen = who.call("GET", f"/incidents/{incident_id}").json()
        date = seen.get("fecha_resolucion") or "2026-01-01T00:00:00Z"
        body = {"fecha_resolucion": date} | (body or {})
    if step == "reopen" and body is None:
        seen = who.call("GET", f"/incidents/{incident_id}").json()
        body = {"fecha_cierre": seen.get("fecha_cierre") or "2026-01-01T00:00:00Z"}
    return who.call("POST", f"/incidents/{incident_id}/{step}", body)


def confirm(who, incident_id, stars=5):
    return act(who, incident_id, "confirm", {"calificacion": stars})


def see(who, incident_id):
    answer = who.call("GET", f"/incidents/{incident_id}")
    assert answer.status_code == 200, answer.text
    return answer.json()


def let_pass(db, elapsed, incident_id=None):
    """Como si todo, o solo esa incidencia, hubiera ocurrido antes. No se espera."""
    columns = {
        "incidencia": (
            "fecha_creacion",
            "fecha_resolucion",
            "fecha_limite_confirmacion",
            "fecha_limite_respuesta",
            "fecha_cierre",
        ),
        "solicitud_atencion": ("fecha_creacion", "fecha_atencion"),
        "asignacion_incidencia": ("fecha_creacion", "fecha_inicio", "fecha_fin"),
        "derivacion_incidencia": ("fecha_creacion", "fecha_respuesta"),
    }
    for table, names in columns.items():
        changes = ", ".join(f"{name} = {name} - :t" for name in names)
        key = "id" if table == "incidencia" else "incidencia_id"
        which = f"{key} = {incident_id}" if incident_id else "true"
        update(db, f"UPDATE {table} SET {changes} WHERE {which}", t=elapsed)


# --- Resolver ---


def test_solving_gives_exactly_48_hours(device, db, org, incident):
    answer = act(device(TECNICO), incident, "resolve")
    assert (answer.status_code, answer.json()["estado"]) == (200, "RESUELTA")
    saved = row(db, "incidencia", incident)
    assert saved.fecha_limite_confirmacion - saved.fecha_resolucion == 48 * HOURS
    assert saved.tecnico_responsable_id == org[TECNICO]
    assert ("INCIDENCIA_RESUELTA", org[TRABAJADOR]) in notices(db, incident)
    seen = see(device(TRABAJADOR), incident)
    assert seen["estado"] == "POR_CONFIRMAR"
    assert datetime.fromisoformat(seen["fecha_limite_confirmacion"]) == (
        saved.fecha_limite_confirmacion
    )
    assert 47 * 3600 < seen["segundos_para_confirmar"] <= 48 * 3600
    assert code(act(device(TECNICO), incident, "resolve")) == (
        409,
        "INCIDENCIA_SIN_ATENDER",
    )


def test_only_the_responsible_solves_it(device, db, incident):
    before = everything(db)
    for rol in (ADMIN, JEFE, TRABAJADOR):
        assert code(act(device(rol), incident, "resolve")) == DENIED
    assert everything(db) == before


def test_solving_cancels_the_pending_transfer(device, db, org, incident):
    second = add_person(
        db, TECNICO, mail="tecnico2@a.example", empresa_proveedora_id=org["id"]
    )
    body = {"tecnico_id": second, "motivo": "Red"}
    assert act(device(TECNICO), incident, "transfer", body).status_code == 200
    assert act(device(TECNICO), incident, "resolve").status_code == 200
    (transfer,) = rows(db, "derivacion_incidencia")
    assert transfer.estado == "CANCELADA"
    assert ("DERIVACION_CANCELADA", second) in notices(db, incident)


# --- Confirmar y evaluar ---


@pytest.mark.parametrize("rol", [TRABAJADOR, JEFE])
def test_confirming_closes_it_with_a_rating(device, db, org, resolved, rol):
    """Basta con la persona afectada o con su jefe, y se guarda quién fue."""
    answer = confirm(device(rol), resolved, 4)
    body = answer.json()
    assert (answer.status_code, body["estado"]) == (200, "CERRADA")
    assert (body["motivo_cierre"], body["puede_reabrirse"]) == ("CONFIRMADA", False)
    (rating,) = rows(db, "evaluacion_incidencia")
    assert (rating.usuario_id, rating.calificacion) == (org[rol], 4)
    assert rating.incidencia_id == resolved
    (assignment,) = rows(db, "asignacion_incidencia")
    assert (assignment.estado, assignment.motivo_fin) == ("FINALIZADA", "CIERRE")
    (event,) = [e for e in rows(db, "evento_incidencia") if e.tipo == "CONFIRMADA"]
    assert event.usuario_id == org[rol]
    assert ("INCIDENCIA_CONFIRMADA", org[TECNICO]) in notices(db, resolved)

    # Repetir la misma petición no cambia nada. Otra evaluación no se admite.
    before = everything(db)
    assert confirm(device(rol), resolved, 4).json() == body
    other = JEFE if rol == TRABAJADOR else TRABAJADOR
    assert code(confirm(device(rol), resolved, 1)) == CLOSED
    assert code(confirm(device(other), resolved, 4)) == CLOSED
    assert everything(db) == before
    # El último responsable la puede leer, pero no escribir (5.3).
    assert see(device(TECNICO), resolved)["estado"] == "CERRADA"
    assert code(say(device(TECNICO), resolved)) == CLOSED


@pytest.mark.parametrize(
    "body",
    [None, {}, *({"calificacion": n} for n in (0, 6, -1, 4.5, "5", True, None))],
    ids=str,
)
def test_the_rating_is_mandatory(device, db, resolved, body):
    before = everything(db)
    answer = act(device(TRABAJADOR), resolved, "confirm", body)
    assert code(answer) == (422, "DATOS_INVALIDOS")
    assert everything(db) == before


def test_who_is_rated(device, db, org, incident):
    """Quien escribió o intervino. No quien solo la aceptó, ni el cliente (12)."""
    technicians = {
        name: add_person(
            db, TECNICO, mail=f"{name}@a.example", empresa_proveedora_id=org["id"]
        )
        for name in ("mudo", "interviene")
    }
    assert say(device(TECNICO), incident).status_code == 201
    assert say(device(TECNICO), incident).status_code == 201
    assert say(device(TRABAJADOR), incident).status_code == 201
    db.rollback()
    from integrity_tools import insert

    for person, kind in (("mudo", "ATENCION_ACEPTADA"), ("interviene", "INTERVENCION")):
        insert(
            db.connection(),
            "evento_incidencia",
            incidencia_id=incident,
            usuario_id=technicians[person],
            tipo=kind,
        )
    db.commit()
    act(device(TECNICO), incident, "resolve")
    answer = confirm(device(TRABAJADOR), incident)
    rated = {r.tecnico_usuario_id for r in rows(db, "evaluacion_tecnico")}
    assert rated == {org[TECNICO], technicians["interviene"]}
    # No se dice al cliente quiénes son.
    assert not {"tecnicos", "responsable"} & answer.json().keys()


def test_support_cannot_confirm_continue_or_reopen(device, db, resolved):
    before = everything(db)
    for rol in (ADMIN, TECNICO):
        assert code(confirm(device(rol), resolved)) == DENIED
        for step in ("continue", "reopen"):
            assert code(act(device(rol), resolved, step)) == DENIED
    assert everything(db) == before


def test_there_must_be_a_solution(device, db, incident):
    before = everything(db)
    assert code(confirm(device(TRABAJADOR), incident)) == NOT_RESOLVED
    assert code(act(device(TRABAJADOR), incident, "continue")) == NOT_RESOLVED
    assert code(act(device(TRABAJADOR), incident, "reopen")) == (
        409,
        "INCIDENCIA_NO_REABRIBLE",
    )
    assert everything(db) == before


# --- El problema continúa ---


def test_the_problem_continues_with_the_same_technician(device, db, org, resolved):
    answer = act(device(JEFE), resolved, "continue")
    assert (answer.status_code, answer.json()["estado"]) == (200, "ATENDIDO")
    saved = row(db, "incidencia", resolved)
    assert (saved.estado, saved.tecnico_responsable_id) == ("EN_ATENCION", org[TECNICO])
    # Se cancela el plazo, y no empieza el de 2 horas: solo es de las reaperturas.
    assert saved.fecha_limite_confirmacion is None
    assert (saved.espera_respuesta, saved.fecha_limite_respuesta) == (False, None)
    assert ("PROBLEMA_CONTINUA", org[TECNICO]) in notices(db, resolved)
    assert [a.estado for a in rows(db, "asignacion_incidencia")] == ["VIGENTE"]
    # Al resolverla otra vez, el plazo es nuevo y completo.
    assert act(device(TECNICO), resolved, "resolve").status_code == 200
    assert see(device(JEFE), resolved)["segundos_para_confirmar"] > 47 * 3600


@pytest.mark.parametrize("step", ["confirm", "continue"])
def test_a_late_answer_does_not_apply_to_another_solution(device, db, resolved, step):
    """Respondió a la primera solución, y la petición llega cuando ya hay otra."""
    first = see(device(TRABAJADOR), resolved)["fecha_resolucion"]
    assert act(device(JEFE), resolved, "continue").status_code == 200
    assert act(device(TECNICO), resolved, "resolve").status_code == 200
    before = everything(db)
    body = {"calificacion": 5, "fecha_resolucion": first}
    assert code(act(device(TRABAJADOR), resolved, step, body)) == NOT_RESOLVED
    assert everything(db) == before


def test_sending_the_same_solution_again_does_not_repeat_it(device, db, incident):
    """El técnico repite la petición cuando el cliente ya dijo que el problema sigue."""
    body = envelope()
    assert act(device(TECNICO), incident, "resolve", body).status_code == 200
    before = everything(db)
    again = act(device(TECNICO), incident, "resolve", body)
    assert (again.status_code, again.json()["estado"]) == (200, "RESUELTA")
    assert everything(db) == before
    assert act(device(TRABAJADOR), incident, "continue").status_code == 200
    before = everything(db)
    late = act(device(TECNICO), incident, "resolve", body)
    assert (late.status_code, late.json()["estado"]) == (200, "EN_ATENCION")
    assert everything(db) == before


def test_the_problem_continues_without_its_technician(device, db, org, resolved):
    """Si ya no está activo, va a la bandeja (6.10)."""
    deactivate(db, "usuario", org[TECNICO])
    answer = act(device(TRABAJADOR), resolved, "continue")
    assert (answer.status_code, answer.json()["estado"]) == (200, "PENDIENTE")
    check_returned(db, resolved, "TECNICO_DESACTIVADO")


def check_returned(db, incident, motivo):
    saved = row(db, "incidencia", incident)
    assert (saved.estado, saved.tecnico_responsable_id) == ("ABIERTA", None)
    last = rows(db, "asignacion_incidencia")[-1]
    assert (last.estado, last.motivo_fin) == ("FINALIZADA", motivo)
    request = rows(db, "solicitud_atencion")[-1]
    assert (request.origen, request.estado) == ("DEVOLUCION", "PENDIENTE")
    assert request.solicitada_por_usuario_id is None


# --- Cierre automático ---


def test_it_closes_by_itself_after_48_hours(device, db, org, resolved):
    limit = row(db, "incidencia", resolved).fecha_limite_confirmacion
    let_pass(db, 48 * HOURS)
    # Quien la consulte la ve cerrada, aunque el programa no se haya ejecutado.
    body = see(device(TRABAJADOR), resolved)
    assert (body["estado"], body["motivo_cierre"]) == ("CERRADA", "FALTA_DE_CONFIRMACION")
    assert (body["puede_reabrirse"], body["segundos_para_confirmar"]) == (True, None)
    # A su hora exacta.
    assert row(db, "incidencia", resolved).fecha_cierre == limit - 48 * HOURS
    assert rows(db, "evaluacion_incidencia") == []
    (event,) = [
        e for e in rows(db, "evento_incidencia") if e.tipo == "CERRADA_SIN_CONFIRMAR"
    ]
    assert event.usuario_id is None
    told = {p for kind, p in notices(db, resolved) if kind.endswith("SIN_CONFIRMAR")}
    assert told == {org[TRABAJADOR], org[TECNICO]}


@pytest.mark.parametrize("step", ["confirm", "continue"])
def test_after_the_deadline_it_is_too_late(device, db, resolved, step):
    """Aunque nadie la haya consultado antes."""
    let_pass(db, 48 * HOURS)
    solved = row(db, "incidencia", resolved).fecha_resolucion.isoformat()
    body = {"calificacion": 5, "fecha_resolucion": solved}
    path = f"/incidents/{resolved}/{step}"
    # Sin act(), que la consultaría antes.
    assert code(device(TRABAJADOR).call("POST", path, body)) == CLOSED
    # El cierre se guardó, aunque la petición se rechazó. Se mira antes de consultarla.
    saved = row(db, "incidencia", resolved)
    assert (saved.estado, saved.motivo_cierre) == ("CERRADA", "FALTA_DE_CONFIRMACION")
    assert rows(db, "asignacion_incidencia")[-1].motivo_fin == "CIERRE"
    told = [kind for kind, _ in notices(db, resolved)]
    assert told.count("INCIDENCIA_CERRADA_SIN_CONFIRMAR") == 2


def test_just_before_the_deadline_it_can_be_confirmed(device, db, resolved):
    let_pass(db, 48 * HOURS - timedelta(minutes=1))
    assert confirm(device(TRABAJADOR), resolved).json()["motivo_cierre"] == "CONFIRMADA"


# --- Reabrir ---


@pytest.mark.parametrize("rol", [TRABAJADOR, JEFE])
def test_reopening_keeps_the_technician_for_two_hours(device, db, org, expired, rol):
    answer = act(device(rol), expired, "reopen")
    body = answer.json()
    assert (answer.status_code, body["estado"]) == (200, "ATENDIDO")
    assert (body["fecha_cierre"], body["motivo_cierre"]) == (None, None)
    saved = row(db, "incidencia", expired)
    assert (saved.estado, saved.tecnico_responsable_id) == ("EN_ATENCION", org[TECNICO])
    assert saved.espera_respuesta
    (notice,) = [
        n for n in rows(db, "notificacion") if n.tipo == "INCIDENCIA_REABIERTA"
    ]
    assert notice.usuario_id == org[TECNICO]
    # Dos horas exactas desde el aviso (7.2).
    left = saved.fecha_limite_respuesta - notice.fecha_creacion
    assert left == 2 * HOURS
    old, new = rows(db, "asignacion_incidencia")
    assert (old.motivo_fin, new.origen, new.estado) == ("CIERRE", "REAPERTURA", "VIGENTE")
    assert new.fecha_inicio + 2 * HOURS == saved.fecha_limite_respuesta
    # El historial conserva el cierre.
    kinds = [e.tipo for e in rows(db, "evento_incidencia")]
    assert kinds[-2:] == ["CERRADA_SIN_CONFIRMAR", "REABIERTA"]


@pytest.mark.parametrize("answer", ["mensaje", "intervención"])
def test_answering_stops_the_two_hours(device, db, org, expired, answer):
    act(device(TRABAJADOR), expired, "reopen")
    # Ni abrir la conversación ni lo que escriban otros cuenta como respuesta.
    path = f"/incidents/{expired}/messages"
    assert device(TECNICO).call("GET", path).status_code == 200
    assert say(device(TRABAJADOR), expired).status_code == 201
    assert say(device(ADMIN), expired).status_code == 201
    assert row(db, "incidencia", expired).espera_respuesta
    if answer == "mensaje":
        assert say(device(TECNICO), expired).status_code == 201
    else:
        body = {"descripcion": "Llamada"}
        assert act(device(TECNICO), expired, "interventions", body).status_code == 200
    saved = row(db, "incidencia", expired)
    assert (saved.espera_respuesta, saved.fecha_limite_respuesta) == (False, None)
    let_pass(db, 5 * HOURS)
    assert see(device(TECNICO), expired)["responsable"]["id"] == org[TECNICO]


def test_without_an_answer_it_returns_to_the_tray(device, db, org, expired):
    act(device(TRABAJADOR), expired, "reopen")
    let_pass(db, 2 * HOURS)
    # El técnico llega tarde: ya no es suya.
    assert code(say(device(TECNICO), expired)) == DENIED
    # Aunque se rechazó, el plazo ya se cumplió. Se mira antes de consultar nada.
    check_returned(db, expired, "SIN_RESPUESTA")
    tray = device(TECNICO).call("GET", "/attention/tray").json()["elementos"]
    assert [e["incidencia_id"] for e in tray] == [expired]
    assert code(device(TECNICO).call("GET", f"/incidents/{expired}")) == DENIED
    check_returned(db, expired, "SIN_RESPUESTA")
    told = [p for kind, p in notices(db, expired) if kind == "INCIDENCIA_EN_BANDEJA"]
    for person in (TECNICO, ADMIN, "second_admin"):
        assert told.count(org[person]) == 2  # Al reportarla y al devolverla.
    # La acepta otra persona y ve todo el historial.
    assert act(device(ADMIN), expired, "accept").status_code == 200
    assert see(device(TRABAJADOR), expired)["estado"] == "ATENDIDO"


def test_just_before_two_hours_it_can_answer(device, db, org, expired):
    act(device(TRABAJADOR), expired, "reopen")
    let_pass(db, 2 * HOURS - timedelta(minutes=1))
    assert say(device(TECNICO), expired).status_code == 201


def test_it_is_not_solved_without_answering_first(device, db, org, expired):
    """Resolverla no es una de las dos formas de responder (7.2)."""
    act(device(TRABAJADOR), expired, "reopen")
    before = everything(db)
    pending = (409, "RESPUESTA_PENDIENTE")
    assert code(act(device(TECNICO), expired, "resolve")) == pending
    assert everything(db) == before
    assert say(device(TECNICO), expired).status_code == 201
    assert act(device(TECNICO), expired, "resolve").status_code == 200


def test_a_transfer_does_not_stop_the_two_hours(device, connect, db, org, expired):
    """El saludo automático no es una respuesta: el plazo sigue para quien la acepta."""
    second = add_person(
        db,
        TECNICO,
        mail="tecnico2@a.example",
        empresa_proveedora_id=org["id"],
        contrasena_hash=CURRENT_HASH,
    )
    act(device(TRABAJADOR), expired, "reopen")
    limit = row(db, "incidencia", expired).fecha_limite_respuesta
    body = {"tecnico_id": second, "motivo": "Red"}
    assert act(device(TECNICO), expired, "transfer", body).status_code == 200
    other = connect(MOVIL, "tecnico2@a.example")
    accepted = act(other, expired, "transfer/accept", offer(db, expired, "transfer/accept"))
    assert accepted.status_code == 200
    saved = row(db, "incidencia", expired)
    assert saved.tecnico_responsable_id == second
    assert (saved.espera_respuesta, saved.fecha_limite_respuesta) == (True, limit)
    let_pass(db, 2 * HOURS)
    see(device(ADMIN), expired)
    check_returned(db, expired, "SIN_RESPUESTA")


def test_a_late_reopening_does_not_apply_to_another_closure(device, db, expired):
    """Copia atrasada de la primera petición, cuando ya se cerró sola otra vez."""
    first = {"fecha_cierre": see(device(JEFE), expired)["fecha_cierre"]}
    assert act(device(TRABAJADOR), expired, "reopen", first).status_code == 200
    assert say(device(TECNICO), expired).status_code == 201
    assert act(device(TECNICO), expired, "resolve").status_code == 200
    let_pass(db, 48 * HOURS)
    assert see(device(JEFE), expired)["puede_reabrirse"]
    before = everything(db)
    late = act(device(TRABAJADOR), expired, "reopen", first)
    assert code(late) == (409, "INCIDENCIA_NO_REABRIBLE")
    assert everything(db) == before


def test_a_late_confirmation_is_not_taken_for_a_repeated_one(device, db, resolved):
    """Confirmó la segunda solución con las mismas estrellas que la primera petición."""
    who = device(TRABAJADOR)
    first = see(who, resolved)["fecha_resolucion"]
    assert act(who, resolved, "continue").status_code == 200
    assert act(device(TECNICO), resolved, "resolve").status_code == 200
    second = see(who, resolved)["fecha_resolucion"]
    answers = [
        act(who, resolved, "confirm", {"calificacion": 5, "fecha_resolucion": date})
        for date in (second, second, first)
    ]
    assert [a.status_code for a in answers[:2]] == [200, 200]
    assert code(answers[2]) == CLOSED
    assert len(rows(db, "evaluacion_incidencia")) == 1


# --- Consultar cuando vence un plazo ---


@pytest.fixture
def busy(db, migrated_engine, resolved, monkeypatch):
    """Ya venció, pero otra operación la ocupa."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.5)
    let_pass(db, 48 * HOURS)
    with Session(migrated_engine) as holder:
        query = text("SELECT 1 FROM incidencia WHERE id = :id FOR UPDATE")
        holder.execute(query, {"id": resolved})
        yield resolved


@pytest.mark.parametrize(
    ("rol", "path"),
    [
        *product((ADMIN, TECNICO, JEFE, TRABAJADOR), ("/incidents", "/incidents/{id}")),
        *product((ADMIN, TECNICO), ("/incidents/{id}/events",)),
        *product((ADMIN, TECNICO), ("/incidents/{id}/assignments",)),
    ],
)
def test_what_expired_is_never_shown_as_it_was(device, busy, rol, path):
    """No se puede actualizar a tiempo: se pide repetir la consulta."""
    answer = device(rol).call("GET", path.replace("{id}", str(busy)))
    assert code(answer) == (503, "CUENTA_OCUPADA")


def test_a_busy_incident_does_not_stop_other_queries(device, busy, monkeypatch):
    """Ni los avisos, ni la bandeja, ni las conversaciones dependen de ella."""

    def fail(*_, **__):
        raise AssertionError("no había nada que esperar")

    monkeypatch.setattr(deadlines, "_process", fail)
    for path in ("/notifications", "/notifications/unread", "/conversations"):
        assert device(JEFE).call("GET", path).status_code == 200
    for path in ("/attention/tray", "/attention/pending", "/attention/technicians"):
        assert device(ADMIN).call("GET", path).status_code == 200


def test_offers_do_not_depend_on_other_incidents(
    device, db, org, migrated_engine, expired, monkeypatch
):
    """Venció una reapertura ocupada, que nadie derivó a quien consulta."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.5)
    act(device(TRABAJADOR), expired, "reopen")
    let_pass(db, 2 * HOURS)
    with Session(migrated_engine) as holder:
        query = text("SELECT 1 FROM incidencia WHERE id = :id FOR UPDATE")
        holder.execute(query, {"id": expired})
        pending = device(TECNICO).call("GET", "/attention/pending")
        tray = device(TECNICO).call("GET", "/attention/tray")
    assert (pending.status_code, pending.json()["elementos"]) == (200, [])
    # En la bandeja sí tendría que estar.
    assert code(tray) == (503, "CUENTA_OCUPADA")


def test_filters_leave_out_what_is_busy(device, org, busy):
    call = device(ADMIN).call
    for other in (
        f"ruc_id={org['other_ruc']}",
        f"cliente_id={org['other_client']}",
        "de=MIAS",
    ):
        answer = call("GET", f"/incidents?{other}")
        assert (answer.status_code, answer.json()["elementos"]) == (200, []), other
    for same in (f"ruc_id={org['ruc']}", f"cliente_id={org['client']}", "estado=CERRADA"):
        assert code(call("GET", f"/incidents?{same}")) == (503, "CUENTA_OCUPADA"), same


@pytest.mark.parametrize(
    ("states", "depends"),
    [
        (["CERRADA"], False),
        (["RESUELTA", "CERRADA"], False),
        (["ABIERTA"], True),
        (["EN_ATENCION"], True),
        (["CERRADA", "ABIERTA"], True),
    ],
)
def test_a_state_filter_leaves_out_other_deadlines(
    device, db, migrated_engine, expired, monkeypatch, states, depends
):
    """Una reapertura sin responder pasa de en atención a abierta, no a cerrada."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.5)
    act(device(TRABAJADOR), expired, "reopen")
    let_pass(db, 2 * HOURS)
    path = "/incidents?" + "&".join(f"estado={state}" for state in states)
    with Session(migrated_engine) as holder:
        holder.execute(text("SELECT 1 FROM incidencia FOR UPDATE"))
        answer = device(ADMIN).call("GET", path)
    assert answer.status_code == (503 if depends else 200)


@pytest.fixture
def unanswered(db, device, migrated_engine, expired, monkeypatch):
    """Reabierta, venció el plazo para responder y otra operación la ocupa."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.5)
    act(device(TRABAJADOR), expired, "reopen")
    let_pass(db, 2 * HOURS)
    with Session(migrated_engine) as holder:
        query = text("SELECT 1 FROM incidencia WHERE id = :id FOR UPDATE")
        holder.execute(query, {"id": expired})
        yield expired


def test_what_was_not_answered_is_still_a_duplicate(device, org, unanswered):
    """Sigue sin cerrar, venza o no ese plazo: el aviso no depende de él."""
    body = envelope(ruc_id=org["ruc"], descripcion="Otro problema distinto")
    answer = device(TRABAJADOR).call("POST", "/incidents", body)
    assert code(answer) == (409, "POSIBLES_DUPLICADOS")
    assert [i["id"] for i in answer.json()["incidencias"]] == [unanswered]


def test_a_new_problem_does_not_wait_for_the_others(device, org, busy, monkeypatch):
    """Ya confirmó que es otro: da igual si venció la anterior."""

    def fail(*_, **__):
        raise AssertionError("no había nada que esperar")

    monkeypatch.setattr(deadlines, "_process", fail)
    assert reported(device(TRABAJADOR), org["ruc"]) > busy


def test_repeating_a_report_that_is_busy(device, db, org, migrated_engine, monkeypatch):
    """Su respuesta muestra el estado: si no se puede actualizar, se pide repetir."""
    who = device(TRABAJADOR)
    body = envelope(ruc_id=org["ruc"], descripcion="No tengo internet")
    id = who.call("POST", "/incidents", body).json()["id"]
    give(db, id, org[TECNICO])
    assert act(device(TECNICO), id, "resolve").status_code == 200
    let_pass(db, 48 * HOURS)
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.5)
    with Session(migrated_engine) as holder:
        holder.execute(text("SELECT 1 FROM incidencia FOR UPDATE"))
        for sure in (False, True):
            answer = who.call("POST", "/incidents", body | {"confirma_nueva": sure})
            assert code(answer) == (503, "CUENTA_OCUPADA")
    again = who.call("POST", "/incidents", body)
    assert (again.json()["id"], again.json()["estado"]) == (id, "CERRADA")


@pytest.mark.parametrize(
    ("query", "depends"),
    [
        ("", True),
        ("?estado=EN_ATENCION", True),
        ("?estado=ABIERTA", False),
        ("?estado=ABIERTA&estado=CERRADA", False),
    ],
)
def test_a_technician_only_waits_for_what_was_theirs(
    device, unanswered, query, depends
):
    """Al vencer deja de ser suya: nunca la vería como abierta."""
    answer = device(TECNICO).call("GET", f"/incidents{query}")
    if depends:
        assert code(answer) == (503, "CUENTA_OCUPADA")
    else:
        assert (answer.status_code, answer.json()["elementos"]) == (200, [])


@pytest.mark.parametrize("query", ["", "&estado=RESUELTA&estado=CERRADA"])
def test_a_page_only_waits_for_what_it_shows(device, db, org, busy, query):
    """La ocupada está en otra página, y cerrarla no cambia el total ni el orden."""
    later = reported(device(TRABAJADOR), org["ruc"])
    if query:
        give(db, later, org[TECNICO])
        assert act(device(TECNICO), later, "resolve").status_code == 200

    def page(number, more=query):
        path = f"/incidents?por_pagina=1&pagina={number}{more}"
        return device(ADMIN).call("GET", path)

    first = page(1)
    assert first.status_code == 200, first.text
    assert [i["id"] for i in first.json()["elementos"]] == [later]
    assert first.json()["total"] == 2
    assert code(page(2)) == (503, "CUENTA_OCUPADA")
    # Con este filtro cambiaría el total.
    assert code(page(1, "&estado=RESUELTA")) == (503, "CUENTA_OCUPADA")


def test_a_page_may_ask_to_repeat_without_need(
    device, db, org, foreign, migrated_engine, monkeypatch
):
    """Limitación conocida: solo pide repetir, y al liberarse responde bien.

    En la página está una solución vencida y ocupada. Otra incidencia, también vencida,
    volverá a estar abierta y ocupará su lugar, así que no haría falta esperar por la
    primera. Los plazos se aplican por orden y la ocupada consume todo el tiempo.
    """
    old = reported(device(TRABAJADOR), org["ruc"])
    new = reported(device(JEFE), org["ruc"])
    for id in (new, old):
        give(db, id, org[TECNICO])
        assert act(device(TECNICO), id, "resolve").status_code == 200
        if id == new:
            let_pass(db, 48 * HOURS)
            assert act(device(JEFE), new, "reopen").status_code == 200
    let_pass(db, 48 * HOURS)
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.5)
    stranger = acting_as(migrated_engine, foreign[ADMIN])
    states = "estado=ABIERTA&estado=RESUELTA&estado=CERRADA"
    path = f"/incidents?por_pagina=1&{states}"
    before = everything(db)
    # La sesión de cada consulta anota su actividad: no se compara.
    before.pop("sesion_usuario", None)
    with Session(migrated_engine) as holder:
        query = text("SELECT 1 FROM incidencia WHERE id = :id FOR UPDATE")
        holder.execute(query, {"id": old})
        answer = device(ADMIN).call("GET", path)
        # Solo pide repetir: no entrega ningún dato, ni actual ni atrasado.
        assert code(answer) == (503, "CUENTA_OCUPADA")
        assert set(answer.json()) == {"detail", "codigo"}
        # No cambió nada: ni incidencias, ni avisos, ni historial.
        after = everything(db)
        after.pop("sesion_usuario", None)
        assert after == before
        # Quien no la alcanza no espera por ella ni la ve.
        with Session(migrated_engine) as session:
            options = {"de": DeQuien.TODAS, "ruc_id": None, "cliente_id": None}
            page = {"limit": 1, "offset": 0}
            reading = incidents.matching(stranger.access, **options)
            scope = incidents.changes_the_page(stranger.access, reading, [], **page)
            security.open_on_time(session, stranger, scope)
            seen = incidents.list_incidents(
                session, stranger.access.usuario_id, estados=[], **options, **page
            )
            assert seen == ([], 0)
    for number, expected in ((1, (new, "ABIERTA")), (2, (old, "CERRADA"))):
        found = device(ADMIN).call("GET", f"{path}&pagina={number}").json()
        shown = [(i["id"], i["estado"]) for i in found["elementos"]]
        assert (shown, found["total"]) == ([expected], 2)
    # El técnico perdió la que no respondió y conserva la que cerró.
    mine = device(TECNICO).call("GET", "/incidents").json()["elementos"]
    assert [i["id"] for i in mine] == [old]
    # Cada plazo se aplicó una sola vez.
    kinds = [e.tipo for e in rows(db, "evento_incidencia", incidencia_id=old)]
    assert kinds.count("CERRADA_SIN_CONFIRMAR") == 1
    kinds = [e.tipo for e in rows(db, "evento_incidencia", incidencia_id=new)]
    assert kinds.count("DEVUELTA_A_BANDEJA") == 1
    assert len(rows(db, "solicitud_atencion", estado="PENDIENTE")) == 1


def test_a_page_may_save_what_expired_before_asking_to_repeat(
    device, db, org, foreign, migrated_engine, monkeypatch
):
    """Regla aceptada: guarda vencimientos legítimos, enteros y una vez, y pide repetir.

    Como en la anterior, con otra reabierta de número menor: su plazo se aplica antes de
    llegar a la ocupada.
    """
    first, busy, last = (
        reported(device(rol), org["ruc"]) for rol in (JEFE, TRABAJADOR, JEFE)
    )
    technician, owner = device(TECNICO), device(JEFE)
    for id in (first, last, busy):
        give(db, id, org[TECNICO])
        assert act(technician, id, "resolve").status_code == 200
        if id == last:
            let_pass(db, 48 * HOURS)
            for reopened in (first, last):
                assert act(owner, reopened, "reopen").status_code == 200
    # Otra con tiempo todavía y una vencida de otra proveedora: no deben cambiar.
    let_pass(db, 48 * HOURS)
    in_time = reported(device(TRABAJADOR), org["ruc"])
    give(db, in_time, org[TECNICO])
    assert act(technician, in_time, "resolve").status_code == 200
    fill(db, foreign, "RESUELTA", 1, "interval '-1 hour'")
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.5)
    states = "estado=ABIERTA&estado=CERRADA&estado=RESUELTA"
    path = f"/incidents?por_pagina=1&pagina=2&{states}"
    limits = {
        i.id: i.fecha_limite_confirmacion or i.fecha_limite_respuesta
        for i in rows(db, "incidencia")
    }
    current = rows(db, "asignacion_incidencia", estado="VIGENTE")
    current = {assignment.incidencia_id: assignment for assignment in current}
    before = everything(db)

    def new_rows(after, table):
        assert after[table][: len(before[table])] == before[table], table
        return after[table][len(before[table]) :]

    with Session(migrated_engine) as holder:
        query = text("SELECT 1 FROM incidencia WHERE id = :id FOR UPDATE")
        holder.execute(query, {"id": busy})
        answer = device(ADMIN).call("GET", path)
        assert code(answer) == (503, "CUENTA_OCUPADA")
        assert set(answer.json()) == {"detail", "codigo"}
        saved = everything(db)
        # Repetir mientras sigue ocupada no vuelve a aplicarlo. La otra reabierta puede
        # quedar pendiente: no ha perdido nada.
        assert code(device(ADMIN).call("GET", path)) == (503, "CUENTA_OCUPADA")
        assert everything(db) == saved

    # Solo cambió lo que corresponde a ese vencimiento, y entero.
    changed = {name for name in before if before[name] != saved[name]}
    assert changed == {
        "incidencia",
        "asignacion_incidencia",
        "solicitud_atencion",
        "evento_incidencia",
        "notificacion",
    }
    for table in ("incidencia", "asignacion_incidencia"):
        assert len(before[table]) == len(saved[table])
        pairs = zip(before[table], saved[table], strict=True)
        altered = [new for old, new in pairs if old != new]
        ids = [r.id if table == "incidencia" else r.incidencia_id for r in altered]
        assert ids == [first], table
    returned = row(db, "incidencia", first)
    assert (returned.estado, returned.tecnico_responsable_id) == ("ABIERTA", None)
    check_finished(db, current[first], "SIN_RESPUESTA", limits[first])
    events = [(e.incidencia_id, e.tipo) for e in new_rows(saved, "evento_incidencia")]
    assert events == [(first, "DEVUELTA_A_BANDEJA"), (first, "ATENCION_SOLICITADA")]
    (request,) = new_rows(saved, "solicitud_atencion")
    assert (request.incidencia_id, request.estado) == (first, "PENDIENTE")
    # Un aviso para cada persona de soporte de su proveedora, y para nadie más.
    sent = new_rows(saved, "notificacion")
    sent = sorted((n.incidencia_id, n.tipo, n.usuario_id) for n in sent)
    team = sorted((org[TECNICO], org[ADMIN], org["second_admin"]))
    assert sent == [(first, "INCIDENCIA_EN_BANDEJA", person) for person in team]

    # Al desaparecer el bloqueo, cada página es correcta.
    expected = [
        (in_time, "RESUELTA"),
        (last, "ABIERTA"),
        (busy, "CERRADA"),
        (first, "ABIERTA"),
    ]
    path = f"/incidents?por_pagina=1&{states}"
    for number, incident in enumerate(expected, 1):
        found = device(ADMIN).call("GET", f"{path}&pagina={number}").json()
        shown = [(i["id"], i["estado"]) for i in found["elementos"]]
        assert (shown, found["total"]) == ([incident], 4), number
    for id, kind in (
        (first, "DEVUELTA_A_BANDEJA"),
        (last, "DEVUELTA_A_BANDEJA"),
        (busy, "CERRADA_SIN_CONFIRMAR"),
    ):
        kinds = [e.tipo for e in rows(db, "evento_incidencia", incidencia_id=id)]
        # Las reabiertas se habían cerrado antes sin confirmar.
        assert kinds.count(kind) == 1, id
        pending = rows(db, "solicitud_atencion", incidencia_id=id, estado="PENDIENTE")
        assert len(pending) == (kind == "DEVUELTA_A_BANDEJA"), id
        reason = "SIN_RESPUESTA" if kind == "DEVUELTA_A_BANDEJA" else "CIERRE"
        check_finished(db, current[id], reason, limits[id])
    # Las devueltas están en la bandeja común, una vez cada una, y ya no son suyas.
    tray = technician.call("GET", "/attention/tray").json()["elementos"]
    assert [waiting["incidencia_id"] for waiting in tray] == [first, last]
    for id in (first, last):
        assert code(technician.call("GET", f"/incidents/{id}")) == DENIED
    # El vencimiento ajeno no se tocó: lo aplicará quien pueda alcanzarlo.
    (other,) = rows(db, "incidencia", empresa_proveedora_id=foreign["id"])
    assert other.estado == "RESUELTA"


@pytest.fixture
def expiring_while_reading(monkeypatch):
    """El plazo vence cuando ya se comprobó, antes de leer los datos."""

    def _expiring(elapsed):
        check, now = security.require_on_time, deadlines.current_time
        checks = []

        def check_and_expire(session, scope):
            check(session, scope)
            checks.append(scope)
            later = lambda session: now(session) + elapsed  # noqa: E731
            monkeypatch.setattr(deadlines, "current_time", later)

        monkeypatch.setattr(security, "require_on_time", check_and_expire)
        return checks

    return _expiring


READINGS = ["", "/{id}", "/{id}/messages", "/{id}/events", "/{id}/assignments"]


@pytest.mark.parametrize("path", [*READINGS, "/{id}/affected-person"])
def test_access_lost_while_reading_is_not_delivered(
    device, db, expired, expiring_while_reading, path
):
    """Vencen las 2 horas mientras se prepara la respuesta del técnico."""
    assert act(device(TRABAJADOR), expired, "reopen").status_code == 200
    path = "/incidents" + path.replace("{id}", str(expired))
    technician, manager = device(TECNICO), device(ADMIN)
    assert technician.call("GET", path).status_code == 200
    expiring_while_reading(2 * HOURS)
    answer = technician.call("GET", path)
    assert code(answer) == (503, "CUENTA_OCUPADA")
    assert set(answer.json()) == {"detail", "codigo"}
    # Al repetir ya no es suya.
    again = technician.call("GET", path)
    if path == "/incidents":
        assert (again.status_code, again.json()["elementos"]) == (200, [])
    else:
        assert code(again) == DENIED
    assert manager.call("GET", path).status_code == 200
    assert row(db, "incidencia", expired).estado == "ABIERTA"


@pytest.mark.parametrize("rol", [ADMIN, JEFE, TRABAJADOR])
def test_who_keeps_the_access_receives_what_was_read(
    device, expired, expiring_while_reading, rol
):
    """Para los demás, lo leído era correcto en ese instante: no hay que repetir."""
    assert act(device(TRABAJADOR), expired, "reopen").status_code == 200
    who = device(rol)
    expiring_while_reading(2 * HOURS)
    answer = who.call("GET", f"/incidents/{expired}")
    assert answer.status_code == 200
    assert answer.json()["estado"] in ("EN_ATENCION", "ATENDIDO")
    assert who.call("GET", f"/incidents/{expired}").json()["estado"] in (
        "ABIERTA",
        "PENDIENTE",
    )


def test_closing_while_reading_does_not_reject_it(
    device, db, resolved, expiring_while_reading
):
    """Vencen las 48 horas: el técnico conserva la lectura, aunque ya no pueda actuar."""
    technician = device(TECNICO)
    expiring_while_reading(48 * HOURS)
    answer = technician.call("GET", f"/incidents/{resolved}")
    assert (answer.status_code, answer.json()["estado"]) == (200, "RESUELTA")
    let_pass(db, 48 * HOURS)
    assert code(say(technician, resolved)) == CLOSED
    assert see(technician, resolved)["estado"] == "CERRADA"


def test_an_offer_that_ends_while_reading_is_not_delivered(
    device, connect, db, org, expired, expiring_while_reading
):
    second = add_person(
        db, TECNICO, mail="tecnico2@a.example", empresa_proveedora_id=org["id"]
    )
    update(
        db,
        "UPDATE usuario SET contrasena_hash = :hash WHERE id = :id",
        hash=CURRENT_HASH,
        id=second,
    )
    assert act(device(TRABAJADOR), expired, "reopen").status_code == 200
    body = {"tecnico_id": second, "motivo": "Red"}
    assert act(device(TECNICO), expired, "transfer", body).status_code == 200
    colleague = connect(MOVIL, "tecnico2@a.example")
    offers = colleague.call("GET", "/attention/pending").json()["elementos"]
    assert [o["incidencia_id"] for o in offers] == [expired]
    expiring_while_reading(2 * HOURS)
    answer = colleague.call("GET", "/attention/pending")
    assert code(answer) == (503, "CUENTA_OCUPADA")
    again = colleague.call("GET", "/attention/pending")
    assert (again.status_code, again.json()["elementos"]) == (200, [])


@pytest.mark.parametrize("path", ["messages", "affected-person"])
def test_what_does_not_show_the_state_does_not_wait(device, busy, path):
    """El cierre por falta de confirmación no cambia estos datos ni quién los ve."""
    for rol in (ADMIN, TECNICO, JEFE, TRABAJADOR):
        if path == "messages" or rol in (ADMIN, TECNICO):
            answer = device(rol).call("GET", f"/incidents/{busy}/{path}")
            assert answer.status_code == 200, (rol, answer.text)


@pytest.mark.parametrize("path", ["messages", "affected-person"])
def test_who_lost_the_incident_does_not_read_it(device, unanswered, path):
    """Al vencer las 2 horas el técnico pierde el acceso; los demás, no."""
    path = f"/incidents/{unanswered}/{path}"
    assert code(device(TECNICO).call("GET", path)) == (503, "CUENTA_OCUPADA")
    assert device(ADMIN).call("GET", path).status_code == 200


def test_what_expired_is_not_a_duplicate(device, db, org, resolved):
    """Reporta otro problema sin que nadie haya consultado la que ya venció."""
    let_pass(db, 48 * HOURS)
    body = envelope(ruc_id=org["ruc"], descripcion="Otro problema distinto")
    answer = device(TRABAJADOR).call("POST", "/incidents", body)
    assert answer.status_code == 201, answer.text
    assert row(db, "incidencia", resolved).estado == "CERRADA"


def test_repeating_a_report_shows_that_it_expired(device, db, org):
    body = envelope(ruc_id=org["ruc"], descripcion="No tengo internet")
    who = device(TRABAJADOR)
    id = who.call("POST", "/incidents", body).json()["id"]
    give(db, id, org[TECNICO])
    assert act(device(TECNICO), id, "resolve").status_code == 200
    let_pass(db, 48 * HOURS)
    again = who.call("POST", "/incidents", body)
    assert (again.json()["id"], again.json()["estado"]) == (id, "CERRADA")


def test_a_report_does_not_show_what_could_not_be_updated(device, org, busy, monkeypatch):
    """Está ocupada: no se dice que es un duplicado, se pide repetir."""
    body = envelope(ruc_id=org["ruc"], descripcion="Otro problema distinto")
    answer = device(TRABAJADOR).call("POST", "/incidents", body)
    assert code(answer) == (503, "CUENTA_OCUPADA")


def test_the_wait_is_shared_by_all_the_busy_ones(
    device, db, org, migrated_engine, resolved, monkeypatch
):
    monkeypatch.setattr(changes, "CHANGE_WAIT", 1)
    for _ in range(3):
        id = reported(device(TRABAJADOR), org["ruc"])
        give(db, id, org[TECNICO])
        assert act(device(TECNICO), id, "resolve").status_code == 200
    let_pass(db, 48 * HOURS)
    with Session(migrated_engine) as holder:
        holder.execute(text("SELECT 1 FROM incidencia FOR UPDATE"))
        start = monotonic()
        answer = device(ADMIN).call("GET", "/incidents")
        elapsed = monotonic() - start
    assert code(answer) == (503, "CUENTA_OCUPADA")
    # De una en una serían al menos 4 segundos.
    assert elapsed < 3


def test_it_may_expire_just_before_reading(device, db, resolved, monkeypatch):
    """Vence entre aplicar los plazos y leer: se aplica antes de responder."""
    calls = []

    def expires_later(session, scope, **options):
        calls.append(scope)
        if len(calls) == 1:
            let_pass(db, 48 * HOURS)
            return 0, 0
        return deadlines.process_deadlines(session, scope, **options)

    monkeypatch.setattr(security, "process_deadlines", expires_later)
    assert see(device(JEFE), resolved)["estado"] == "CERRADA"
    assert len(calls) == 2


def test_reopening_without_an_active_technician(device, db, org, expired):
    """Va a la bandeja en el momento, sin esperar dos horas (7.2)."""
    deactivate(db, "usuario", org[TECNICO])
    assert act(device(JEFE), expired, "reopen").json()["estado"] == "PENDIENTE"
    saved = row(db, "incidencia", expired)
    assert (saved.estado, saved.tecnico_responsable_id) == ("ABIERTA", None)
    assert saved.fecha_limite_respuesta is None
    request = rows(db, "solicitud_atencion")[-1]
    assert (request.origen, request.solicitada_por_usuario_id) == (
        "REAPERTURA",
        org[JEFE],
    )
    assert act(device(ADMIN), expired, "accept").status_code == 200


def test_an_inactive_person_does_not_reopen(device, db, org, expired):
    """Ni se ofrece ni se permite, aunque lo pida su jefe."""
    assert see(device(JEFE), expired)["puede_reabrirse"] is True
    deactivate(db, "usuario", org[TRABAJADOR])
    assert see(device(JEFE), expired)["puede_reabrirse"] is False
    assert code(act(device(JEFE), expired, "reopen")) == (409, "REGISTRO_INACTIVO")


def test_what_cannot_be_reopened(device, db, org, resolved):
    """Lo confirmado no se reabre: es un problema nuevo (6.7)."""
    confirm(device(TRABAJADOR), resolved)
    before = everything(db)
    answer = act(device(TRABAJADOR), resolved, "reopen")
    assert code(answer) == (409, "INCIDENCIA_NO_REABRIBLE")
    assert everything(db) == before


def test_nothing_of_this_works_with_an_inactive_ruc(device, db, org, resolved):
    deactivate(db, "ruc", org["ruc"])
    before = everything(db)
    suspended = (409, "INCIDENCIA_SUSPENDIDA")
    assert code(confirm(device(TRABAJADOR), resolved)) == suspended
    assert code(act(device(TRABAJADOR), resolved, "continue")) == suspended
    assert everything(db) == before


def test_an_inactive_ruc_does_not_reopen(device, db, org, expired):
    deactivate(db, "ruc", org["ruc"])
    assert see(device(JEFE), expired)["puede_reabrirse"] is False
    answer = act(device(JEFE), expired, "reopen")
    assert code(answer) == (409, "INCIDENCIA_SUSPENDIDA")
