"""Lo mismo que test_waiting_api.py, para conversaciones, incidencias y avisos.

Una sesión cerrada durante la espera no guarda nada, y lo ajeno responde igual que lo
inexistente aunque esté ocupado.
"""

import pytest
from api_tools import MOVIL, code, everything
from incident_tools import (
    CASE_WRITES,
    PROBLEM,
    add_person,
    conversation_of,
    envelope,
    give,
    reported,
    rows,
)
from integrity_tools import email, insert
from sqlalchemy import text
from sqlalchemy.orm import Session
from test_waiting_api import HOLD_PROVIDER, MISSING, saved_data, while_waiting

from app.models import Rol
from app.services import changes

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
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
    }.get(operation[1])


@pytest.mark.parametrize("operation", CASE_WRITES, ids=" ".join)
def test_nothing_is_saved_if_the_session_closes_while_waiting(
    connect, org, db, migrated_engine, incident, operation
):
    """La persona cierra la sesión desde otro dispositivo."""
    rol = CASE_WRITES[operation]
    device, other = (connect(MOVIL, email(rol)) for _ in range(2))
    method, path = operation
    if "{id}" in path:
        ids = {
            "incidents": lambda: incident,
            "conversations": lambda: conversation_of(db, org[rol]),
            "notifications": lambda: rows(db, "notificacion", usuario_id=org[rol])[0].id,
        }
        path = path.replace("{id}", str(ids[path.split("/")[1]]()))
    body = body_for(operation, org)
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
    connect, org, beyond, db, migrated_engine, monkeypatch, rol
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
            kind, body = path.split("/")[1], body_for(operation, org)
            url = path.replace("{id}", "{}").format
            missing = device.call(method, url(MISSING), body)
            assert code(missing) == (403, "SIN_AUTORIZACION")
            ids = list(beyond[kind])
            # El administrador sí trabaja con las incidencias de toda su proveedora.
            if rol is ADMIN and kind == "incidents":
                ids.pop()
            # Leer una conversación no permite escribir en ella.
            if kind == "conversations" and rol is not TRABAJADOR:
                ids.append(workers_talk)
            for id in ids:
                answer = device.call(method, url(id), body)
                assert answer.status_code == 403, (method, path, id)
                assert answer.content == missing.content
                assert set(answer.headers) == set(missing.headers)
    assert everything(db) == before
