"""Conversaciones, mensajes e incidencias por HTTP: reportar, escribir y consultar."""

from uuid import uuid4

import pytest
from api_tools import MOVIL, code, deactivate, everything, update
from incident_tools import (
    PROBLEM,
    add_person,
    conversation_of,
    envelope,
    give,
    notices,
    report,
    reported,
    row,
    rows,
    say,
)
from integrity_tools import email, insert
from sqlalchemy import text

from app.models import Rol

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
CLIENT_USERS = [JEFE, TRABAJADOR]
DENIED = (403, "SIN_AUTORIZACION")
NOBODY = 2**63 - 1


@pytest.fixture
def device(connect, org):
    """El teléfono de cada rol. Las sesiones se abren antes de empezar la prueba,
    para que iniciar sesión no se confunda con un cambio hecho por la operación.
    """
    return {rol: connect(MOVIL, email(rol)) for rol in Rol}.__getitem__


@pytest.fixture
def incident(device, org):
    """Una incidencia del trabajador, sin atender."""
    return reported(device(TRABAJADOR), org["ruc"])


@pytest.fixture
def attended(db, org, incident):
    """La misma, con el técnico como responsable."""
    give(db, incident, org[TECNICO])
    return incident


# --- Reportar ---


@pytest.mark.parametrize("rol", CLIENT_USERS)
def test_reporting_creates_everything_at_once(device, db, org, rol):
    text = "  La caja no imprime.\r\nSale el código E-05.\n\n¿Qué hago?  "
    answer = report(device(rol), org["ruc"], descripcion=text)

    assert answer.status_code == 201
    body = answer.json()
    assert body["estado"] == "PENDIENTE"
    assert body["titulo"] == "La caja no imprime. Sale el código E-05. ¿Qué hago?"
    assert body["ruc"]["id"] == org["ruc"]
    assert body["afectado"]["id"] == body["creado_por"]["id"] == org[rol]

    saved = row(db, "incidencia", body["id"])
    assert (saved.estado, saved.tecnico_responsable_id) == ("ABIERTA", None)
    assert (saved.empresa_proveedora_id, saved.cliente_empresarial_id) == (
        org["id"],
        org["client"],
    )
    assert (saved.prioridad_actual, saved.motivo_prioridad) == (None, None)

    # La descripción, completa, es el primer mensaje.
    (message,) = rows(db, "mensaje", incidencia_id=saved.id)
    assert message.contenido == text
    assert message.remitente_usuario_id == org[rol]
    assert message.conversacion_id == conversation_of(db, org[rol])
    conversation = row(db, "conversacion", message.conversacion_id)
    assert conversation.fecha_actualizacion > conversation.fecha_creacion

    (request,) = rows(db, "solicitud_atencion", incidencia_id=saved.id)
    assert (request.origen, request.estado) == ("REPORTE", "PENDIENTE")
    assert request.solicitada_por_usuario_id == org[rol]
    events = rows(db, "evento_incidencia", incidencia_id=saved.id)
    assert [e.tipo for e in events] == ["REPORTADA", "ATENCION_SOLICITADA"]
    assert {e.usuario_id for e in events} == {org[rol]}
    assert "caja" not in str([e.detalle for e in events])


def test_who_is_told_about_a_new_incident(device, db, org, foreign):
    """Los jefes activos de la empresa y el equipo de soporte activo. Nadie más."""
    client = {"cliente_empresarial_id": org["client"]}
    provider = {"empresa_proveedora_id": org["id"]}
    second = add_person(db, JEFE, mail="jefe2@x.example", **client)
    technician = add_person(db, TECNICO, mail="tec2@x.example", **provider)
    for rol, owner in ((JEFE, client), (TRABAJADOR, client), (TECNICO, provider)):
        gone = add_person(db, rol, mail=f"baja.{rol}@x.example", **owner)
        deactivate(db, "usuario", gone)
    add_person(
        db, JEFE, mail="j@y.example", cliente_empresarial_id=org["other_client"]
    )
    support = [org[ADMIN], org["second_admin"], org[TECNICO], technician]

    by_worker = reported(device(TRABAJADOR), org["ruc"])
    assert notices(db, by_worker) == sorted(
        [("INCIDENCIA_DE_TRABAJADOR", id) for id in (org[JEFE], second)]
        + [("INCIDENCIA_EN_BANDEJA", id) for id in support]
    )
    by_manager = reported(device(JEFE), org["ruc"], usuario_afectado_id=org[TRABAJADOR])
    assert notices(db, by_manager) == sorted(
        [("INCIDENCIA_EN_TU_NOMBRE", org[TRABAJADOR])]
        + [("INCIDENCIA_EN_BANDEJA", id) for id in support]
    )
    own = reported(device(JEFE), org["ruc"])
    assert notices(db, own) == sorted(("INCIDENCIA_EN_BANDEJA", id) for id in support)


def test_a_manager_reports_for_a_worker(device, db, org):
    """Queda en la conversación del trabajador, y consta quién la creó."""
    id = reported(device(JEFE), org["ruc"], usuario_afectado_id=org[TRABAJADOR])
    saved = row(db, "incidencia", id)
    assert saved.usuario_afectado_id == org[TRABAJADOR]
    assert saved.creado_por_usuario_id == org[JEFE]
    assert saved.conversacion_id == conversation_of(db, org[TRABAJADOR])
    (message,) = rows(db, "mensaje", incidencia_id=id)
    assert message.remitente_usuario_id == org[JEFE]

    seen = device(TRABAJADOR).call("GET", f"/incidents/{id}").json()
    assert (seen["afectado"]["id"], seen["creado_por"]["id"]) == (
        org[TRABAJADOR],
        org[JEFE],
    )
    assert say(device(TRABAJADOR), id).status_code == 201
    assert say(device(JEFE), id).status_code == 201


def test_who_can_be_the_affected_person(device, db, org, foreign):
    """Uno mismo o, para un jefe, sus trabajadores. Lo demás no se distingue."""
    client = {"cliente_empresarial_id": org["client"]}
    colleague = add_person(db, TRABAJADOR, mail="otro@x.example", **client)
    manager = add_person(db, JEFE, mail="jefe2@x.example", **client)
    neighbour = add_person(
        db, TRABAJADOR, mail="v@y.example", cliente_empresarial_id=org["other_client"]
    )
    before = everything(db)
    refused = {
        TRABAJADOR: [colleague, org[JEFE], neighbour, foreign[TRABAJADOR], NOBODY],
        JEFE: [manager, neighbour, foreign[TRABAJADOR], org[TECNICO], NOBODY],
        TECNICO: [None, org[TECNICO], org[TRABAJADOR]],
        ADMIN: [None, org[ADMIN], org[TRABAJADOR]],
    }
    for rol, people in refused.items():
        for person in people:
            answer = report(device(rol), org["ruc"], usuario_afectado_id=person)
            assert code(answer) == DENIED, (rol, person)
            path = "/incidents/rucs"
            if person is not None:
                path += f"?usuario_afectado_id={person}"
            assert code(device(rol).call("GET", path)) == DENIED, (rol, person)
    assert everything(db) == before
    for rol, person in ((JEFE, colleague), (JEFE, org[JEFE]), (TRABAJADOR, None)):
        answer = report(device(rol), org["ruc"], usuario_afectado_id=person)
        assert answer.status_code == 201


def test_nothing_is_reported_for_an_inactive_worker(device, db, org):
    worker = add_person(
        db, TRABAJADOR, mail="b@x.example", cliente_empresarial_id=org["client"]
    )
    deactivate(db, "usuario", worker)
    before = everything(db)
    answer = report(device(JEFE), org["ruc"], usuario_afectado_id=worker)
    assert code(answer) == (409, "REGISTRO_INACTIVO")
    assert everything(db) == before


def test_the_ruc_must_be_active_and_of_the_same_company(device, db, org, foreign):
    inactive = insert(
        db.connection(),
        "ruc",
        empresa_proveedora_id=org["id"],
        cliente_empresarial_id=org["client"],
        numero_ruc="20444444444",
        estado=False,
    )
    db.commit()
    before = everything(db)
    answers = [
        report(device(TRABAJADOR), ruc)
        for ruc in (inactive, org["other_ruc"], foreign["ruc"], NOBODY)
    ]
    assert {code(answer) for answer in answers} == {(409, "RUC_NO_DISPONIBLE")}
    assert len({answer.content for answer in answers}) == 1
    assert everything(db) == before


def test_rucs_to_report(device, db, org):
    """Todos los activos de la empresa; primero, el de la dirección principal."""

    def add(number, name, **changes):
        return insert(
            db.connection(),
            "ruc",
            empresa_proveedora_id=org["id"],
            cliente_empresarial_id=org["client"],
            numero_ruc=number,
            razon_social=name,
            **changes,
        )

    last, first = add("20444444441", "Zapatería"), add("20444444442", "abarrotes")
    add("20444444443", "Aaa cerrada", estado=False)
    street = insert(db.connection(), "direccion_ruc", ruc_id=last)
    insert(
        db.connection(),
        "usuario_direccion",
        usuario_id=org[TRABAJADOR],
        cliente_empresarial_id=org["client"],
        ruc_id=last,
        direccion_ruc_id=street,
    )
    db.commit()

    path = "/incidents/rucs"
    found = device(TRABAJADOR).call("GET", path).json()
    assert [(r["id"], r["sugerido"]) for r in found] == [
        (last, True),
        (first, False),
        (org["ruc"], False),
    ]
    assert found[0] == {
        "id": last,
        "numero_ruc": "20444444441",
        "razon_social": "Zapatería",
        "sugerido": True,
    }
    # El jefe no tiene dirección principal; al reportar por otro, cuenta la del otro.
    own = device(JEFE).call("GET", path).json()
    assert [r["sugerido"] for r in own] == [False] * 3
    theirs = device(JEFE).call("GET", f"{path}?usuario_afectado_id={org[TRABAJADOR]}")
    assert theirs.json() == found


@pytest.mark.parametrize(
    "description",
    ["", "  \n ", "\u200b", "con nulo \x00", "x" * 5001],
    ids=["vacía", "espacios", "invisible", "control", "larga"],
)
def test_invalid_descriptions(device, db, org, description):
    before = everything(db)
    answer = report(device(TRABAJADOR), org["ruc"], descripcion=description)
    assert code(answer) == (422, "DATOS_INVALIDOS")
    assert everything(db) == before


def test_the_longest_description_is_kept_whole(device, db, org):
    text = "ñ👩\u200d💻" * 1250
    id = reported(device(TRABAJADOR), org["ruc"], descripcion=text)
    assert rows(db, "mensaje", incidencia_id=id)[0].contenido == text


# --- Posibles duplicados ---


def test_open_incidents_of_the_same_person_and_ruc_are_shown(device, db, org):
    """También las que registró el jefe. Decide la persona."""
    first = reported(device(TRABAJADOR), org["ruc"])
    second = reported(device(JEFE), org["ruc"], usuario_afectado_id=org[TRABAJADOR])
    before = everything(db)
    for rol, affected in ((TRABAJADOR, None), (JEFE, org[TRABAJADOR])):
        answer = report(device(rol), org["ruc"], usuario_afectado_id=affected)
        assert code(answer) == (409, "POSIBLES_DUPLICADOS")
        found = answer.json()["incidencias"]
        assert [i["id"] for i in found] == [second, first]
        assert found[0]["titulo"] == PROBLEM
    assert everything(db) == before
    third = reported(device(TRABAJADOR), org["ruc"])
    assert third > second


def test_what_is_not_a_possible_duplicate(device, db, org):
    """Otra persona, otro RUC o una incidencia cerrada."""
    other_ruc = insert(
        db.connection(),
        "ruc",
        empresa_proveedora_id=org["id"],
        cliente_empresarial_id=org["client"],
        numero_ruc="20444444444",
    )
    db.commit()
    first = reported(device(TRABAJADOR), org["ruc"])
    assert report(device(TRABAJADOR), other_ruc).status_code == 201
    assert report(device(JEFE), org["ruc"]).status_code == 201
    close(db, first, org[TECNICO])
    assert report(device(TRABAJADOR), org["ruc"]).status_code == 201


def close(db, incident_id, technician_id):
    update(
        db,
        "UPDATE incidencia SET estado = 'CERRADA', tecnico_responsable_id = :t,"
        " fecha_resolucion = now(), fecha_cierre = now(),"
        " motivo_cierre = 'CONFIRMADA' WHERE id = :id",
        t=technician_id,
        id=incident_id,
    )


# --- Reenvíos ---


def test_sending_the_same_report_again_does_not_repeat_it(device, db, org):
    db.rollback()
    other_ruc = insert(
        db.connection(),
        "ruc",
        empresa_proveedora_id=org["id"],
        cliente_empresarial_id=org["client"],
        numero_ruc="20444444444",
    )
    db.commit()
    body = envelope(ruc_id=org["ruc"], descripcion=PROBLEM)
    first = device(TRABAJADOR).call("POST", "/incidents", body)
    before = everything(db)
    again = device(TRABAJADOR).call("POST", "/incidents", body)
    assert (again.status_code, again.json()) == (201, first.json())
    # Con otro contenido no es un reenvío.
    for change in ({"descripcion": "Otra cosa"}, {"ruc_id": other_ruc}):
        answer = device(TRABAJADOR).call("POST", "/incidents", body | change)
        assert code(answer) == (409, "ENVIO_REPETIDO")
    assert everything(db) == before


def test_sending_the_same_message_again_does_not_repeat_it(device, db, org, incident):
    path = f"/incidents/{incident}/messages"
    body = envelope(contenido="Sigue igual.")
    worker = device(TRABAJADOR)
    first = worker.call("POST", path, body)
    before = everything(db)
    again = worker.call("POST", path, body)
    assert (again.status_code, again.json()) == (201, first.json())
    general = f"/conversations/{conversation_of(db, org[TRABAJADOR])}/messages"
    for target, sent in ((path, body | {"contenido": "Otra"}), (general, body)):
        assert code(worker.call("POST", target, sent)) == (409, "ENVIO_REPETIDO")
    # Un mensaje posterior no se confunde con la descripción de una incidencia, ni al
    # revés: en los dos casos se perdería lo segundo.
    description = envelope(contenido=PROBLEM)
    as_report = description | {"ruc_id": org["ruc"], "descripcion": PROBLEM}
    another = worker.call("POST", "/incidents", as_report | {"confirma_nueva": True})
    before = everything(db)
    path = f"/incidents/{another.json()['id']}/messages"
    assert code(worker.call("POST", path, description)) == (409, "ENVIO_REPETIDO")
    as_report = body | {"ruc_id": org["ruc"], "descripcion": body["contenido"]}
    assert code(worker.call("POST", "/incidents", as_report)) == (409, "ENVIO_REPETIDO")
    assert everything(db) == before
    # El identificador es de cada persona: el de otra no estorba.
    path = f"/incidents/{incident}/messages"
    assert device(JEFE).call("POST", path, body).status_code == 201


def test_a_resent_message_is_recognized_after_closing(device, db, org, attended):
    """La primera vez sí se guardó: la aplicación debe saberlo."""
    path, body = f"/incidents/{attended}/messages", envelope(contenido="Gracias")
    first = device(TRABAJADOR).call("POST", path, body)
    close(db, attended, org[TECNICO])
    assert device(TRABAJADOR).call("POST", path, body).json() == first.json()
    assert code(say(device(TRABAJADOR), attended)) == (409, "INCIDENCIA_CERRADA")


# --- Escribir ---


def test_everyone_involved_can_write(device, db, org, attended):
    for rol in (TRABAJADOR, JEFE, TECNICO, ADMIN):
        assert say(device(rol), attended, f"Soy {rol}").status_code == 201
    found = device(TRABAJADOR).call("GET", f"/incidents/{attended}/messages").json()
    assert found["hay_mas"] is False
    assert [m["contenido"] for m in found["elementos"]] == [
        PROBLEM,
        *(f"Soy {rol}" for rol in (TRABAJADOR, JEFE, TECNICO, ADMIN)),
    ]
    assert [m["propio"] for m in found["elementos"]] == [True, True, False, False, False]
    assert [m["remitente"]["de_soporte"] for m in found["elementos"]] == [
        False,
        False,
        False,
        True,
        True,
    ]


def test_support_does_not_write_before_accepting(device, db, org, incident):
    before = everything(db)
    assert code(say(device(ADMIN), incident)) == (409, "INCIDENCIA_SIN_ATENDER")
    # Para el técnico todavía no existe.
    assert code(say(device(TECNICO), incident)) == DENIED
    assert everything(db) == before
    assert say(device(TRABAJADOR), incident).status_code == 201


def test_nobody_writes_in_a_closed_incident(device, db, org, attended):
    close(db, attended, org[TECNICO])
    before = everything(db)
    for rol in Rol:
        assert code(say(device(rol), attended)) == (409, "INCIDENCIA_CERRADA")
    title = device(ADMIN).call("PATCH", f"/incidents/{attended}", {"titulo": "Otro"})
    assert code(title) == (409, "INCIDENCIA_CERRADA")
    assert everything(db) == before
    # Su último técnico conserva la lectura.
    path = f"/incidents/{attended}/messages"
    assert device(TECNICO).call("GET", path).status_code == 200


def test_nobody_writes_when_the_ruc_is_inactive(device, db, org, attended):
    deactivate(db, "ruc", org["ruc"])
    before = everything(db)
    for rol in Rol:
        assert code(say(device(rol), attended)) == (409, "INCIDENCIA_SUSPENDIDA")
        assert suspended(device(rol), attended) is True
    assert everything(db) == before
    update(db, "UPDATE ruc SET estado = true")
    for rol in Rol:
        assert suspended(device(rol), attended) is False
    # Una cerrada no se suspende.
    close(db, attended, org[TECNICO])
    deactivate(db, "ruc", org["ruc"])
    assert suspended(device(JEFE), attended) is False


def suspended(who, incident_id):
    """Lo dicen igual la incidencia y la lista."""
    answer = who.call("GET", f"/incidents/{incident_id}")
    assert answer.status_code == 200
    listed = who.call("GET", "/incidents").json()["elementos"]
    (value,) = {answer.json()["suspendida"], *(i["suspendida"] for i in listed)}
    return value


def test_support_cannot_write_to_an_inactive_company(device, db, org, attended):
    staff = {rol: device(rol) for rol in (ADMIN, TECNICO)}
    deactivate(db, "cliente_empresarial", org["client"])
    before = everything(db)
    for theirs in staff.values():
        assert code(say(theirs, attended)) == (409, "REGISTRO_INACTIVO")
        assert suspended(theirs, attended) is True
    assert everything(db) == before


def test_messages_without_incident(device, db, org):
    """Solo los escribe su dueño. Los leen él, su jefe y el administrador."""
    path = f"/conversations/{conversation_of(db, org[TRABAJADOR])}/messages"
    sent = device(TRABAJADOR).call("POST", path, envelope(contenido="Hola"))
    assert sent.status_code == 201
    assert (sent.json()["incidencia_id"], sent.json()["propio"]) == (None, True)
    before = everything(db)
    for rol in (JEFE, TECNICO, ADMIN):
        answer = device(rol).call("POST", path, envelope(contenido="Hola"))
        assert code(answer) == DENIED, rol
    assert everything(db) == before
    for rol in (TRABAJADOR, JEFE, ADMIN):
        found = device(rol).call("GET", path).json()["elementos"]
        assert [m["id"] for m in found] == [sent.json()["id"]], rol
    assert code(device(TECNICO).call("GET", path)) == DENIED
    assert not rows(db, "notificacion")


# --- Leer ---


def test_reading_by_parts(device, db, org, incident):
    worker, path = device(TRABAJADOR), f"/incidents/{incident}/messages"
    for number in range(1, 5):
        say(worker, incident, f"m{number}")
    ids = [m.id for m in rows(db, "mensaje", incidencia_id=incident)]

    def read(**query):
        text = "&".join(f"{k}={v}" for k, v in query.items())
        body = worker.call("GET", f"{path}?{text}").json()
        return [m["id"] for m in body["elementos"]], body["hay_mas"]

    assert read() == (ids, False)
    assert read(limite=2) == (ids[3:], True)
    assert read(limite=2, antes_de=ids[3]) == (ids[1:3], True)
    assert read(limite=2, antes_de=ids[1]) == (ids[:1], False)
    assert read(limite=2, despues_de=0) == (ids[:2], True)
    assert read(limite=2, despues_de=ids[2]) == (ids[3:], False)
    assert read(despues_de=ids[4]) == ([], False)
    assert read(despues_de=ids[0], antes_de=ids[3]) == (ids[1:3], False)


def test_a_conversation_gathers_its_incidents(device, db, org, attended):
    """El técnico lee la incidencia, pero no lo demás que escribió la persona."""
    worker = device(TRABAJADOR)
    path = f"/conversations/{conversation_of(db, org[TRABAJADOR])}/messages"
    worker.call("POST", path, envelope(contenido="Privado"))
    found = worker.call("GET", path).json()["elementos"]
    assert [(m["contenido"], m["incidencia_id"]) for m in found] == [
        (PROBLEM, attended),
        ("Privado", None),
    ]
    theirs = device(TECNICO).call("GET", f"/incidents/{attended}/messages")
    assert "Privado" not in theirs.text


def test_conversations_of_each_role(device, db, org, foreign):
    client = {"cliente_empresarial_id": org["client"]}
    manager = add_person(db, JEFE, mail="jefe2@x.example", **client)
    neighbour = add_person(
        db, TRABAJADOR, mail="v@y.example", cliente_empresarial_id=org["other_client"]
    )

    def owners(rol, query=""):
        answer = device(rol).call("GET", "/conversations" + query).json()
        found = [c["usuario"]["id"] for c in answer["elementos"]]
        assert answer["total"] == len(found)
        return sorted(found)

    worker, own = org[TRABAJADOR], org[JEFE]
    assert owners(TRABAJADOR) == owners(TRABAJADOR, "?de=MIAS") == [worker]
    # El jefe no ve la del otro jefe.
    assert owners(JEFE) == sorted([own, worker])
    assert owners(JEFE, "?de=MIAS") == [own]
    assert owners(JEFE, "?de=TRABAJADORES") == [worker]
    assert owners(ADMIN) == sorted([own, worker, manager, neighbour])
    assert owners(ADMIN, "?de=TRABAJADORES") == sorted([worker, neighbour])
    assert owners(ADMIN, f"?cliente_id={org['other_client']}") == [neighbour]
    assert owners(ADMIN, f"?cliente_id={foreign['client']}") == []
    assert code(device(TECNICO).call("GET", "/conversations")) == DENIED
    path = f"/conversations/{conversation_of(db, manager)}/messages"
    assert code(device(JEFE).call("GET", path)) == DENIED


def test_the_last_used_conversation_comes_first(device, db, org):
    def order():
        answer = device(JEFE).call("GET", "/conversations").json()
        return [c["usuario"]["id"] for c in answer["elementos"]]

    for rol in (JEFE, TRABAJADOR, JEFE):
        reported(device(rol), org["ruc"])
        assert order()[0] == org[rol]


def test_incidents_of_each_role(device, db, org):
    client = {"cliente_empresarial_id": org["client"]}
    manager = add_person(db, JEFE, mail="jefe2@x.example", **client)
    technician = add_person(
        db, TECNICO, mail="tec2@x.example", empresa_proveedora_id=org["id"]
    )
    worker = reported(device(TRABAJADOR), org["ruc"])
    own = reported(device(JEFE), org["ruc"])
    # De otro jefe de la misma empresa, copiada de la propia.
    update(
        db,
        "INSERT INTO incidencia (empresa_proveedora_id, cliente_empresarial_id,"
        " conversacion_id, ruc_id, usuario_afectado_id, creado_por_usuario_id, titulo)"
        " SELECT empresa_proveedora_id, cliente_empresarial_id, :conversation, ruc_id,"
        " :user, :user, 'Marca del otro jefe' FROM incidencia WHERE id = :id",
        conversation=conversation_of(db, manager),
        user=manager,
        id=own,
    )
    (theirs,) = (i.id for i in rows(db, "incidencia", usuario_afectado_id=manager))
    give(db, worker, org[TECNICO])
    give(db, own, technician)

    def ids(rol, query=""):
        answer = device(rol).call("GET", "/incidents" + query).json()
        found = [i["id"] for i in answer["elementos"]]
        assert answer["total"] == len(found)
        return found

    assert ids(TRABAJADOR) == [worker]
    assert ids(JEFE) == [own, worker]
    assert ids(JEFE, "?de=MIAS") == [own]
    assert ids(JEFE, "?de=TRABAJADORES") == [worker]
    # El técnico, solo las que atiende: ni las de otro ni las que están sin aceptar.
    assert ids(TECNICO) == [worker]
    assert ids(ADMIN) == [theirs, own, worker]
    assert ids(ADMIN, "?estado=ABIERTA") == [theirs]
    assert ids(ADMIN, "?estado=ABIERTA&estado=EN_ATENCION") == [theirs, own, worker]
    assert ids(ADMIN, f"?ruc_id={org['other_ruc']}") == []
    assert ids(ADMIN, f"?ruc_id={org['ruc']}&cliente_id={org['client']}&por_pagina=100")
    for rol, forbidden in ((JEFE, theirs), (TECNICO, own), (TRABAJADOR, own)):
        for path in ("", "/messages", "/events"):
            answer = device(rol).call("GET", f"/incidents/{forbidden}{path}")
            assert code(answer) == DENIED, (rol, path)


def test_the_client_never_receives_internal_data(device, db, org, attended):
    update(
        db,
        "UPDATE incidencia SET prioridad_actual = 'CRITICA',"
        " motivo_prioridad = 'Motivo interno' WHERE id = :id",
        id=attended,
    )
    common = {
        "id",
        "conversacion_id",
        "titulo",
        "ruc",
        "afectado",
        "creado_por",
        "suspendida",
        "fecha_creacion",
        "fecha_resolucion",
        "fecha_limite_confirmacion",
        "fecha_cierre",
        "motivo_cierre",
        "puede_reabrirse",
        "segundos_para_confirmar",
        "estado",
    }
    internal = {
        "cliente_empresarial_id",
        "responsable",
        "prioridad",
        "motivo_prioridad",
        "fecha_limite_respuesta",
    }
    for rol in CLIENT_USERS:
        one = device(rol).call("GET", f"/incidents/{attended}").json()
        (listed,) = device(rol).call("GET", "/incidents").json()["elementos"]
        assert set(one) == common
        assert one == listed
        assert one["estado"] == "ATENDIDO"
        assert code(device(rol).call("GET", f"/incidents/{attended}/events")) == DENIED
    for rol in (TECNICO, ADMIN):
        one = device(rol).call("GET", f"/incidents/{attended}").json()
        assert set(one) == common | internal
        assert (one["estado"], one["prioridad"]) == ("EN_ATENCION", "CRITICA")
        assert one["responsable"]["id"] == org[TECNICO]
        events = device(rol).call("GET", f"/incidents/{attended}/events").json()
        assert [e["tipo"] for e in events["elementos"]] == [
            "REPORTADA",
            "ATENCION_SOLICITADA",
        ]


# --- Título ---


def test_the_title_can_be_corrected(device, db, org, attended):
    for rol, title in ((TECNICO, "Impresora sin papel"), (ADMIN, "Impresora dañada")):
        answer = device(rol).call("PATCH", f"/incidents/{attended}", {"titulo": title})
        assert (answer.status_code, answer.json()["titulo"]) == (200, title)
        before = everything(db)
        device(rol).call("PATCH", f"/incidents/{attended}", {"titulo": title})
        assert everything(db) == before  # Repetirlo no hace nada.
    events = rows(db, "evento_incidencia", incidencia_id=attended)
    assert [(e.tipo, e.usuario_id) for e in events[2:]] == [
        ("TITULO_CORREGIDO", org[TECNICO]),
        ("TITULO_CORREGIDO", org[ADMIN]),
    ]
    assert rows(db, "mensaje", incidencia_id=attended)[0].contenido == PROBLEM
    before = everything(db)
    for rol in CLIENT_USERS:
        answer = device(rol).call("PATCH", f"/incidents/{attended}", {"titulo": "X"})
        assert code(answer) == DENIED
    for title in ("", "  ", "dos\nlíneas", "x" * 201):
        answer = device(ADMIN).call("PATCH", f"/incidents/{attended}", {"titulo": title})
        assert code(answer) == (422, "DATOS_INVALIDOS")
    assert everything(db) == before


# --- Avisos ---


def test_reading_notifications(device, db, org):
    first, second = (reported(device(TRABAJADOR), org["ruc"]) for _ in range(2))
    manager = device(JEFE)

    def unread():
        return manager.call("GET", "/notifications/unread").json()["no_leidas"]

    answer = manager.call("GET", "/notifications")
    found = answer.json()["elementos"]
    assert [n["incidencia_id"] for n in found] == [second, first]
    assert {n["tipo"] for n in found} == {"INCIDENCIA_DE_TRABAJADOR"}
    assert set(found[0]) == {
        "id",
        "tipo",
        "incidencia_id",
        "ruc_id",
        "fecha_creacion",
        "fecha_lectura",
    }
    assert unread() == 2
    path = f"/notifications/{found[0]['id']}/read"
    assert manager.call("POST", path).status_code == 204
    assert unread() == 1
    pending = manager.call("GET", "/notifications?no_leidas=true").json()
    assert ([n["id"] for n in pending["elementos"]], pending["total"]) == (
        [found[1]["id"]],
        1,
    )
    before = everything(db)
    assert manager.call("POST", path).status_code == 204
    assert everything(db) == before  # Conserva la hora de la primera lectura.

    # Las de otra persona no existen para quien pregunta.
    theirs = rows(db, "notificacion", usuario_id=org[TECNICO])[0].id
    foreign = manager.call("POST", f"/notifications/{theirs}/read")
    nobody = manager.call("POST", f"/notifications/{NOBODY}/read")
    assert code(foreign) == DENIED
    assert foreign.content == nobody.content
    assert everything(db) == before
    assert manager.call("POST", "/notifications/read").status_code == 204
    assert unread() == 0
    assert device(TECNICO).call("GET", "/notifications/unread").json() == {
        "no_leidas": 2
    }


def test_a_message_identifier_must_be_valid(device, org, incident):
    for value in (None, "", "x", 5):
        answer = say(device(TRABAJADOR), incident, identificador_envio=value)
        assert code(answer) == (422, "DATOS_INVALIDOS")
    assert say(
        device(TRABAJADOR), incident, identificador_envio=str(uuid4()).upper()
    ).status_code == 201


def test_looking_for_messages_automatically_is_not_activity(device, db, org, incident):
    """Recibir mensajes en segundo plano no alarga la sesión (10.6)."""
    worker, path = device(TRABAJADOR), f"/incidents/{incident}/messages"
    query = text(
        "SELECT max(fecha_ultima_actividad) FROM sesion_usuario WHERE usuario_id = :id"
    )

    def last_activity():
        db.rollback()
        return db.scalar(query, {"id": org[TRABAJADOR]})

    before = last_activity()
    automatic = {"X-Segundo-Plano": "1"}
    assert worker.call("GET", path, **automatic).status_code == 200
    assert last_activity() == before
    assert worker.call("GET", path).status_code == 200
    assert last_activity() > before
