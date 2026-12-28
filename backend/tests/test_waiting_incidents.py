"""Lo mismo que test_waiting_api.py, para conversaciones, incidencias y avisos.

Una sesión cerrada durante la espera no guarda nada, y lo ajeno responde igual que lo
inexistente aunque esté ocupado.
"""

from datetime import UTC, datetime

import pytest
from api_tools import MOVIL, code, deactivate, everything, update
from attention_effects import close_unconfirmed
from incident_tools import (
    CASE_WRITES,
    PROBLEM,
    add_person,
    conversation_of,
    envelope,
    give,
    offer,
    reported,
    row,
    rows,
)
from integrity_tools import email, insert
from sqlalchemy import text
from sqlalchemy.orm import Session
from test_waiting_api import HOLD_PROVIDER, MISSING, saved_data, while_waiting

from app.models import Rol
from app.services import changes

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
# Una solución de ahora mismo, para responder a ella.
SOLVED = {"fecha_resolucion": datetime.now(UTC).isoformat()}
BUSY = [
    "empresa_proveedora",
    "cliente_empresarial",
    "ruc",
    "usuario",
    "conversacion",
    "incidencia",
    "notificacion",
]


@pytest.fixture
def org(db, org):
    """org, con otro técnico."""
    second = add_person(
        db, TECNICO, mail="tecnico2@x.example", empresa_proveedora_id=org["id"]
    )
    return org | {"second": second}


def ready_for(db, path, id, org):
    """Deja la incidencia en el estado en que esa operación tiene efecto."""
    step = path.removeprefix("/incidents/{id}/")
    if step in ("accept", "attention-request") or step.startswith("assignment"):
        back_to_tray(db, id, requested=step != "attention-request")
    if step in ("confirm", "continue"):
        update(
            db,
            "UPDATE incidencia SET estado = 'RESUELTA', fecha_resolucion = :now,"
            " fecha_creacion = LEAST(fecha_creacion, :now),"
            " fecha_limite_confirmacion = CAST(:now AS timestamptz)"
            " + interval '48 hours' WHERE id = :id",
            id=id,
            now=SOLVED["fecha_resolucion"],
        )
    if step == "reopen":
        close_unconfirmed(db, id)
    common = {"incidencia_id": id, "empresa_proveedora_id": org["id"]}
    db.rollback()
    if step in ("assignment/cancel", "assignment/reject"):
        insert(
            db.connection(),
            "asignacion_incidencia",
            tecnico_usuario_id=org[TECNICO],
            asignada_por_usuario_id=org[ADMIN],
            origen="ADMINISTRADOR",
            estado="PENDIENTE",
            **common,
        )
    if step.startswith("transfer/"):
        answers = step != "transfer/cancel"
        people = (org["second"], org[TECNICO])
        origin, target = people if answers else reversed(people)
        if answers:
            update(
                db,
                "UPDATE incidencia SET tecnico_responsable_id = :t WHERE id = :id",
                t=origin,
                id=id,
            )
            update(
                db,
                "UPDATE asignacion_incidencia SET tecnico_usuario_id = :t"
                " WHERE incidencia_id = :id",
                t=origin,
                id=id,
            )
        insert(
            db.connection(),
            "derivacion_incidencia",
            origen_usuario_id=origin,
            destino_usuario_id=target,
            solicitada_por_usuario_id=org[ADMIN],
            **common,
        )
    db.commit()


def back_to_tray(db, id, *, requested):
    for query in (
        "UPDATE incidencia SET estado = 'ABIERTA', tecnico_responsable_id = NULL"
        " WHERE id = :id",
        "UPDATE asignacion_incidencia SET estado = 'FINALIZADA', motivo_fin = 'CIERRE',"
        " fecha_fin = clock_timestamp() WHERE incidencia_id = :id",
    ):
        update(db, query, id=id)
    if requested:
        update(
            db,
            "INSERT INTO solicitud_atencion (incidencia_id, empresa_proveedora_id,"
            " origen) SELECT id, empresa_proveedora_id, 'DEVOLUCION' FROM incidencia"
            " WHERE id = :id",
            id=id,
        )


@pytest.fixture
def incident(db, connect, org):
    id = reported(connect(MOVIL, email(TRABAJADOR)), org["ruc"])
    give(db, id, org[TECNICO])
    return id


def body_for(operation, org):
    return {
        "/incidents": envelope(
            ruc_id=org["ruc"], descripcion=PROBLEM, confirma_nueva=True
        ),
        "/incidents/{id}": {"titulo": "Otro título"},
        "/incidents/{id}/messages": envelope(contenido="Hola"),
        "/conversations/{id}/messages": envelope(contenido="Hola"),
        "/incidents/{id}/assignment": {"tecnico_id": org[TECNICO]},
        "/incidents/{id}/transfer": {"tecnico_id": org["second"], "motivo": "Red"},
        "/incidents/{id}/resolve": envelope(),
        "/incidents/{id}/confirm": {"calificacion": 4} | SOLVED,
        "/incidents/{id}/continue": SOLVED,
        "/incidents/{id}/interventions": {"descripcion": "Llamada"},
        "/incidents/{id}/priority": {"prioridad": "ALTA", "motivo": "Urge"},
    }.get(operation[1])


def late_answer(db, path, id):
    """Para responder a una reserva, una derivación o un cierre, hay que decir a cuál."""
    step = path.removeprefix("/incidents/{id}/")
    if step == "reopen":
        return {"fecha_cierre": row(db, "incidencia", id).fecha_cierre.isoformat()}
    return offer(db, id, step) if "/" in step and path != step else None


@pytest.mark.parametrize("operation", CASE_WRITES, ids=" ".join)
def test_nothing_is_saved_if_the_session_closes_while_waiting(
    connect, org, db, migrated_engine, incident, operation
):
    """La persona cierra la sesión desde otro dispositivo."""
    rol = CASE_WRITES[operation]
    device, other = (connect(MOVIL, email(rol)) for _ in range(2))
    method, path = operation
    ready_for(db, path, incident, org)
    if "{id}" in path:
        ids = {
            "incidents": lambda: incident,
            "conversations": lambda: conversation_of(db, org[rol]),
            "notifications": lambda: rows(db, "notificacion", usuario_id=org[rol])[0].id,
        }
        path = path.replace("{id}", str(ids[path.split("/")[1]]()))
    body = body_for(operation, org) or late_answer(db, operation[1], incident)
    before = saved_data(db)

    def close():
        assert other.call("POST", "/auth/sessions/close-others").status_code == 204

    answer = while_waiting(
        migrated_engine,
        HOLD_PROVIDER,
        {"id": org["id"]},
        lambda: device.call(method, path, body),
        close,
    )
    assert code(answer) == (401, "SESION_INVALIDA")
    assert saved_data(db) == before
    # La misma operación es válida con una sesión abierta.
    assert other.call(method, path, body).status_code in (200, 201, 204)
    assert saved_data(db) != before


# Lo que cada rol no puede hacer con una incidencia que sí puede leer. La atiende el
# técnico y nadie se la ha reservado ni derivado.
OLD_ANSWER = {"oferta_id": MISSING, "fecha_cierre": "2026-01-01T00:00:00Z"}
FOR_CLIENTS = {"attention-request", "confirm", "continue", "reopen"}
ANSWERS = {"/incidents/{id}/" + s for s in ("assignment/reject", "transfer/accept")}
ANSWERS |= {"/incidents/{id}/transfer/reject"}
CANCELS = {"/incidents/{id}/" + s for s in ("assignment/cancel", "transfer/cancel")}
FOR_STAFF = ANSWERS | {
    "/incidents/{id}",
    "accept",
    "assignment",
    "cancel",
    "transfer",
    "interventions",
    "priority",
    "resolve",
}
NOT_FOR = {
    ADMIN: FOR_CLIENTS | ANSWERS | {"resolve"},
    TECNICO: FOR_CLIENTS | ANSWERS | {"assignment", "/incidents/{id}/assignment/cancel"},
    JEFE: FOR_STAFF,
    TRABAJADOR: FOR_STAFF,
}


@pytest.fixture
def beyond(db, org, foreign, incident):
    """Lo que existe y nadie de los que preguntan alcanza, por tipo de registro.

    Lo de otra proveedora y, para el jefe, lo de otro cliente de la suya.
    """
    boss = add_person(
        db, JEFE, mail="jefe9@x.example", cliente_empresarial_id=org["other_client"]
    )
    found = {"incidents": [], "conversations": [], "notifications": []}
    for person, client, ruc, provider in (
        (foreign[JEFE], foreign["client"], foreign["ruc"], foreign["id"]),
        (boss, org["other_client"], org["other_ruc"], org["id"]),
    ):
        talk = conversation_of(db, person)
        id = insert(
            db.connection(),
            "incidencia",
            conversacion_id=talk,
            empresa_proveedora_id=provider,
            cliente_empresarial_id=client,
            ruc_id=ruc,
            creado_por_usuario_id=person,
            usuario_afectado_id=person,
        )
        notice = insert(
            db.connection(), "notificacion", usuario_id=person, incidencia_id=id
        )
        db.commit()
        found["incidents"].append(id)
        found["conversations"].append(talk)
        found["notifications"].append(notice)
    return found


@pytest.mark.parametrize("step", ["assignment", "transfer"])
def test_a_foreign_technician_is_refused_even_if_the_incident_is_busy(
    connect, org, foreign, incident, db, migrated_engine, monkeypatch, step
):
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.3)
    device = connect(MOVIL, email(ADMIN))
    before = everything(db)
    db.rollback()
    with Session(migrated_engine) as holder:
        for table in BUSY:
            holder.execute(text(f"SELECT 1 FROM {table} FOR UPDATE"))
        bodies = [
            {"tecnico_id": id} | ({"motivo": "Red"} if step == "transfer" else {})
            for id in (MISSING, foreign[TECNICO], org[ADMIN], org[TRABAJADOR])
        ]
        path = f"/incidents/{incident}/{step}"
        missing, *others = [device.call("POST", path, body) for body in bodies]
    assert missing.status_code == 409
    assert all((a.status_code, a.content) == (409, missing.content) for a in others)
    assert everything(db) == before


@pytest.mark.parametrize(
    "why",
    ["la atiende otra persona", "reservada para otra", "suspendida", "sin solicitud"],
)
def test_what_is_not_in_the_tray_is_refused_even_if_it_is_busy(
    connect, org, incident, db, migrated_engine, monkeypatch, why
):
    """Quien no la puede aceptar tampoco puede ocuparla."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.3)
    if why == "reservada para otra":
        ready_for(db, "/incidents/{id}/assignment/cancel", incident, org)
        update(
            db,
            "UPDATE asignacion_incidencia SET tecnico_usuario_id = :id"
            " WHERE estado = 'PENDIENTE'",
            id=org["second"],
        )
        rol = TECNICO
    elif why == "la atiende otra persona":
        rol = ADMIN
    else:
        back_to_tray(db, incident, requested=why == "suspendida")
        if why == "suspendida":
            deactivate(db, "ruc", org["ruc"])
        rol = TECNICO
    device = connect(MOVIL, email(rol))
    before = everything(db)
    db.rollback()
    with Session(migrated_engine) as holder:
        for table in BUSY:
            holder.execute(text(f"SELECT 1 FROM {table} FOR UPDATE"))
        answer = device.call("POST", f"/incidents/{incident}/accept")
    assert code(answer) == (409, "INCIDENCIA_NO_DISPONIBLE")
    assert everything(db) == before


@pytest.mark.parametrize("path", sorted(ANSWERS | CANCELS))
def test_an_offer_that_ended_does_not_let_anyone_wait(
    connect, org, incident, db, migrated_engine, monkeypatch, path
):
    """La recibió, pero ya terminó: se le dice sin ocupar la incidencia."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.3)
    ready_for(db, path, incident, org)
    answer = late_answer(db, path, incident)
    table = "asignacion" if "assignment" in path else "derivacion"
    date = "fecha_fin" if "assignment" in path else "fecha_respuesta"
    update(
        db,
        f"UPDATE {table}_incidencia SET estado = 'CANCELADA',"
        f" {date} = clock_timestamp() WHERE id = :id",
        id=answer["oferta_id"],
    )
    device = connect(MOVIL, email(CASE_WRITES["POST", path]))
    before = everything(db)
    db.rollback()
    with Session(migrated_engine) as holder:
        for table in BUSY:
            holder.execute(text(f"SELECT 1 FROM {table} FOR UPDATE"))
        late = device.call("POST", path.replace("{id}", str(incident)), answer)
    assert code(late) == (409, "YA_NO_PENDIENTE")
    assert everything(db) == before


@pytest.mark.parametrize("path", sorted(ANSWERS | CANCELS))
@pytest.mark.parametrize(
    ("table", "expected"),
    [("ruc", "INCIDENCIA_SUSPENDIDA"), ("cliente_empresarial", "REGISTRO_INACTIVO")],
)
def test_a_suspended_offer_does_not_let_anyone_wait(
    connect, org, incident, db, migrated_engine, monkeypatch, path, table, expected
):
    """Sigue pendiente, pero la incidencia ya está suspendida. Libre u ocupada, igual."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.3)
    ready_for(db, path, incident, org)
    answer = late_answer(db, path, incident)
    deactivate(db, table, org["ruc" if table == "ruc" else "client"])
    device = connect(MOVIL, email(CASE_WRITES["POST", path]))
    before = everything(db)
    db.rollback()
    url = path.replace("{id}", str(incident))
    free = device.call("POST", url, answer)
    with Session(migrated_engine) as holder:
        for busy in BUSY:
            holder.execute(text(f"SELECT 1 FROM {busy} FOR UPDATE"))
        late = device.call("POST", url, answer)
    assert code(free) == code(late) == (409, expected)
    assert everything(db) == before


@pytest.mark.parametrize("rol", [JEFE, TRABAJADOR])
def test_a_foreign_ruc_is_refused_even_if_the_conversation_is_busy(
    connect, org, foreign, db, migrated_engine, monkeypatch, rol
):
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.3)
    device = connect(MOVIL, email(rol))
    before = everything(db)
    db.rollback()
    with Session(migrated_engine) as holder:
        for table in BUSY:
            holder.execute(text(f"SELECT 1 FROM {table} FOR UPDATE"))
        for person in {None, org[TRABAJADOR]} if rol is JEFE else {None}:
            body = envelope(descripcion=PROBLEM, usuario_afectado_id=person)
            missing = device.call("POST", "/incidents", body | {"ruc_id": MISSING})
            assert missing.status_code == 409
            for ruc in (foreign["ruc"], org["other_ruc"]):
                answer = device.call("POST", "/incidents", body | {"ruc_id": ruc})
                assert (answer.status_code, answer.content) == (409, missing.content)
    assert everything(db) == before


@pytest.mark.parametrize("rol", Rol)
def test_what_is_out_of_reach_looks_missing_even_if_it_is_busy(
    connect, org, beyond, incident, db, migrated_engine, monkeypatch, rol
):
    """Con todas las filas ocupadas, ninguna operación llega a esperar."""
    monkeypatch.setattr(changes, "CHANGE_WAIT", 0.3)
    device = connect(MOVIL, email(rol))
    workers_talk = conversation_of(db, org[TRABAJADOR])
    before = everything(db)
    db.rollback()
    with Session(migrated_engine) as holder:
        for table in BUSY:
            holder.execute(text(f"SELECT 1 FROM {table} FOR UPDATE"))
        for operation in CASE_WRITES:
            method, path = operation
            if "{id}" not in path:
                continue
            kind = path.split("/")[1]
            body = body_for(operation, org) or OLD_ANSWER
            url = path.replace("{id}", "{}").format
            missing = device.call(method, url(MISSING), body)
            assert code(missing) == (403, "SIN_AUTORIZACION")
            ids = list(beyond[kind])
            # El administrador sí trabaja con las incidencias de toda su proveedora, y
            # cualquiera de sus técnicos puede aceptarlas.
            if rol is ADMIN and kind == "incidents" or (
                rol is TECNICO and path.endswith("/accept")
            ):
                ids.pop()
            # Leer una conversación no permite escribir en ella.
            if kind == "conversations" and rol is not TRABAJADOR:
                ids.append(workers_talk)
            # Tampoco permite todo lo demás poder leer una incidencia.
            if path.split("/")[-1] in NOT_FOR[rol] or path in NOT_FOR[rol]:
                ids.append(incident)
            for id in ids:
                answer = device.call(method, url(id), body)
                assert answer.status_code == 403, (method, path, id)
                assert answer.content == missing.content
                assert set(answer.headers) == set(missing.headers)
    assert everything(db) == before
