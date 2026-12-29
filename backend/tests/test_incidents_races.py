"""Operaciones simultáneas sobre conversaciones e incidencias, con bloqueos reales."""

import json
from itertools import product
from uuid import uuid4

import pytest
from api_tools import MOVIL, acting_as, code, everything, in_progress, update
from incident_tools import (
    PROBLEM,
    check_consistent,
    conversation_of,
    envelope,
    give,
    reported,
    rows,
)
from integrity_tools import at_the_same_time, email, insert
from sqlalchemy import Engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.models import Rol
from app.services import incidents, messages, organizations, users
from app.services.changes import DuplicateMessage, InactiveRecord
from app.services.permissions import AccessDenied
from app.services.reservations import AccountBusy
from app.services.sessions import InvalidSession

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol

REFUSALS = (
    AccessDenied,
    AccountBusy,
    DuplicateMessage,
    InactiveRecord,
    InvalidSession,
    incidents.PossibleDuplicates,
    incidents.RucNotAvailable,
)


def refused(action):
    """Devuelve el tipo del rechazo, en vez de lanzarlo."""

    def run(session):
        try:
            return action(session)
        except REFUSALS as error:
            return type(error)

    return run


@pytest.fixture
def actors(migrated_engine, org, patient):
    return {rol: acting_as(migrated_engine, org[rol]) for rol in Rol}


def report(actor, org, **changes):
    values = {"ruc_id": org["ruc"], "descripcion": PROBLEM} | changes
    values.setdefault("identificador_envio", uuid4())
    return lambda session: incidents.report_incident(session, actor, **values)


def test_two_reports_at_once_do_not_skip_the_warning(migrated_engine, db, org, actors):
    """El trabajador y su jefe reportan lo mismo: el segundo recibe el aviso."""
    (second,) = at_the_same_time(
        migrated_engine,
        lambda s: in_progress(s, report(actors[TRABAJADOR], org)),
        refused(report(actors[JEFE], org, usuario_afectado_id=org[TRABAJADOR])),
    )
    assert second is incidents.PossibleDuplicates
    assert len(rows(db, "incidencia")) == len(rows(db, "solicitud_atencion")) == 1


def test_the_same_report_sent_twice_at_once(migrated_engine, db, org, actors):
    action = report(actors[TRABAJADOR], org, identificador_envio=uuid4())
    (second,) = at_the_same_time(
        migrated_engine, lambda s: in_progress(s, action), refused(action)
    )
    (incident,) = rows(db, "incidencia")
    assert second.incidencia.id == incident.id
    assert len(rows(db, "mensaje")) == 1


def test_messages_are_numbered_in_the_order_they_are_saved(
    migrated_engine, db, org, actors
):
    """Quien pide «los siguientes» no puede perderse uno guardado más tarde."""
    conversation = conversation_of(db, org[TRABAJADOR])
    with_problem = report(actors[TRABAJADOR], org)

    def write(session):
        return messages.send_to_conversation(
            session, actors[TRABAJADOR], conversation, "Hola", uuid4()
        )

    (second,) = at_the_same_time(
        migrated_engine, lambda s: in_progress(s, with_problem), write
    )
    saved = rows(db, "mensaje")
    assert [m.contenido for m in saved] == [PROBLEM, "Hola"]
    assert second.mensaje.id == saved[1].id
    assert saved[0].fecha_creacion < saved[1].fecha_creacion


@pytest.mark.parametrize("first", ["reportar", "desactivar"])
@pytest.mark.parametrize("what", ["ruc", "cliente", "trabajador"])
def test_reporting_and_deactivating_at_once(
    migrated_engine, db, org, actors, first, what
):
    """Nunca queda una incidencia nueva de algo que ya estaba inactivo."""
    deactivate, refusal = {
        "ruc": (
            lambda s: organizations.change_ruc_state(
                s, actors[ADMIN], org["ruc"], activo=False, confirma_ultimo_ruc=True
            ),
            incidents.RucNotAvailable,
        ),
        "cliente": (
            lambda s: organizations.change_client_state(
                s, actors[ADMIN], org["client"], activo=False
            ),
            # Su cuenta ya no tiene acceso: active_user la rechaza.
            (AccessDenied, InactiveRecord),
        ),
        "trabajador": (
            lambda s: users.deactivate_user(s, actors[ADMIN], org[TRABAJADOR]),
            InactiveRecord,
        ),
    }[what]
    action = report(actors[JEFE], org, usuario_afectado_id=org[TRABAJADOR])
    if first == "reportar":
        at_the_same_time(migrated_engine, lambda s: in_progress(s, action), deactivate)
        assert len(rows(db, "incidencia")) == 1
        # Si se desactivó su RUC o su empresa, queda suspendida.
        check_consistent(db)
        return
    (result,) = at_the_same_time(
        migrated_engine, lambda s: in_progress(s, deactivate), refused(action)
    )
    assert result in (refusal if isinstance(refusal, tuple) else (refusal,))
    assert not rows(db, "incidencia")


def test_a_technician_who_loses_the_incident_cannot_write(
    migrated_engine, db, org, actors, connect
):
    """Dejó de ser responsable mientras su mensaje esperaba."""
    incident = reported(connect(MOVIL, email(TRABAJADOR)), org["ruc"])
    give(db, incident, org[TECNICO])
    before = rows(db, "mensaje")

    def change_technician(session):
        session.execute(
            text("UPDATE incidencia SET tecnico_responsable_id = :t WHERE id = :id"),
            {"t": org[ADMIN], "id": incident},
        )

    (result,) = at_the_same_time(
        migrated_engine,
        change_technician,
        refused(
            lambda s: messages.send_to_incident(
                s, actors[TECNICO], incident, "Hola", uuid4()
            )
        ),
    )
    assert result is AccessDenied
    assert rows(db, "mensaje") == before


def lose_account(user_id, incident):
    return "UPDATE usuario SET estado = false WHERE id = :id", {"id": user_id}


def lose_incident(user_id, incident):
    return (
        "UPDATE incidencia SET estado = 'ABIERTA', tecnico_responsable_id = NULL"
        " WHERE id = :id",
        {"id": incident},
    )


def lose_session(user_id, incident):
    return (
        "UPDATE sesion_usuario SET fecha_revocacion = clock_timestamp(),"
        " motivo_revocacion = 'ADMINISTRATIVA' WHERE usuario_id = :id",
        {"id": user_id},
    )


READ_BY_MANAGER = [
    "/conversations/{conversation}/messages",
    "/incidents/{incident}/messages",
    "/incidents/{incident}",
    "/incidents",
    "/incidents/rucs",
]


@pytest.mark.parametrize(
    ("rol", "lose", "path"),
    [
        *product([JEFE], [lose_account, lose_session], READ_BY_MANAGER),
        (TECNICO, lose_incident, "/incidents/{incident}/messages"),
        (TECNICO, lose_incident, "/incidents/{incident}/events"),
        (TECNICO, lose_account, "/incidents/{incident}/events"),
    ],
)
def test_nothing_written_after_losing_the_access_is_read(
    migrated_engine, db, org, connect, rol, lose, path
):
    """Pierde el acceso justo antes de cada consulta de la lectura, una por una."""
    worker, reader = connect(MOVIL, email(TRABAJADOR)), connect(MOVIL, email(rol))
    conversation = conversation_of(db, org[TRABAJADOR])
    position, refusals = 0, 0
    while True:
        incident = reported(worker, org["ruc"])
        give(db, incident, org[TECNICO])
        seen = []

        def before_reading(*args, incident=incident, seen=seen, position=position):
            # Al llegar a la buscada, las siguientes ya no cuentan.
            if len(seen) > position or not args[2].startswith("SELECT"):
                return
            seen.append(args[2])
            if len(seen) > position:
                query, values = lose(org[rol], incident)
                db.rollback()
                db.execute(text("SET LOCAL lock_timeout = '200ms'"))
                try:
                    db.execute(text(query), values)
                except OperationalError:
                    # La petición la tiene reservada: nadie puede quitársela ahora.
                    db.rollback()
                    return
                db.commit()
                write_later(db, conversation, incident, f"Después-{position}-")

        event.listen(Engine, "before_cursor_execute", before_reading)
        try:
            url = path.format(incident=incident, conversation=conversation)
            answer = reader.call("GET", url)
        finally:
            event.remove(Engine, "before_cursor_execute", before_reading)
        assert f"Después-{position}-" not in answer.text, seen[-1]
        refusals += answer.status_code in (401, 403)
        if len(seen) <= position:
            # Ya no quedan consultas: esta lectura terminó sin interrupciones.
            assert answer.status_code == 200
            break
        update(db, "UPDATE usuario SET estado = true WHERE id = :id", id=org[rol])
        reader = connect(MOVIL, email(rol))
        position += 1
    assert position >= 3 and refusals


def write_later(db, conversation, incident, words):
    """Algo nuevo en cada sitio que se podría leer."""
    query = "UPDATE incidencia SET titulo = :title WHERE id = :id"
    update(db, query, title=words, id=incident)
    connection = db.connection()
    insert(
        connection,
        "mensaje",
        conversacion_id=conversation,
        incidencia_id=incident,
        contenido=words,
        tipo="SISTEMA",
    )
    query = "SELECT cliente_empresarial_id, empresa_proveedora_id FROM incidencia"
    client, provider = connection.execute(text(query + " LIMIT 1")).one()
    insert(
        connection,
        "ruc",
        cliente_empresarial_id=client,
        empresa_proveedora_id=provider,
        numero_ruc=str(20_600_000_000 + incident),
        razon_social=words,
    )
    insert(
        connection,
        "evento_incidencia",
        incidencia_id=incident,
        detalle=json.dumps({"nota": words}, ensure_ascii=False),
    )
    db.commit()


def test_two_people_of_the_same_company_do_not_wait_for_each_other(
    migrated_engine, db, org, actors
):
    """Escribir no reserva al cliente en exclusiva."""
    with Session(migrated_engine) as first, Session(migrated_engine) as second:
        in_progress(first, report(actors[TRABAJADOR], org))
        # Sin separar en hilos: si tuviera que esperar, el plazo lo rechazaría.
        report(actors[JEFE], org)(second)
        first.commit()
    assert len(rows(db, "incidencia")) == 2


def test_a_session_closed_meanwhile_saves_nothing(migrated_engine, db, org, actors):
    before = everything(db)
    (result,) = at_the_same_time(
        migrated_engine,
        lambda s: close_sessions(s, org[TRABAJADOR]),
        refused(report(actors[TRABAJADOR], org)),
    )
    assert result is InvalidSession
    db.rollback()
    after = everything(db)
    changed = {t for t in after if after[t] != before[t]}
    assert changed == {"sesion_usuario"}


def close_sessions(session, user_id):
    session.execute(
        text(
            "UPDATE sesion_usuario SET fecha_revocacion = clock_timestamp(),"
            " motivo_revocacion = 'ADMINISTRATIVA' WHERE usuario_id = :id"
        ),
        {"id": user_id},
    )


def test_a_busy_conversation_answers_soon(migrated_engine, db, org, connect):
    """Con la conversación ocupada, se avisa en unos segundos y no se guarda nada."""
    worker = connect(MOVIL, email(TRABAJADOR))
    conversation = conversation_of(db, org[TRABAJADOR])
    with Session(migrated_engine) as holder:
        holder.execute(
            text("SELECT 1 FROM conversacion WHERE id = :id FOR UPDATE"),
            {"id": conversation},
        )
        answer = worker.call(
            "POST", f"/conversations/{conversation}/messages", envelope(contenido="Hola")
        )
    assert code(answer) == (503, "CUENTA_OCUPADA")
    assert not rows(db, "mensaje")
