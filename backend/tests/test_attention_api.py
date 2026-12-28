"""Bandeja común, reservas, derivaciones, intervenciones y prioridad, por HTTP."""

from uuid import uuid4

import pytest
from api_tools import MOVIL, code, deactivate, everything, update
from incident_tools import (
    PROBLEM,
    add_person,
    give,
    notices,
    offer,
    reported,
    row,
    rows,
    say,
)
from integrity_tools import CURRENT_HASH, email, insert

from app.models import Rol

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
DENIED = (403, "SIN_AUTORIZACION")
NOT_AVAILABLE = (409, "INCIDENCIA_NO_DISPONIBLE")
NOT_PENDING = (409, "YA_NO_PENDIENTE")
NOBODY = 2**63 - 1


@pytest.fixture
def second(db, org):
    """Otro técnico de la misma proveedora, con otro nombre."""
    id = add_person(
        db,
        TECNICO,
        mail="tecnico2@a.example",
        empresa_proveedora_id=org["id"],
        nombres="Luis",
        apellidos="Soto",
        contrasena_hash=CURRENT_HASH,
    )
    return id


@pytest.fixture
def device(connect, org, second):
    """El teléfono de cada rol y, con la clave «second», el del otro técnico."""
    devices = {rol: connect(MOVIL, email(rol)) for rol in Rol}
    devices["second"] = connect(MOVIL, "tecnico2@a.example")
    return devices.__getitem__


@pytest.fixture
def incident(device, org):
    """Una incidencia del trabajador, en la bandeja."""
    return reported(device(TRABAJADOR), org["ruc"])


@pytest.fixture
def attended(device, incident):
    """La misma, aceptada por el técnico."""
    assert act(device(TECNICO), incident, "accept").status_code == 200
    return incident


def answer_to(db, who, incident_id, step):
    """Responde a la última reserva o derivación, o la cancela."""
    return act(who, incident_id, step, offer(db, incident_id, step))


def act(who, incident_id, step, body=None, method="POST"):
    return who.call(method, f"/incidents/{incident_id}/{step}", body)


def see(who, path="tray"):
    answer = who.call("GET", f"/attention/{path}")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    if isinstance(body, dict):
        assert body["total"] == len(body["elementos"])
        return body["elementos"]
    return body


def states(db, incident_id, table="asignacion_incidencia"):
    return [r.estado for r in rows(db, table, incidencia_id=incident_id)]


# --- Bandeja ---


def test_the_tray_only_shows_number_and_date(device, db, incident):
    """La vista previa no lleva nada más: ni título, ni persona, ni RUC (7.3)."""
    (request,) = rows(db, "solicitud_atencion")
    for who in (ADMIN, TECNICO, "second"):
        answer = device(who).call("GET", "/attention/tray")
        (element,) = answer.json()["elementos"]
        assert element.keys() == {"incidencia_id", "fecha"}
        assert element["incidencia_id"] == incident
        assert element["fecha"][:19] == request.fecha_creacion.isoformat()[:19]
    # Antes de aceptar tampoco se puede abrir.
    for path in ("", "/messages", "/events", "/affected-person", "/assignments"):
        answer = device(TECNICO).call("GET", f"/incidents/{incident}{path}")
        assert code(answer) == DENIED, path


def test_what_the_tray_contains(device, db, org, foreign, incident):
    """Lo que espera a un técnico, de lo más antiguo a lo más reciente."""
    worker = device(TRABAJADOR)
    ids = [incident] + [reported(worker, org["ruc"]) for _ in range(5)]
    second, reserved, taken, late, suspended = ids[1:]
    body = {"tecnico_id": org[TECNICO]}
    assert act(device(ADMIN), reserved, "assignment", body).status_code == 200
    assert act(device("second"), taken, "accept").status_code == 200
    update(
        db,
        "UPDATE incidencia SET fecha_suspension = clock_timestamp() WHERE id = :id",
        id=suspended,
    )
    # La más antigua por fecha, aunque su número sea mayor.
    update(
        db,
        "UPDATE solicitud_atencion SET fecha_creacion = fecha_creacion"
        " - interval '1 day' WHERE incidencia_id = :id",
        id=late,
    )
    assert [e["incidencia_id"] for e in see(device(TECNICO))] == [late, incident, second]
    page = device(TECNICO).call("GET", "/attention/tray?por_pagina=2&pagina=2").json()
    assert ([e["incidencia_id"] for e in page["elementos"]], page["total"]) == (
        [second],
        3,
    )
    for table, id in (("ruc", org["ruc"]), ("cliente_empresarial", org["client"])):
        deactivate(db, table, id)
        assert see(device(TECNICO)) == []
        update(db, f"UPDATE {table} SET estado = true")


# --- Aceptar ---


def test_accepting_makes_a_responsible(device, db, org, incident):
    answer = act(device(TECNICO), incident, "accept")

    assert answer.status_code == 200
    body = answer.json()
    assert (body["estado"], body["responsable"]["id"]) == ("EN_ATENCION", org[TECNICO])
    (assignment,) = rows(db, "asignacion_incidencia")
    assert (assignment.origen, assignment.estado) == ("BANDEJA", "VIGENTE")
    assert assignment.tecnico_usuario_id == org[TECNICO]
    (request,) = rows(db, "solicitud_atencion")
    assert (request.estado, request.atendida_por_usuario_id) == ("ATENDIDA", org[TECNICO])
    assert assignment.fecha_inicio == request.fecha_atencion
    assert see(device("second")) == []

    # El cliente recibe el saludo con el nombre, y no quién es el responsable.
    seen = device(TRABAJADOR).call("GET", f"/incidents/{incident}").json()
    assert seen["estado"] == "ATENDIDO"
    assert "responsable" not in seen
    chat = device(TRABAJADOR).call("GET", f"/incidents/{incident}/messages").json()
    description, greeting = chat["elementos"]
    assert description["contenido"] == PROBLEM
    assert (greeting["tipo"], greeting["remitente"]) == ("SISTEMA", None)
    assert greeting["contenido"] == "Hola, soy Ana María Peña Ñahui. Voy a ayudarte."
    assert ("INCIDENCIA_ATENDIDA", org[TRABAJADOR]) in notices(db, incident)

    # Repetir la petición no cambia nada. Otra persona llega tarde.
    before = everything(db)
    assert act(device(TECNICO), incident, "accept").json() == body
    for late in ("second", ADMIN):
        assert code(act(device(late), incident, "accept")) == NOT_AVAILABLE
    assert everything(db) == before


def test_a_technician_can_attend_several(device, org):
    ids = [reported(device(TRABAJADOR), org["ruc"]) for _ in range(3)]
    for id in ids:
        assert act(device(TECNICO), id, "accept").status_code == 200
    found = device(TECNICO).call("GET", "/incidents").json()["elementos"]
    assert sorted(i["id"] for i in found) == ids


def test_the_administrator_can_attend(device, db, org, incident):
    assert act(device(ADMIN), incident, "accept").status_code == 200
    assert row(db, "incidencia", incident).tecnico_responsable_id == org[ADMIN]
    assert say(device(ADMIN), incident).status_code == 201


def test_attending_does_not_depend_on_any_permission(device, db, incident):
    update(db, "UPDATE permiso_rol SET habilitado = false")
    assert act(device(TECNICO), incident, "accept").status_code == 200
    assert say(device(TECNICO), incident).status_code == 201


@pytest.mark.parametrize("what", ["ruc", "suspendida", "cliente"])
def test_what_is_suspended_is_not_accepted(device, db, org, incident, what):
    if what == "suspendida":
        update(db, "UPDATE incidencia SET fecha_suspension = clock_timestamp()")
    else:
        table, key = {
            "ruc": ("ruc", "ruc"),
            "cliente": ("cliente_empresarial", "client"),
        }[what]
        deactivate(db, table, org[key])
    before = everything(db)
    assert code(act(device(TECNICO), incident, "accept")) == NOT_AVAILABLE
    assert everything(db) == before


# --- Hablar con un técnico ---


def test_asking_again_does_not_repeat_the_request(device, db, org, incident):
    """Mientras espera y mientras la atienden (M2)."""
    before = everything(db)
    for rol in (TRABAJADOR, JEFE):
        answer = act(device(rol), incident, "attention-request")
        assert (answer.status_code, answer.json()["estado"]) == (200, "PENDIENTE")
    assert everything(db) == before
    give(db, incident, org[TECNICO])
    before = everything(db)
    answer = act(device(TRABAJADOR), incident, "attention-request")
    assert (answer.status_code, answer.json()["estado"]) == (200, "ATENDIDO")
    assert everything(db) == before


def test_asking_when_it_is_solved_or_closed(device, db, attended):
    update(
        db,
        "UPDATE incidencia SET estado = 'RESUELTA', fecha_resolucion = now(),"
        " fecha_limite_confirmacion = now() + interval '48 hours'",
    )
    answer = act(device(TRABAJADOR), attended, "attention-request")
    assert code(answer) == (409, "INCIDENCIA_POR_CONFIRMAR")
    update(
        db,
        "UPDATE incidencia SET estado = 'CERRADA', motivo_cierre = 'CONFIRMADA',"
        " fecha_cierre = now(), fecha_limite_confirmacion = NULL",
    )
    answer = act(device(TRABAJADOR), attended, "attention-request")
    assert code(answer) == (409, "INCIDENCIA_CERRADA")


# --- Reservas ---


def test_a_reservation_waits_for_the_technician(device, db, org, second, incident):
    answer = act(device(ADMIN), incident, "assignment", {"tecnico_id": second})
    assert answer.status_code == 200
    # Sigue sin responsable, y el cliente la ve pendiente.
    assert (answer.json()["estado"], answer.json()["responsable"]) == ("ABIERTA", None)
    seen = device(TRABAJADOR).call("GET", f"/incidents/{incident}").json()
    assert seen["estado"] == "PENDIENTE"
    (assignment,) = rows(db, "asignacion_incidencia")
    assert (assignment.estado, assignment.tecnico_usuario_id) == ("PENDIENTE", second)
    assert assignment.asignada_por_usuario_id == org[ADMIN]

    # Solo la conoce ese técnico, con la misma vista previa.
    assert see(device(TECNICO)) == see(device(TECNICO), "pending") == []
    (pending,) = see(device("second"), "pending")
    assert pending.keys() == {"incidencia_id", "fecha", "tipo", "oferta_id"}
    assert pending["oferta_id"] == assignment.id
    assert (pending["incidencia_id"], pending["tipo"]) == (incident, "ASIGNACION")
    assert code(device("second").call("GET", f"/incidents/{incident}")) == DENIED
    before = everything(db)
    for other in (TECNICO, ADMIN):
        assert code(act(device(other), incident, "accept")) == NOT_AVAILABLE
    assert code(answer_to(db, device(TECNICO), incident, "assignment/reject")) == DENIED
    again = act(device(ADMIN), incident, "assignment", {"tecnico_id": org[TECNICO]})
    assert code(again) == NOT_AVAILABLE
    assert everything(db) == before

    assert act(device("second"), incident, "accept").status_code == 200
    (assignment,) = rows(db, "asignacion_incidencia")
    assert (assignment.origen, assignment.estado) == ("ADMINISTRADOR", "VIGENTE")
    assert row(db, "incidencia", incident).tecnico_responsable_id == second
    assert states(db, incident, "solicitud_atencion") == ["ATENDIDA"]


def test_only_what_a_technician_can_accept_is_reserved(device, db, second, incident):
    """Abierta pero sin solicitud: no se crea la oferta ni se avisa a nadie."""
    update(
        db,
        "UPDATE solicitud_atencion SET estado = 'ATENDIDA',"
        " atendida_por_usuario_id = :id, fecha_atencion = clock_timestamp()",
        id=second,
    )
    before = everything(db)
    answer = act(device(ADMIN), incident, "assignment", {"tecnico_id": second})
    assert code(answer) == NOT_AVAILABLE
    assert everything(db) == before


@pytest.mark.parametrize("step", ["cancel", "reject"])
def test_a_reservation_that_ends_returns_to_the_tray(
    device, db, org, second, incident, step
):
    act(device(ADMIN), incident, "assignment", {"tecnico_id": second})
    actor = {"cancel": ADMIN, "reject": "second"}[step]
    done = answer_to(db, device(actor), incident, f"assignment/{step}")
    assert done.status_code == {"cancel": 200, "reject": 204}[step]
    assert states(db, incident) == [{"cancel": "CANCELADA", "reject": "RECHAZADA"}[step]]
    assert states(db, incident, "solicitud_atencion") == ["PENDIENTE"]
    assert [e["incidencia_id"] for e in see(device(TECNICO))] == [incident]
    assert see(device("second"), "pending") == []
    team = (org[ADMIN], org["second_admin"], org[TECNICO], second)
    # Al reportarla y al volver: a todo el equipo, sin excepciones.
    in_tray = [p for kind, p in notices(db, incident) if kind == "INCIDENCIA_EN_BANDEJA"]
    assert sorted(in_tray) == sorted(team * 2)
    if step == "reject":
        for admin in (org[ADMIN], org["second_admin"]):
            assert ("ASIGNACION_RECHAZADA", admin) in notices(db, incident)
    before = everything(db)
    again = answer_to(db, device(actor), incident, f"assignment/{step}")
    assert code(again) == NOT_PENDING
    assert everything(db) == before
    # Después la puede aceptar cualquiera, también quien la rechazó.
    assert act(device("second"), incident, "accept").status_code == 200


@pytest.mark.parametrize("step", ["cancel", "reject"])
def test_a_late_answer_does_not_end_another_reservation(
    device, db, second, incident, step
):
    """Responde a una que se canceló, cuando ya hay otra para la misma persona."""
    choice, actor = {"tecnico_id": second}, {"cancel": ADMIN, "reject": "second"}[step]
    act(device(ADMIN), incident, "assignment", choice)
    old = offer(db, incident, "assignment")
    assert act(device(ADMIN), incident, "assignment/cancel", old).status_code == 200
    act(device(ADMIN), incident, "assignment", choice)
    before = everything(db)
    late = act(device(actor), incident, f"assignment/{step}", old)
    assert code(late) == NOT_PENDING
    assert everything(db) == before


def test_who_can_be_chosen(device, db, org, foreign, incident):
    """Solo un técnico activo de la misma proveedora. No se dice por qué no."""
    inactive = add_person(
        db, TECNICO, mail="x@a.example", empresa_proveedora_id=org["id"], estado=False
    )
    before = everything(db)
    wrong = [inactive, foreign[TECNICO], org[ADMIN], org[JEFE], NOBODY]
    answers = {
        act(device(ADMIN), incident, "assignment", {"tecnico_id": id}).content
        for id in wrong
    }
    assert len(answers) == 1
    answer = act(device(ADMIN), incident, "assignment", {"tecnico_id": inactive})
    assert code(answer) == (409, "TECNICO_NO_DISPONIBLE")
    assert everything(db) == before

    act(device(TECNICO), incident, "accept")
    before = everything(db)
    for id in [*wrong, org[TECNICO]]:
        body = {"tecnico_id": id, "motivo": "Red"}
        answer = act(device(TECNICO), incident, "transfer", body)
        assert code(answer) == (409, "TECNICO_NO_DISPONIBLE")
    assert everything(db) == before


def test_what_is_attended_is_not_reserved(device, db, second, attended):
    answer = act(device(ADMIN), attended, "assignment", {"tecnico_id": second})
    assert code(answer) == NOT_AVAILABLE


def test_colleagues_are_the_minimum(device, db, org, foreign, second):
    """Los otros técnicos activos: nombres, apellidos e identificador (M9)."""
    add_person(
        db, TECNICO, mail="x@a.example", empresa_proveedora_id=org["id"], estado=False
    )
    other = {"id": second, "nombres": "Luis", "apellidos": "Soto"}
    me = {"id": org[TECNICO], "nombres": "Ana María", "apellidos": "Peña Ñahui"}
    assert see(device(TECNICO), "technicians") == [other]
    assert see(device("second"), "technicians") == [me]
    assert see(device(ADMIN), "technicians") == [me, other]


# --- Derivaciones ---


@pytest.fixture
def transferred(device, second, attended):
    """El técnico la derivó al otro, que todavía no responde."""
    body = {"tecnico_id": second, "motivo": "Hay que revisar la red"}
    assert act(device(TECNICO), attended, "transfer", body).status_code == 200
    return attended


def test_a_transfer_waits_for_the_other_technician(
    device, db, org, second, transferred
):
    """Hasta que acepta, el responsable es el mismo y el otro solo ve el número."""
    assert row(db, "incidencia", transferred).tecnico_responsable_id == org[TECNICO]
    (pending,) = see(device("second"), "pending")
    assert (pending["incidencia_id"], pending["tipo"]) == (transferred, "DERIVACION")
    assert "red" not in str(pending)
    assert code(device("second").call("GET", f"/incidents/{transferred}")) == DENIED
    assert say(device(TECNICO), transferred).status_code == 201
    # Una sola pendiente.
    body = {"tecnico_id": second, "motivo": "Otra vez"}
    for who in (TECNICO, ADMIN):
        answer = act(device(who), transferred, "transfer", body)
        assert code(answer) == (409, "DERIVACION_PENDIENTE")

    before = rows(db, "mensaje")
    answer = answer_to(db, device("second"), transferred, "transfer/accept")
    assert answer.status_code == 200
    assert answer.json()["responsable"]["id"] == second
    old, new = rows(db, "asignacion_incidencia")
    assert (old.estado, old.motivo_fin) == ("FINALIZADA", "DERIVACION")
    assert (new.estado, new.origen, new.tecnico_usuario_id) == (
        "VIGENTE",
        "DERIVACION",
        second,
    )
    assert ("DERIVACION_ACEPTADA", org[TECNICO]) in notices(db, transferred)

    # Quien acepta ve el historial completo; el anterior pierde el acceso.
    found = device("second").call("GET", f"/incidents/{transferred}/messages").json()
    assert [m["contenido"] for m in found["elementos"]] == [
        *(m.contenido for m in before),
        "Hola, soy Luis Soto. Voy a ayudarte.",
    ]
    for path in ("", "/messages", "/events", "/assignments", "/affected-person"):
        answer = device(TECNICO).call("GET", f"/incidents/{transferred}{path}")
        assert code(answer) == DENIED
    assert code(say(device(TECNICO), transferred)) == DENIED
    # El cliente no sabe nada de la derivación.
    assert "DERIVACION" not in {
        kind.split("_")[0]
        for kind, person in notices(db, transferred)
        if person in (org[TRABAJADOR], org[JEFE])
    }


@pytest.mark.parametrize(
    ("step", "who"), [("reject", "second"), ("cancel", TECNICO), ("cancel", ADMIN)]
)
def test_a_transfer_that_ends_changes_nothing_else(
    device, db, org, transferred, step, who
):
    before = row(db, "incidencia", transferred)
    answer = answer_to(db, device(who), transferred, f"transfer/{step}")
    assert answer.status_code == {"cancel": 200, "reject": 204}[step]
    assert row(db, "incidencia", transferred) == before
    assert states(db, transferred) == ["VIGENTE"]
    assert see(device("second"), "pending") == []
    unchanged = everything(db)
    for late in ("accept", "reject"):
        answer = answer_to(db, device("second"), transferred, f"transfer/{late}")
        assert code(answer) == NOT_PENDING
    answer = answer_to(db, device(TECNICO), transferred, "transfer/cancel")
    assert code(answer) == NOT_PENDING
    assert everything(db) == unchanged
    # Se puede proponer otra, y el historial conserva las dos.
    body = {"tecnico_id": see(device(TECNICO), "technicians")[0]["id"], "motivo": "Sí"}
    assert act(device(TECNICO), transferred, "transfer", body).status_code == 200
    history = act(device(TECNICO), transferred, "assignments", method="GET").json()
    assert len(history["derivaciones"]) == 2


@pytest.mark.parametrize("step", ["accept", "reject", "cancel"])
def test_a_late_answer_does_not_end_another_transfer(
    device, db, second, transferred, step
):
    old = offer(db, transferred, "transfer")
    assert act(device(TECNICO), transferred, "transfer/cancel", old).status_code == 200
    body = {"tecnico_id": second, "motivo": "Otra cosa"}
    assert act(device(ADMIN), transferred, "transfer", body).status_code == 200
    before = everything(db)
    actor = TECNICO if step == "cancel" else "second"
    late = act(device(actor), transferred, f"transfer/{step}", old)
    assert code(late) == NOT_PENDING
    assert everything(db) == before
    # La nueva sigue esperando su propia respuesta.
    assert answer_to(
        db, device("second"), transferred, "transfer/accept"
    ).status_code == 200


def test_only_the_receiver_answers_a_transfer(device, db, org, transferred):
    before = everything(db)
    for who in (TECNICO, ADMIN, TRABAJADOR, JEFE):
        for step in ("accept", "reject"):
            answer = answer_to(db, device(who), transferred, f"transfer/{step}")
            assert code(answer) == DENIED
    answer = answer_to(db, device("second"), transferred, "transfer/cancel")
    assert code(answer) == DENIED
    # Aceptarla de la bandeja tampoco sirve: ya tiene responsable.
    assert code(act(device("second"), transferred, "accept")) == NOT_AVAILABLE
    assert everything(db) == before


def test_the_administrator_can_transfer(device, db, org, second, attended):
    """Deriva la del técnico: se avisa a los dos de la respuesta."""
    body = {"tecnico_id": second, "motivo": "Reparto"}
    assert act(device(ADMIN), attended, "transfer", body).status_code == 200
    (transfer,) = rows(db, "derivacion_incidencia")
    assert transfer.origen_usuario_id == org[TECNICO]
    assert transfer.solicitada_por_usuario_id == org[ADMIN]
    answer = answer_to(db, device("second"), attended, "transfer/reject")
    assert answer.status_code == 204
    told = notices(db, attended)
    for person in (org[TECNICO], org[ADMIN]):
        assert ("DERIVACION_RECHAZADA", person) in told


def test_only_what_is_in_attention_is_transferred(device, db, second, incident):
    body = {"tecnico_id": second, "motivo": "Red"}
    answer = act(device(ADMIN), incident, "transfer", body)
    assert code(answer) == (409, "INCIDENCIA_SIN_ATENDER")


# --- Intervenciones, prioridad y datos de la persona ---


def test_an_intervention_is_kept_in_the_history(device, db, attended):
    body = {"descripcion": "Llamada de 10 minutos"}
    for who in (TECNICO, ADMIN):
        assert act(device(who), attended, "interventions", body).status_code == 200
    events = device(TECNICO).call("GET", f"/incidents/{attended}/events").json()
    last = events["elementos"][-1]
    assert (last["tipo"], last["detalle"]) == ("INTERVENCION", body)
    chat = device(TRABAJADOR).call("GET", f"/incidents/{attended}/messages")
    assert "Llamada" not in chat.text
    for wrong in ({"descripcion": " "}, {"descripcion": "x" * 501}, {}):
        answer = act(device(TECNICO), attended, "interventions", wrong)
        assert code(answer) == (422, "DATOS_INVALIDOS")


def test_nobody_intervenes_before_accepting(device, incident):
    answer = act(device(ADMIN), incident, "interventions", {"descripcion": "Llamada"})
    assert code(answer) == (409, "INCIDENCIA_SIN_ATENDER")


def test_every_priority_is_kept_with_its_reason(device, db, attended):
    def change(who, prioridad, motivo):
        body = {"prioridad": prioridad, "motivo": motivo}
        return act(device(who), attended, "priority", body, "PUT")

    assert change(TECNICO, "ALTA", "No puede vender").status_code == 200
    answer = change(ADMIN, "BAJA", "Tiene otra caja")
    assert (answer.json()["prioridad"], answer.json()["motivo_prioridad"]) == (
        "BAJA",
        "Tiene otra caja",
    )
    before = everything(db)
    assert change(ADMIN, "BAJA", "Tiene otra caja").status_code == 200
    assert everything(db) == before  # Repetirlo no hace nada.
    changes = [
        e.detalle for e in rows(db, "evento_incidencia") if e.tipo == "PRIORIDAD_CAMBIADA"
    ]
    assert changes == [
        {"valor_anterior": None, "valor_nuevo": "ALTA", "motivo": "No puede vender"},
        {"valor_anterior": "ALTA", "valor_nuevo": "BAJA", "motivo": "Tiene otra caja"},
    ]
    for prioridad, motivo in (("ALTA", ""), ("URGENTE", "Sí"), (None, "Sí")):
        assert code(change(TECNICO, prioridad, motivo)) == (422, "DATOS_INVALIDOS")
    seen = device(TRABAJADOR).call("GET", f"/incidents/{attended}").text
    assert "BAJA" not in seen and "prioridad" not in seen


def test_the_technician_sees_the_affected_person(device, db, org, attended):
    """Datos y direcciones, primero la principal (8.1). No las anteriores."""
    db.rollback()
    connection = db.connection()
    owner = {
        "usuario_id": org[TRABAJADOR],
        "cliente_empresarial_id": org["client"],
        "ruc_id": org["ruc"],
    }
    second, old = (
        insert(connection, "direccion_ruc", ruc_id=org["ruc"], direccion=name)
        for name in ("Jr. Segundo 2", "Jr. Anterior 3")
    )
    insert(
        connection,
        "usuario_direccion",
        direccion_ruc_id=second,
        es_principal=False,
        **owner,
    )
    insert(connection, "usuario_direccion", direccion_ruc_id=org["address"], **owner)
    insert(
        connection,
        "usuario_direccion",
        direccion_ruc_id=old,
        es_principal=False,
        fecha_asignacion="2020-01-01T00:00:00Z",
        fecha_fin="2021-01-01T00:00:00Z",
        **owner,
    )
    db.commit()
    found = act(device(TECNICO), attended, "affected-person", method="GET").json()
    assert found.keys() == {
        "id",
        "nombres",
        "apellidos",
        "rol",
        "correo",
        "telefono",
        "direcciones",
    }
    assert (found["id"], found["rol"]) == (org[TRABAJADOR], TRABAJADOR)
    assert [(a["direccion"], a["es_principal"]) for a in found["direcciones"]] == [
        ("Jr. Imaginario 200", True),
        ("Jr. Segundo 2", False),
    ]
    assert found["direcciones"][0]["ruc"]["id"] == org["ruc"]

    # Una desactivada conserva su asignación, pero se distingue.
    def active():
        answer = act(device(TECNICO), attended, "affected-person", method="GET")
        return [a["activa"] for a in answer.json()["direcciones"]]

    assert active() == [True, True]
    deactivate(db, "direccion_ruc", second)
    assert active() == [True, False]
    deactivate(db, "ruc", org["ruc"])
    assert active() == [False, False]


def test_nothing_works_while_it_is_suspended(device, db, org, second, transferred):
    """Toda operación de atención se detiene, y la lista de pendientes la omite."""
    deactivate(db, "ruc", org["ruc"])
    before = everything(db)
    body = {"tecnico_id": second, "motivo": "Red"}
    late = offer(db, transferred, "transfer")
    requests = [
        (TRABAJADOR, "attention-request", None, "POST"),
        (ADMIN, "assignment", body, "POST"),
        (TECNICO, "transfer", body, "POST"),
        (TECNICO, "transfer/cancel", late, "POST"),
        ("second", "transfer/accept", late, "POST"),
        ("second", "transfer/reject", late, "POST"),
        (TECNICO, "interventions", {"descripcion": "Llamada"}, "POST"),
        (TECNICO, "priority", {"prioridad": "ALTA", "motivo": "Sí"}, "PUT"),
    ]
    for who, step, data, method in requests:
        answer = act(device(who), transferred, step, data, method)
        assert code(answer) == (409, "INCIDENCIA_SUSPENDIDA"), step
    assert see(device("second"), "pending") == []
    assert everything(db) == before


def test_a_reservation_cannot_end_while_it_is_suspended(
    device, db, org, second, incident
):
    act(device(ADMIN), incident, "assignment", {"tecnico_id": second})
    deactivate(db, "ruc", org["ruc"])
    before = everything(db)
    for who, step in ((ADMIN, "cancel"), ("second", "reject")):
        answer = answer_to(db, device(who), incident, f"assignment/{step}")
        assert code(answer) == (409, "INCIDENCIA_SUSPENDIDA")
    assert code(act(device("second"), incident, "accept")) == NOT_AVAILABLE
    assert everything(db) == before


def test_messages_cannot_be_sent_as_the_application(device, db, attended):
    """El tipo del mensaje no se puede elegir."""
    body = {"tipo": "SISTEMA", "identificador_envio": str(uuid4())}
    assert say(device(TRABAJADOR), attended, **body).json()["tipo"] == "USUARIO"
