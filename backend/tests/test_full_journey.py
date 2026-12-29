"""El recorrido completo por HTTP, con los cuatro roles y en dos proveedoras a la vez.

Las dos dan los mismos pasos, alternándose, con los mismos nombres y números de RUC. Tras
cada paso se comprueba que a la otra no le cambió nada; al final, que ambas terminaron
con lo previsto y que nadie alcanza lo ajeno.
"""

from access_matrix import DENIED
from api_tools import MOVIL, Device, code, update
from incident_tools import check_consistent, report, reported, rows, say
from integrity_tools import CURRENT, CURRENT_HASH, NEW, RUC_B, create_provider
from pydantic import SecretStr
from sqlalchemy.orm import Session
from test_isolation_api import rows_of
from test_resolution_api import HOURS, act, confirm, let_pass, see

from app.models import Rol
from app.services.deadlines import process_deadlines

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
SUSPENDED = (409, "INCIDENCIA_SUSPENDIDA")

# Lo que debe quedar en el historial, en orden, y quién lo hizo. None es el sistema.
HISTORY = [
    ("REPORTADA", "worker"),
    ("ATENCION_SOLICITADA", "worker"),
    ("ATENCION_ACEPTADA", "ana"),
    ("TITULO_CORREGIDO", "ana"),
    ("PRIORIDAD_CAMBIADA", "ana"),
    ("INTERVENCION", "ana"),
    ("DERIVACION_SOLICITADA", "ana"),
    ("DERIVACION_ACEPTADA", "beto"),
    ("RESUELTA", "beto"),
    ("PROBLEMA_CONTINUA", "manager"),
    ("RESUELTA", "beto"),
    ("CERRADA_SIN_CONFIRMAR", None),
    ("REABIERTA", "manager"),
    ("DEVUELTA_A_BANDEJA", None),
    ("ATENCION_SOLICITADA", None),
    ("ASIGNACION_RESERVADA", "admin"),
    ("ATENCION_ACEPTADA", "ana"),
    ("SUSPENDIDA", "admin"),
    ("RECUPERADA", "admin"),
    ("DEVUELTA_A_BANDEJA", None),
    ("ATENCION_SOLICITADA", None),
    ("ATENCION_ACEPTADA", "beto"),
    ("RESUELTA", "beto"),
    ("CONFIRMADA", "worker"),
]
# De qué se avisó a cada persona, en orden. other es un técnico que no participa, y
# second, otro administrador. Los avisos sobre un RUC apuntan a ese RUC; los demás, a
# la incidencia.
NOTICES = {
    "worker": [
        "INCIDENCIA_ATENDIDA",
        "INCIDENCIA_RESUELTA",
        "INCIDENCIA_RESUELTA",
        "INCIDENCIA_CERRADA_SIN_CONFIRMAR",
        "INCIDENCIA_ATENDIDA",
        "RUC_DESACTIVADO",
        "RUC_REACTIVADO",
        "INCIDENCIA_ATENDIDA",
        "INCIDENCIA_RESUELTA",
    ],
    "manager": ["INCIDENCIA_DE_TRABAJADOR", "RUC_DESACTIVADO", "RUC_REACTIVADO"],
    "ana": [
        "INCIDENCIA_EN_BANDEJA",
        "DERIVACION_ACEPTADA",
        "INCIDENCIA_EN_BANDEJA",
        "ASIGNACION_PENDIENTE",
        "RUC_DESACTIVADO",
    ],
    "beto": [
        "INCIDENCIA_EN_BANDEJA",
        "DERIVACION_PENDIENTE",
        "PROBLEMA_CONTINUA",
        "INCIDENCIA_CERRADA_SIN_CONFIRMAR",
        "INCIDENCIA_REABIERTA",
        "INCIDENCIA_EN_BANDEJA",
        "INCIDENCIA_EN_BANDEJA",
        "INCIDENCIA_CONFIRMADA",
    ],
    "other": ["INCIDENCIA_EN_BANDEJA"] * 3,
    "admin": ["INCIDENCIA_EN_BANDEJA"] * 3,
    "second": ["INCIDENCIA_EN_BANDEJA"] * 3,
}
# Lo que exige 11.1: cambios de estado, suspensiones y restauraciones.
AUDIT = [
    "INCIDENCIA_SUSPENDIDA",
    "RUC_DESACTIVADO",
    "CUENTA_DESACTIVADA",
    "INCIDENCIA_RECUPERADA",
    "RUC_REACTIVADO",
]


class Journey:
    """Lo que ocurre en una proveedora, desde que registra a su cliente."""

    def __init__(self, app, engine, db, label, provider):
        self.app, self.engine, self.db = app, engine, db
        self.label, self.provider_id = label, provider["id"]
        self.ids = {"admin": provider[ADMIN], "other": provider[TECNICO]}
        self.ids["second"] = provider["second_admin"]
        self.devices = {}

    def enter(self, name, mail, password):
        device = self.devices[name] = Device(self.app, MOVIL)
        assert device.login(mail, password).status_code == 200
        return device

    def ask(self, name, method, path, body=None, status=200):
        answer = self.devices[name].call(method, path, body)
        assert answer.status_code == status, (name, path, answer.text)
        return answer.json() if answer.content else None

    def register(self, name, path, **data):
        """Lo registra el administrador; su dueño entra y cambia la contraseña."""
        mail = f"{name}@{self.label}.example"
        data |= {"nombres": name, "apellidos": "Ficticia", "correo": mail}
        created = self.ask("admin", "POST", path, data, 201)
        temporary = SecretStr(created["contrasena_temporal"])
        device = self.enter(name, mail, temporary)
        assert code(device.call("GET", "/incidents")) == (403, "CONTRASENA_TEMPORAL")
        assert device.change_password(temporary, NEW).status_code == 204
        self.enter(name, mail, NEW)
        self.ids[name] = created["usuario"]["id"]

    def expire(self, hours):
        """Pasa el tiempo y se ejecuta el programa de los plazos."""
        let_pass(self.db, hours * HOURS, self.incident)
        with Session(self.engine) as session:
            assert process_deadlines(session) == (1, 0)

    def steps(self):
        """Da un paso cada vez que se le pide, y dice cuál fue."""
        mail = {rol: f"{rol}.1@{self.label}.example" for rol in (ADMIN, TECNICO)}
        self.enter("admin", mail[ADMIN], CURRENT)
        self.enter("other", mail[TECNICO], CURRENT)
        self.enter("second", f"{ADMIN}.2@{self.label}.example", CURRENT)
        self.register("ana", "/technicians")
        self.register("beto", "/technicians")
        yield "personal"

        place = {"razon_social": "Bodega Norte S.A.C.", "direccion": "Jr. Norte 1"}
        company = {"nombre": "Bodega Norte", "correo": "norte@bodega.example"}
        company["ruc"] = place | {"numero_ruc": "20444444441"}
        created = self.ask("admin", "POST", "/clients", company, 201)
        client, self.ruc = (created[name]["id"] for name in ("cliente", "ruc"))
        self.address = created["direccion"]["id"]
        path = f"/clients/{client}"
        second = place | {"numero_ruc": "20444444442"}
        self.second = self.ask("admin", "POST", f"{path}/rucs", second, 201)
        self.register("manager", f"{path}/managers")
        self.register("worker", f"{path}/workers", direccion_principal_id=self.address)
        yield "cliente"

        ana, beto, worker, manager = (
            self.devices[name] for name in ("ana", "beto", "worker", "manager")
        )
        self.incident = id = reported(worker, self.ruc)
        path = f"/incidents/{id}"
        assert see(worker, id)["estado"] == see(manager, id)["estado"] == "PENDIENTE"
        # Antes de aceptarla solo se conoce su número y desde cuándo espera.
        (waiting,) = self.ask("ana", "GET", "/attention/tray")["elementos"]
        assert (waiting.pop("incidencia_id"), {*waiting}) == (id, {"fecha"})
        assert code(ana.call("GET", path)) == DENIED
        yield "reportar"

        self.ask("ana", "POST", f"{path}/accept")
        assert code(beto.call("POST", f"{path}/accept")) == (
            409,
            "INCIDENCIA_NO_DISPONIBLE",
        )
        assert see(worker, id)["estado"] == "ATENDIDO"
        self.ask("ana", "PATCH", path, {"titulo": "La caja no imprime"})
        priority = {"prioridad": "ALTA", "motivo": "No puede vender"}
        self.ask("ana", "PUT", f"{path}/priority", priority)
        assert say(ana, id, "¿Tiene papel?").status_code == 201
        assert say(worker, id, "Sí, está lleno.").status_code == 201
        self.ask("ana", "POST", f"{path}/interventions", {"descripcion": "Llamada"})
        # El cliente no ve la prioridad, quién responde ni el historial interno.
        assert not {"prioridad", "motivo_prioridad", "responsable"} & {*see(worker, id)}
        for step in ("events", "assignments"):
            assert code(manager.call("GET", f"{path}/{step}")) == DENIED
        yield "atender"

        choice = {"tecnico_id": self.ids["beto"], "motivo": "Es de su especialidad"}
        self.ask("ana", "POST", f"{path}/transfer", choice)
        (pending,) = self.ask("beto", "GET", "/attention/pending")["elementos"]
        assert (pending["tipo"], pending["incidencia_id"]) == ("DERIVACION", id)
        self.ask(
            "beto", "POST", f"{path}/transfer/accept", {"oferta_id": pending["oferta_id"]}
        )
        assert code(ana.call("GET", path)) == DENIED
        assert say(beto, id, "Cambié el cable.").status_code == 201
        yield "derivar"

        assert act(beto, id, "resolve").status_code == 200
        assert see(worker, id)["estado"] == "POR_CONFIRMAR"
        assert act(manager, id, "continue").json()["estado"] == "ATENDIDO"
        assert act(beto, id, "resolve").status_code == 200
        yield "resolver"

        self.expire(48)
        closed = see(worker, id)
        assert (closed["estado"], closed["puede_reabrirse"]) == ("CERRADA", True)
        assert code(say(worker, id)) == (409, "INCIDENCIA_CERRADA")
        yield "48 horas"

        assert act(manager, id, "reopen").json()["estado"] == "ATENDIDO"
        self.expire(2)
        assert see(worker, id)["estado"] == "PENDIENTE"
        assert code(beto.call("GET", path)) == DENIED
        yield "2 horas"

        choice = {"tecnico_id": self.ids["ana"]}
        self.ask("admin", "POST", f"{path}/assignment", choice)
        assert code(beto.call("POST", f"{path}/accept"))[0] == 409
        assert see(worker, id)["estado"] == "PENDIENTE"
        self.ask("ana", "POST", f"{path}/accept")
        yield "reservar"

        deactivate = f"/rucs/{self.ruc}/deactivate"
        refused = code(self.devices["admin"].call("POST", deactivate))
        assert refused == (409, "USUARIOS_AFECTADOS")
        # Es la dirección principal del trabajador: antes se le pone la del otro RUC.
        places = {"principal_id": self.second["direccion"]["id"]}
        places["adicionales"] = [self.address]
        self.ask("admin", "PUT", f"/users/{self.ids['worker']}/addresses", places)
        self.ask("admin", "POST", deactivate)
        assert see(worker, id)["suspendida"]
        for who in (worker, manager, ana):
            assert code(say(who, id)) == SUSPENDED
        assert code(act(ana, id, "resolve")) == SUSPENDED
        assert code(report(worker, self.ruc)) == (409, "RUC_NO_DISPONIBLE")
        # Lo demás del cliente sigue igual.
        available = self.ask("worker", "GET", "/incidents/rucs")
        assert [ruc["id"] for ruc in available] == [self.second["ruc"]["id"]]
        yield "suspender"

        # Después ya no podrá consultarlos.
        self.check_notices("ana")
        self.ask("admin", "POST", f"/users/{self.ids['ana']}/deactivate")
        assert code(ana.call("GET", path)) == (401, "SESION_INVALIDA")
        self.ask("admin", "POST", f"/rucs/{self.ruc}/reactivate")
        assert see(worker, id)["estado"] == "PENDIENTE"
        yield "recuperar sin su técnico"

        self.ask("beto", "POST", f"{path}/accept")
        assert act(beto, id, "resolve").status_code == 200
        body = confirm(worker, id, 5).json()
        assert (body["motivo_cierre"], body["puede_reabrirse"]) == ("CONFIRMADA", False)
        assert code(act(manager, id, "reopen")) == (409, "INCIDENCIA_NO_REABRIBLE")
        yield "confirmar"

    # --- Cómo terminó ---

    def name(self, user_id):
        return {id: name for name, id in self.ids.items()}.get(user_id)

    def check_notices(self, name, by_http=True):
        """De qué se le avisó y a qué apunta cada aviso: a la incidencia o al RUC."""
        expected = [
            (kind, None, self.ruc)
            if kind.startswith("RUC_")
            else (kind, self.incident, None)
            for kind in NOTICES[name]
        ]
        saved = rows(self.db, "notificacion", usuario_id=self.ids[name])
        assert [(n.tipo, n.incidencia_id, n.ruc_id) for n in saved] == expected, name
        if by_http:
            shown = self.ask(name, "GET", "/notifications?por_pagina=100")["elementos"]
            # Del más reciente al más antiguo.
            assert [(n["tipo"], n["incidencia_id"], n["ruc_id"]) for n in shown] == [
                *reversed(expected)
            ], name

    def check(self):
        path = f"/incidents/{self.incident}/events?por_pagina=100"
        found = self.ask("admin", "GET", path)
        events = [
            (e["tipo"], self.name(e["usuario"] and e["usuario"]["id"]))
            for e in found["elementos"]
        ]
        assert events == HISTORY
        for name in NOTICES:
            self.check_notices(name, by_http=name != "ana")
        own = {"empresa_proveedora_id": self.provider_id}
        audit = rows(self.db, "registro_actividad", **own)
        assert [r.accion for r in audit] == AUDIT
        assert {r.usuario_id for r in audit} == {self.ids["admin"]}
        (rating,) = rows(self.db, "evaluacion_incidencia", incidencia_id=self.incident)
        assert (rating.usuario_id, rating.calificacion) == (self.ids["worker"], 5)
        rated = rows(self.db, "evaluacion_tecnico", evaluacion_incidencia_id=rating.id)
        # Los dos trabajaron en ella. El que solo recibió avisos, no.
        assert {self.name(r.tecnico_usuario_id) for r in rated} == {"ana", "beto"}

    def check_isolated(self, other):
        """Nadie alcanza la incidencia de la otra proveedora, y en sus listas no está."""
        for name in ("admin", "beto", "other", "manager", "worker"):
            device = self.devices[name]
            assert code(device.call("GET", f"/incidents/{other.incident}")) == DENIED
            listed = self.ask(name, "GET", "/incidents")["elementos"]
            assert {i["id"] for i in listed} <= {self.incident}, name


def test_two_providers_live_the_same_without_touching(app, migrated_engine, db, people):
    with Session(migrated_engine) as session, session.begin():
        second = create_provider(session, "b", RUC_B)
    update(db, "UPDATE usuario SET contrasena_hash = :hash", hash=CURRENT_HASH)
    one = Journey(app, migrated_engine, db, "a", people)
    two = Journey(app, migrated_engine, db, "b", second)
    turns = [(one, one.steps(), two), (two, two.steps(), one)]
    done = None
    while done != {None}:
        done = set()
        for mine, steps, other in turns:
            before = rows_of(db, other.provider_id)
            done.add(next(steps, None))
            assert rows_of(db, other.provider_id) == before, done
        assert len(done) == 1
        check_consistent(db)
    one.check()
    two.check()
    # No se avisó a nadie más.
    total = sum(len(kinds) for kinds in NOTICES.values())
    assert len(rows(db, "notificacion")) == 2 * total
    one.check_isolated(two)
    two.check_isolated(one)
