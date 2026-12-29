"""Muchas personas a la vez, haciendo de todo sobre las mismas incidencias.

Primero, sin azar: el programa de los plazos y una petición coinciden en una incidencia
vencida. Después trabajan todas: unas rondas coordinadas, en las que nada se puede
rechazar, y operaciones al azar, con una semilla fija. El orden entre ellas cambia en
cada ejecución. Lo que se decide en los demás cruces tiene sus propias pruebas. Aquí se
exige lo que debe cumplirse siempre: solo rechazos previstos, todo lo aceptado guardado
una sola vez, un historial posible y ninguna incidencia sin salida.
"""

from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field
from random import Random
from threading import Barrier, Event

import pytest
from access_matrix import DENIED
from api_tools import MOVIL, Device, code
from incident_tools import (
    add_person,
    check_consistent,
    check_finished,
    envelope,
    fill,
    notices,
    reported,
    row,
    rows,
    say,
)
from integrity_tools import CURRENT, CURRENT_HASH, attempt, email, wait_until_blocked
from sqlalchemy import text
from sqlalchemy.orm import Session
from test_resolution_api import act, confirm

from app.models import Rol
from app.services import changes, reservations
from app.services.deadlines import process_deadlines

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
SECOND, OTHER_ADMIN = "tecnico2@a.example", "admin2@a.example"
# Operaciones al azar que intenta cada persona.
TURNS = 25

# Lo que anota en el historial cada operación, a nombre de quien la hace.
EVENTS = {
    "accept": "ATENCION_ACEPTADA",
    "interventions": "INTERVENCION",
    "resolve": "RESUELTA",
    "confirm": "CONFIRMADA",
    "continue": "PROBLEMA_CONTINUA",
    "reopen": "REABIERTA",
    "assignment": "ASIGNACION_RESERVADA",
    "assignment/reject": "ASIGNACION_RECHAZADA",
    "assignment/cancel": "ASIGNACION_CANCELADA",
    "transfer": "DERIVACION_SOLICITADA",
    "transfer/accept": "DERIVACION_ACEPTADA",
    "transfer/reject": "DERIVACION_RECHAZADA",
    "transfer/cancel": "DERIVACION_CANCELADA",
}
# Con qué dato enviado se reconoce en el historial.
DETAILS = {
    "interventions": "descripcion",
    "resolve": "identificador_envio",
    "assignment": "tecnico_id",
}
# Cómo queda una reserva o una derivación al responderla.
OFFERS = {"assignment": "asignacion_incidencia", "transfer": "derivacion_incidencia"}
ANSWERS = {"accept": "ACEPTADA", "reject": "RECHAZADA", "cancel": "CANCELADA"}

# Por qué se puede rechazar cada operación si otra se adelantó, además de por estar
# ocupada. Una consulta no tiene otro motivo, ni tampoco desactivar o reactivar.
ENDED = {"INCIDENCIA_CERRADA", "INCIDENCIA_SUSPENDIDA", "REGISTRO_INACTIVO"}
CONFLICTS = {
    "messages": ENDED,
    "attention-request": ENDED | {"INCIDENCIA_POR_CONFIRMAR"},
    "accept": {"INCIDENCIA_NO_DISPONIBLE"},
    "interventions": ENDED,
    "resolve": ENDED | {"INCIDENCIA_SIN_ATENDER", "RESPUESTA_PENDIENTE"},
    "confirm": ENDED | {"INCIDENCIA_SIN_RESOLVER"},
    "continue": ENDED | {"INCIDENCIA_SIN_RESOLVER"},
    "reopen": ENDED - {"INCIDENCIA_CERRADA"} | {"INCIDENCIA_NO_REABRIBLE"},
    "assignment": ENDED | {"INCIDENCIA_NO_DISPONIBLE", "TECNICO_NO_DISPONIBLE"},
    "assignment/reject": ENDED | {"YA_NO_PENDIENTE"},
    "assignment/cancel": ENDED | {"YA_NO_PENDIENTE"},
    "transfer": ENDED
    | {"INCIDENCIA_SIN_ATENDER", "TECNICO_NO_DISPONIBLE", "DERIVACION_PENDIENTE"},
    "transfer/accept": ENDED | {"YA_NO_PENDIENTE"},
    "transfer/reject": ENDED | {"YA_NO_PENDIENTE"},
    "transfer/cancel": ENDED | {"YA_NO_PENDIENTE"},
}
# Lo que no se le permite a cada rol si la atiende otra persona.
NOT_THEIRS = {
    TECNICO: {"messages", "interventions", "resolve", "transfer"},
    ADMIN: {"resolve"},
}

# Qué puede ocurrir en cada estado, y en cuál deja la incidencia.
STEPS = {
    "ABIERTA": {
        "ASIGNACION_RESERVADA": "ABIERTA",
        "ASIGNACION_RECHAZADA": "ABIERTA",
        "ASIGNACION_CANCELADA": "ABIERTA",
        "ATENCION_SOLICITADA": "ABIERTA",
        "ATENCION_ACEPTADA": "EN_ATENCION",
    },
    "EN_ATENCION": {
        "DERIVACION_SOLICITADA": "EN_ATENCION",
        "DERIVACION_RECHAZADA": "EN_ATENCION",
        "DERIVACION_CANCELADA": "EN_ATENCION",
        "DERIVACION_ACEPTADA": "EN_ATENCION",
        "INTERVENCION": "EN_ATENCION",
        "RESUELTA": "RESUELTA",
        "DEVUELTA_A_BANDEJA": "ABIERTA",
        # Se reabrió y su técnico ya no estaba.
        "ATENCION_SOLICITADA": "ABIERTA",
    },
    "RESUELTA": {
        "INTERVENCION": "RESUELTA",
        "CONFIRMADA": "CERRADA",
        "CERRADA_SIN_CONFIRMAR": "CERRADA",
        "PROBLEMA_CONTINUA": "EN_ATENCION",
        "DEVUELTA_A_BANDEJA": "ABIERTA",
    },
    "CERRADA": {"REABIERTA": "EN_ATENCION"},
}
# Suspendida solo se puede recuperar. Si se va un técnico, se cancela lo que tenía
# sin responder.
WHILE_SUSPENDED = {"ASIGNACION_CANCELADA", "DERIVACION_CANCELADA"}


# --- El programa y una petición, en la misma incidencia ---


@pytest.mark.parametrize("first", ["programa", "petición"])
@pytest.mark.parametrize("kind", ["RESUELTA", "REABIERTA"])
def test_a_deadline_is_applied_once_if_the_program_meets_a_request(
    migrated_engine, db, org, patient, connect, kind, first
):
    """Los dos la encuentran vencida y esperan por ella. Lo aplica quien llegó primero.

    El programa siempre es otro proceso: solo los coordina PostgreSQL.
    """
    person = connect(MOVIL, email(JEFE if kind == "RESUELTA" else ADMIN))
    fill(db, org, kind, 1, "interval '-1 minute'")
    (incident,) = rows(db, "incidencia")
    (assignment,) = rows(db, "asignacion_incidencia")
    path = f"/incidents/{incident.id}"

    def ask():
        if kind == "REABIERTA":
            return person.call("POST", f"{path}/accept")
        # Sin consultarla antes: entonces se aplicaría el plazo.
        seen = incident.fecha_resolucion.isoformat()
        body = {"calificacion": 5, "fecha_resolucion": seen}
        return person.call("POST", f"{path}/confirm", body)

    def run_the_program():
        return attempt(migrated_engine, "programa", process_deadlines)

    # El nombre es el de su conexión. Las de la API no tienen.
    steps = [("programa", run_the_program), ("", ask)]
    db.rollback()
    with Session(migrated_engine) as holder, ThreadPoolExecutor(2) as executor:
        query = text("SELECT FROM incidencia WHERE id = :id FOR UPDATE")
        holder.execute(query, {"id": incident.id})
        running = {}
        for name, step in steps if first == "programa" else reversed(steps):
            running[name] = executor.submit(step)
            # Lo único ocupado es esa incidencia: la quiere cambiar.
            wait_until_blocked(migrated_engine, name, running[name])
        holder.rollback()
        applied, answer = running["programa"].result(60), running[""].result(60)

    assert applied == ((1, 0) if first == "programa" else (0, 0))
    events = [(e.tipo, e.usuario_id) for e in rows(db, "evento_incidencia")]
    if kind == "RESUELTA":
        assert code(answer) == (409, "INCIDENCIA_CERRADA")
        assert events == [("CERRADA_SIN_CONFIRMAR", None)]
        assert not rows(db, "evaluacion_incidencia")
        check_finished(db, assignment, "CIERRE", incident.fecha_limite_confirmacion)
        closed = "INCIDENCIA_CERRADA_SIN_CONFIRMAR"
        told = [(closed, org[TECNICO]), (closed, org[TRABAJADOR])]
    else:
        assert answer.status_code == 200
        assert events == [
            ("DEVUELTA_A_BANDEJA", None),
            ("ATENCION_SOLICITADA", None),
            ("ATENCION_ACEPTADA", org[ADMIN]),
        ]
        ended, current = rows(db, "asignacion_incidencia")
        assert (ended.motivo_fin, ended.fecha_fin) == (
            "SIN_RESPUESTA",
            incident.fecha_limite_respuesta,
        )
        assert (current.tecnico_usuario_id, current.estado) == (org[ADMIN], "VIGENTE")
        team = (org[ADMIN], org["second_admin"], org[TECNICO])
        told = [("INCIDENCIA_EN_BANDEJA", id) for id in team]
        told.append(("INCIDENCIA_ATENDIDA", org[TRABAJADOR]))
    assert notices(db, incident.id) == sorted(told)
    check_consistent(db)


# --- Lo que hace cada persona ---


@dataclass(eq=False)
class Person:
    """Alguien que hace cosas al azar con su propio dispositivo."""

    id: int
    rol: Rol
    mail: str
    device: Device
    random: Random
    actions: list
    incidents: list[int]
    # Lo que se le aceptó, en orden: la operación, la incidencia y lo que envió.
    done: list = field(default_factory=list)
    # Peticiones en las que perdió el acceso antes de terminar.
    interrupted: int = 0
    # Lo que desactivó y todavía no ha vuelto a activar.
    inactive: str | None = None

    def pick(self):
        return self.random.choice(self.incidents)

    def work(self):
        for _ in range(TURNS):
            self.random.choice(self.actions)(self)

    def accepted(self, step, answer):
        """Dice si se aceptó. Si no, comprueba que sea por un motivo previsto."""
        if answer.status_code < 400:
            return True
        allowed = {(409, name) for name in CONFLICTS.get(step, ())}
        allowed |= {(503, "CUENTA_OCUPADA"), DENIED}
        if self.rol != ADMIN:
            # Se puede desactivar su cuenta o su empresa.
            allowed.add((401, "SESION_INVALIDA"))
        assert code(answer) in allowed, (self.mail, step, answer.text)
        if answer.status_code == 401:
            # Quizá ya pueda volver a entrar.
            self.device.login(self.mail, CURRENT)
        if code(answer) == DENIED and step not in NOT_THEIRS.get(self.rol, ()):
            self.interrupted += 1
        return False

    def look(self, path):
        answer = self.device.call("GET", path)
        return answer.json() if self.accepted("consultar", answer) else None

    def send(self, step, incident_id, body=None):
        """Dice si se aceptó. Entonces la anota, para comprobar que se guardó."""
        answer = act(self.device, incident_id, step, body)
        if not self.accepted(step, answer):
            return False
        sent = dict(body or {})
        if step == "messages":
            sent["id"] = answer.json()["id"]
        # Dos cosas se aceptan sin cambiar nada: pedir un técnico, que ya está pedido si
        # no lo tiene, y repetir la misma confirmación. Una aceptación siempre es nueva:
        # quien la pide vio que no tenía responsable después de terminar lo anterior, y
        # nadie más puede dejarla a su nombre. Repetirla se prueba con accept_again.
        repeated = step == "confirm" and (step, incident_id, sent) in self.done
        if step != "attention-request" and not repeated:
            self.done.append((step, incident_id, sent))
        return True

    def accept_again(self, incident_id):
        """La que ya atiende, como tras un corte de red. No es otra asignación."""
        return self.accepted("accept", act(self.device, incident_id, "accept"))

    def text(self):
        """Distinto en cada operación aceptada."""
        return f"Avance {len(self.done)}"

    def write(self, incident_id):
        return self.send("messages", incident_id, envelope(contenido=self.text()))

    def choose(self, step, incident_id, technician_id):
        """La reserva o la deriva para ese técnico."""
        body = {"tecnico_id": technician_id}
        if step == "transfer":
            body["motivo"] = "Es de su especialidad"
        return self.send(step, incident_id, body)

    def answer(self, how, choose):
        """Acepta o rechaza una reserva o una derivación, si tiene alguna.

        choose elige entre las que esperan su respuesta.
        """
        pending = self.look("/attention/pending")
        if not pending or not pending["elementos"]:
            return False
        offer = choose(pending["elementos"])
        if (offer["tipo"], how) == ("ASIGNACION", "accept"):
            return self.send("accept", offer["incidencia_id"])
        kind = {"ASIGNACION": "assignment", "DERIVACION": "transfer"}[offer["tipo"]]
        body = {"oferta_id": offer["oferta_id"]}
        return self.send(f"{kind}/{how}", offer["incidencia_id"], body)

    def cancel(self, incident_id):
        """La reserva o la derivación que esté pendiente, si hay alguna."""
        history = self.look(f"/incidents/{incident_id}/assignments")
        if not history:
            return False
        for name, kind in (("asignaciones", "assignment"), ("derivaciones", "transfer")):
            for offer in history[name]:
                if offer["estado"] == "PENDIENTE":
                    body = {"oferta_id": offer["id"]}
                    return self.send(f"{kind}/cancel", incident_id, body)
        return False


def writes(person):
    person.write(person.pick())


def asks(person):
    person.send("attention-request", person.pick())


def answers_the_solution(person):
    step = person.random.choice(["confirm", "continue", "reopen"])
    body = {"calificacion": person.random.randint(1, 5)} if step == "confirm" else None
    person.send(step, person.pick(), body)


def accepts(person):
    """La primera de la bandeja: es la que quieren todos."""
    tray = person.look("/attention/tray")
    if tray and tray["elementos"]:
        person.send("accept", tray["elementos"][0]["incidencia_id"])


def solves(person):
    person.send("resolve", person.pick(), envelope())


def works(person):
    person.send("interventions", person.pick(), {"descripcion": person.text()})


def chooses(step, technicians):
    """La reserva o la deriva para cualquiera de los técnicos."""

    def choose(person):
        person.choose(step, person.pick(), person.random.choice(technicians))

    return choose


def answers_an_offer(person):
    how = "accept" if person.random.random() < 0.6 else "reject"
    person.answer(how, person.random.choice)


def cancels(person):
    person.cancel(person.pick())


def switches(paths):
    """De vez en cuando desactiva el RUC, la empresa o a un técnico, y lo reactiva.

    Si lo dejara inactivo, casi todo lo que intentan los demás se rechazaría.
    """

    def switch(person):
        step, path, body = "reactivate", person.inactive, None
        if not path:
            if person.random.random() < 0.7:
                # Al consultarlas también se aplican los plazos vencidos.
                person.look("/incidents")
                return
            step, path = "deactivate", person.random.choice(paths)
            body = {"confirma_ultimo_ruc": True} if "/rucs/" in path else None
        answer = person.device.call("POST", f"{path}/{step}", body)
        if person.accepted(step, answer):
            person.done.append((step, path, None))
            person.inactive = path if step == "deactivate" else None

    return switch


# --- Cómo queda ---


def check_saved(db, person, last_event, last_message):
    """Todo lo que se le aceptó está guardado, una vez y en su orden. Y nada más."""

    def made(step, *names):
        found = [(id, sent) for one, id, sent in person.done if one == step]
        return [(id, *(sent[name] for name in names)) for id, sent in found]

    messages = rows(db, "mensaje", remitente_usuario_id=person.id)
    assert made("messages", "id", "identificador_envio", "contenido") == [
        (m.incidencia_id, m.id, str(m.identificador_envio), m.contenido)
        for m in messages
        if m.id > last_message
    ]
    ratings = rows(db, "evaluacion_incidencia", usuario_id=person.id)
    assert made("confirm", "calificacion") == [
        (r.incidencia_id, r.calificacion) for r in ratings
    ]
    mine = {"asignada_por_usuario_id": person.id, "origen": "ADMINISTRADOR"}
    reserved = rows(db, "asignacion_incidencia", **mine)
    assert made("assignment", "tecnico_id") == [
        (a.incidencia_id, a.tecnico_usuario_id) for a in reserved
    ]
    offered = rows(db, "derivacion_incidencia", solicitada_por_usuario_id=person.id)
    assert made("transfer", "tecnico_id") == [
        (d.incidencia_id, d.destino_usuario_id) for d in offered
    ]

    events = rows(db, "evento_incidencia", usuario_id=person.id)
    events = deque(e for e in events if e.id > last_event)

    def take(kind, incident_id):
        event = events.popleft()
        assert (event.tipo, event.incidencia_id) == (kind, incident_id), event
        return event

    for step, id, sent in person.done:
        if step == "messages":
            continue
        if step == "resolve" and events and events[0].tipo == "DERIVACION_CANCELADA":
            # Tenía una derivación sin responder.
            take("DERIVACION_CANCELADA", id)
        event = take(EVENTS[step], id)
        if step in DETAILS:
            assert event.detalle[DETAILS[step]] == sent[DETAILS[step]], event
        if step == "reopen" and events and events[0].tipo == "ATENCION_SOLICITADA":
            # Su técnico ya no estaba.
            take("ATENCION_SOLICITADA", id)
        if "oferta_id" in sent:
            kind, answer = step.split("/")
            offer = row(db, OFFERS[kind], sent["oferta_id"])
            assert (offer.incidencia_id, offer.estado) == (id, ANSWERS[answer]), offer
    assert not events


def check_interrupted(workers, disruptor, org):
    """Solo pierde el acceso a mitad de una petición quien se desactivó entonces.

    Una vez por desactivación, como máximo: después, su sesión ya no vale.
    """
    stops = Counter(
        path for step, path, _ in disruptor.done if step == "deactivate"
    )
    for person in workers:
        client = person.rol in (JEFE, TRABAJADOR)
        own = f"/clients/{org['client']}" if client else f"/users/{person.id}"
        assert person.interrupted <= stops[own], person.mail


def check_switches(db, person, last_event):
    """Cada desactivación y reactivación está en la auditoría. Suspender es su efecto."""
    tables = {"clients": "cliente_empresarial", "rucs": "ruc", "users": "usuario"}
    expected = []
    for step, path, _ in person.done:
        _, kind, id = path.split("/")
        expected.append((tables[kind], int(id), step == "reactivate"))
    assert expected == [
        (r.entidad, r.entidad_id, "REACTIVAD" in r.accion)
        for r in rows(db, "registro_actividad", usuario_id=person.id)
        if r.entidad != "incidencia"
    ]
    events = rows(db, "evento_incidencia", usuario_id=person.id)
    kinds = {e.tipo for e in events if e.id > last_event}
    assert kinds <= {"SUSPENDIDA", "RECUPERADA"} | WHILE_SUSPENDED


def check_history(db, first, last_event):
    """Rehace la incidencia desde su historial: solo pasos posibles, y da lo guardado."""
    state, technician, suspended = first.estado, first.tecnico_responsable_id, False
    # Cada vez que alguien empezó a atenderla.
    attended = [technician] if technician else []
    for event in rows(db, "evento_incidencia", incidencia_id=first.id):
        if event.id <= last_event:
            continue
        kind, who = event.tipo, event.usuario_id
        if kind in ("SUSPENDIDA", "RECUPERADA"):
            assert state != "CERRADA" and suspended == (kind == "RECUPERADA"), event
            suspended = not suspended
            continue
        assert not suspended or kind in WHILE_SUSPENDED, event
        assert kind in STEPS[state], (state, event)
        if (state, kind) == ("EN_ATENCION", "ATENCION_SOLICITADA"):
            # Al reabrirla no la retomó nadie.
            attended.pop()
        state = STEPS[state][kind]
        if kind in ("ATENCION_ACEPTADA", "DERIVACION_ACEPTADA"):
            assert who != technician, event
            technician = who
        elif state == "ABIERTA":
            technician = None
        elif kind in ("RESUELTA", "INTERVENCION"):
            assert who == technician, event
        if kind in ("ATENCION_ACEPTADA", "DERIVACION_ACEPTADA", "REABIERTA"):
            attended.append(technician)
    saved = row(db, "incidencia", first.id)
    assert (state, technician, suspended) == (
        saved.estado,
        saved.tecnico_responsable_id,
        saved.fecha_suspension is not None,
    )
    started = [
        (a.fecha_inicio, a.tecnico_usuario_id)
        for a in rows(db, "asignacion_incidencia", incidencia_id=first.id)
        if a.fecha_inicio
    ]
    assert [technician for _, technician in sorted(started)] == attended


def check_expired(db, expired, applied, last_event):
    """Las que ya habían vencido al empezar: se les aplicó antes que nada.

    applied son los plazos que aplicó el programa.
    """
    events = [e for e in rows(db, "evento_incidencia") if e.id > last_event]
    first = {e.incidencia_id: e.tipo for e in reversed(events)}
    kinds = {"RESUELTA": "CERRADA_SIN_CONFIRMAR", "EN_ATENCION": "DEVUELTA_A_BANDEJA"}
    assert [first[i.id] for i in expired] == [kinds[i.estado] for i in expired]
    # Los demás plazos los aplicaron las peticiones.
    ended = [
        e
        for e in events
        if e.tipo == "CERRADA_SIN_CONFIRMAR" or e.detalle.get("motivo") == "SIN_RESPUESTA"
    ]
    assert applied <= len(ended)


def check_can_end(db, org, connect, paths, incidents):
    """Con todo activo otra vez, cualquiera se puede atender y cerrar."""
    admin = connect(MOVIL, email(ADMIN))
    for path in paths:
        assert admin.call("POST", f"{path}/reactivate").status_code == 200
    worker = connect(MOVIL, email(TRABAJADOR))
    mails = {u.id: u.correo for u in rows(db, "usuario")}
    for id in incidents:
        found = row(db, "incidencia", id)
        reserved = rows(db, "asignacion_incidencia", incidencia_id=id, estado="PENDIENTE")
        if found.estado == "ABIERTA":
            technician = reserved[0].tecnico_usuario_id if reserved else org[TECNICO]
            device = connect(MOVIL, mails[technician])
            assert device.call("POST", f"/incidents/{id}/accept").status_code == 200
        elif found.estado == "EN_ATENCION":
            device = connect(MOVIL, mails[found.tecnico_responsable_id])
        if found.estado in ("ABIERTA", "EN_ATENCION"):
            assert say(device, id).status_code == 201
            assert act(device, id, "resolve").status_code == 200
        if found.estado != "CERRADA":
            assert confirm(worker, id).status_code == 200
    assert {i.estado for i in rows(db, "incidencia")} == {"CERRADA"}
    check_consistent(db)


# --- Todas a la vez ---


def all_at_once(executor, *steps):
    """Da todos los pasos a la vez y devuelve cómo terminó cada uno."""
    start = Barrier(len(steps))

    def go(step):
        start.wait(60)
        return step()

    # Si algo falló de forma imprevista, el error sale aquí.
    return [*executor.map(go, steps, timeout=120)]


def coordinated_rounds(workers, incidents, run_the_program):
    """Cuatro rondas con todas las operaciones, y el programa en la primera.

    Dentro de una ronda, los pasos no dependen unos de otros: en cualquier orden, todos se
    deben aceptar.
    """
    worker, manager, first, second, admin = workers
    one, two, three, solved, waiting, late, lost = incidents

    def of(incident_id):
        return lambda offers: next(o for o in offers if o["incidencia_id"] == incident_id)

    yield (
        lambda: worker.write(one),
        lambda: manager.send("continue", solved),
        lambda: first.send("accept", one),
        lambda: second.send("accept", two),
        lambda: admin.choose("assignment", three, first.id),
        # late y lost ya habían vencido.
        lambda: run_the_program() == (2, 0),
    )
    yield (
        lambda: worker.send("reopen", late),
        lambda: manager.write(two),
        lambda: (
            first.accept_again(one)
            and first.answer("reject", of(three))
            and first.send("resolve", solved, envelope())
        ),
        lambda: second.choose("transfer", two, first.id),
        lambda: (
            admin.choose("transfer", one, second.id)
            and admin.choose("transfer", waiting, second.id)
        ),
    )
    yield (
        lambda: worker.send("confirm", solved, {"calificacion": 5}),
        lambda: manager.write(one),
        lambda: (
            first.answer("accept", of(two))
            and first.send("interventions", one, {"descripcion": first.text()})
        ),
        lambda: second.answer("reject", of(one)),
        lambda: (
            admin.choose("assignment", three, second.id) and admin.cancel(waiting)
        ),
    )
    yield (
        lambda: worker.write(three),
        lambda: manager.write(waiting),
        lambda: first.write(waiting),
        lambda: second.send("accept", lost),
        lambda: admin.cancel(three),
    )


@pytest.mark.parametrize(
    ("seed", "processes"), [(1, "uno"), (2, "varios"), (3, "varios")]
)
def test_whatever_happens_at_once_stays_consistent(
    migrated_engine, monkeypatch, db, org, connect, seed, processes
):
    if processes == "varios":
        # Solo las coordina PostgreSQL, como si cada una llegara a un servidor.
        monkeypatch.setattr(reservations, "_in_turn", lambda *_: nullcontext())
    owner = {"empresa_proveedora_id": org["id"], "contrasena_hash": CURRENT_HASH}
    second = add_person(db, TECNICO, mail=SECOND, **owner)
    other_admin = add_person(db, ADMIN, mail=OTHER_ADMIN, **owner)
    technicians = [org[TECNICO], second]
    paths = [f"/clients/{org['client']}", f"/rucs/{org['ruc']}"]
    paths += [f"/users/{id}" for id in technicians]

    client = [writes, asks, answers_the_solution, answers_the_solution]
    attends = [accepts, accepts, writes, solves, solves, works, answers_an_offer]
    attends += [answers_an_offer, chooses("transfer", technicians)]
    directs = [chooses("assignment", technicians), chooses("transfer", technicians)]
    team = [
        (org[TRABAJADOR], TRABAJADOR, email(TRABAJADOR), client),
        (org[JEFE], JEFE, email(JEFE), client),
        (org[TECNICO], TECNICO, email(TECNICO), attends),
        (second, TECNICO, SECOND, attends),
        (org[ADMIN], ADMIN, email(ADMIN), [*directs, cancels, cancels, accepts, solves]),
        (other_admin, ADMIN, OTHER_ADMIN, [switches(paths)]),
    ]
    incidents = []
    people = [
        Person(
            id=id,
            rol=rol,
            mail=mail,
            device=connect(MOVIL, mail),
            random=Random(f"{seed}-{mail}"),
            actions=actions,
            incidents=incidents,
        )
        for id, rol, mail, actions in team
    ]
    *workers, disruptor = people

    for _ in range(3):
        reported(workers[0].device, org["ruc"])
    for limit in ("1 hour", "-1 minute"):
        for kind in ("RESUELTA", "REABIERTA"):
            fill(db, org, kind, 1, f"interval '{limit}'", assigned=True)
    before = rows(db, "incidencia")
    incidents.extend(i.id for i in before)
    last_event = rows(db, "evento_incidencia")[-1].id
    last_message = rows(db, "mensaje")[-1].id
    finished = Event()

    def run_the_program():
        with Session(migrated_engine) as session:
            return process_deadlines(session)

    def keep_running():
        """Una y otra vez mientras trabajan. Devuelve cuántos plazos aplicó."""
        applied = 0
        while not finished.is_set():
            applied += run_the_program()[0]
            finished.wait(0.05)
        return applied

    db.rollback()
    with ThreadPoolExecutor(len(people) + 1) as executor:
        with monkeypatch.context() as patiently:
            # Cada una espera su turno, por mucho que tarde.
            patiently.setattr(changes, "CHANGE_WAIT", 60)
            for steps in coordinated_rounds(workers, [*incidents], run_the_program):
                assert all(all_at_once(executor, *steps))
        done = {step for person in workers for step, *_ in person.done}
        assert done == {"messages", *EVENTS}

        # Lo demás es al azar. Estas vencen mientras trabajan.
        for kind in ("RESUELTA", "REABIERTA"):
            fill(db, org, kind, 2, "interval '3 seconds'", assigned=True)
        before += rows(db, "incidencia")[len(before) :]
        incidents[:] = [i.id for i in before]
        db.rollback()
        program = executor.submit(keep_running)
        try:
            all_at_once(executor, *(person.work for person in people))
        finally:
            finished.set()
        applied = 2 + program.result(timeout=60)

    for person in workers:
        check_saved(db, person, last_event, last_message)
    check_switches(db, disruptor, last_event)
    check_interrupted(workers, disruptor, org)
    check_consistent(db)
    for incident in before:
        check_history(db, incident, last_event)
    check_expired(db, before[5:7], applied, last_event)
    check_can_end(db, org, connect, paths, incidents)
