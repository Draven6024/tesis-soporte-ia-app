"""Nunca hay dos responsables, tampoco con operaciones simultáneas."""

import pytest
from api_tools import MOVIL, acting_as, in_progress
from incident_tools import add_person, give, offer, reported, rows, row
from integrity_tools import at_the_same_time, email
from sqlalchemy import text

from app.models import Rol
from app.services import attention, cases, messages, organizations, users
from app.services.changes import InactiveRecord
from app.services.permissions import AccessDenied
from app.services.sessions import InvalidSession

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol

REFUSALS = (
    AccessDenied,
    InactiveRecord,
    InvalidSession,
    attention.NoLongerPending,
    attention.NotAvailable,
    attention.PendingTransfer,
    cases.SuspendedIncident,
    cases.TechnicianNotAvailable,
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
def scene(migrated_engine, db, org, patient, connect):
    """Una incidencia en la bandeja y tres personas de soporte."""
    second = add_person(
        db, TECNICO, mail="tecnico2@a.example", empresa_proveedora_id=org["id"]
    )
    incident = reported(connect(MOVIL, email(TRABAJADOR)), org["ruc"])
    people = {rol: org[rol] for rol in Rol} | {"second": second}
    return Scene(
        migrated_engine,
        db,
        incident,
        people,
        {key: acting_as(migrated_engine, id) for key, id in people.items()},
    )


class Scene:
    def __init__(self, engine, db, incident, people, actors):
        self.engine, self.db, self.incident = engine, db, incident
        self.people, self.actors = people, actors

    def offer(self, kind):
        return offer(self.db, self.incident, kind)["oferta_id"]

    def do(self, function, who, *args, **options):
        return lambda s: function(s, self.actors[who], self.incident, *args, **options)

    def together(self, first, *others):
        """El resultado de las demás, que esperan a la primera."""
        return at_the_same_time(
            self.engine,
            lambda s: in_progress(s, first),
            *(refused(action) for action in others),
        )

    def check(self, responsible):
        """Un responsable o ninguno, que coincide con la asignación vigente."""
        incident = row(self.db, "incidencia", self.incident)
        expected = None if responsible is None else self.people[responsible]
        assert incident.tecnico_responsable_id == expected
        current = rows(
            self.db,
            "asignacion_incidencia",
            incidencia_id=self.incident,
            estado="VIGENTE",
        )
        found = [a.tecnico_usuario_id for a in current]
        assert found == ([] if expected is None else [expected])
        waiting = rows(
            self.db, "solicitud_atencion", incidencia_id=self.incident, estado="PENDIENTE"
        )
        assert len(waiting) == (1 if expected is None else 0)


def test_the_first_to_accept_wins(scene):
    results = scene.together(
        scene.do(attention.accept_incident, "second"),
        scene.do(attention.accept_incident, TECNICO),
        scene.do(attention.accept_incident, ADMIN),
    )
    assert results == [attention.NotAvailable] * 2
    scene.check("second")
    greetings = [m for m in rows(scene.db, "mensaje") if m.tipo == "SISTEMA"]
    assert len(greetings) == 1


def test_accepting_twice_at_once_is_one_acceptance(scene):
    accept = scene.do(attention.accept_incident, TECNICO)
    (again,) = scene.together(accept, accept)
    assert again.incidencia.id == scene.incident
    scene.check(TECNICO)
    assert len(rows(scene.db, "asignacion_incidencia")) == 1


@pytest.mark.parametrize("first", ["reservar", "aceptar"])
def test_reserving_and_accepting_at_once(scene, first):
    reserve = scene.do(attention.reserve_for, ADMIN, scene.people["second"])
    accept = scene.do(attention.accept_incident, TECNICO)
    actions = (reserve, accept) if first == "reservar" else (accept, reserve)
    (result,) = scene.together(*actions)
    assert result is attention.NotAvailable
    scene.check(None if first == "reservar" else TECNICO)


@pytest.mark.parametrize("first", ["cancelar", "aceptar"])
def test_canceling_a_reservation_while_it_is_accepted(scene, first):
    with_session(scene, scene.do(attention.reserve_for, ADMIN, scene.people["second"]))
    cancel = scene.do(attention.cancel_reservation, ADMIN, scene.offer("assignment"))
    accept = scene.do(attention.accept_incident, "second")
    if first == "aceptar":
        assert scene.together(accept, cancel) == [attention.NoLongerPending]
    else:
        # Al volver a la bandeja también la puede aceptar, ya sin reserva.
        (result,) = scene.together(cancel, accept)
        assert result.incidencia.id == scene.incident
    scene.check("second")


@pytest.mark.parametrize("first", ["cancelar", "aceptar"])
def test_canceling_a_transfer_while_it_is_accepted(scene, first):
    give(scene.db, scene.incident, scene.people[TECNICO])
    with_session(scene, transfer(scene, TECNICO))
    cancel = scene.do(attention.cancel_transfer, TECNICO, scene.offer("transfer"))
    accept = scene.do(attention.accept_transfer, "second", scene.offer("transfer"))
    if first == "aceptar":
        # Ya no es suya.
        assert scene.together(accept, cancel) == [AccessDenied]
        scene.check("second")
    else:
        assert scene.together(cancel, accept) == [attention.NoLongerPending]
        scene.check(TECNICO)


def test_only_one_transfer_waits(scene):
    give(scene.db, scene.incident, scene.people[TECNICO])
    (result,) = scene.together(transfer(scene, TECNICO), transfer(scene, ADMIN))
    assert result is attention.PendingTransfer
    assert len(rows(scene.db, "derivacion_incidencia")) == 1


def test_a_message_does_not_arrive_after_losing_the_incident(scene):
    from uuid import uuid4

    give(scene.db, scene.incident, scene.people[TECNICO])
    with_session(scene, transfer(scene, TECNICO))
    write = scene.do(messages.send_to_incident, TECNICO, "Hola", uuid4())
    accept = scene.do(attention.accept_transfer, "second", scene.offer("transfer"))
    assert scene.together(accept, write) == [AccessDenied]


@pytest.mark.parametrize("operation", ["reservar", "derivar"])
@pytest.mark.parametrize("first", ["elegir", "desactivar"])
def test_choosing_a_technician_who_is_being_deactivated(scene, operation, first):
    """Nunca se elige a alguien que ya estaba inactivo."""
    if operation == "derivar":
        give(scene.db, scene.incident, scene.people[TECNICO])
        choose = transfer(scene, ADMIN)
    else:
        choose = scene.do(attention.reserve_for, ADMIN, scene.people["second"])

    def deactivate(session):
        users.deactivate_user(session, scene.actors[ADMIN], scene.people["second"])

    if first == "elegir":
        assert scene.together(choose, deactivate) == [None]
        return
    assert scene.together(deactivate, choose) == [cases.TechnicianNotAvailable]


def test_accepting_while_the_account_is_deactivated(scene):
    def deactivate(session):
        users.deactivate_user(session, scene.actors[ADMIN], scene.people["second"])

    accept = scene.do(attention.accept_incident, "second")
    assert scene.together(deactivate, accept) == [AccessDenied]
    scene.check(None)


def test_accepting_while_the_ruc_is_deactivated(scene, org):
    def deactivate(session):
        organizations.change_ruc_state(
            session,
            scene.actors[ADMIN],
            org["ruc"],
            activo=False,
            confirma_ultimo_ruc=True,
        )

    accept = scene.do(attention.accept_incident, TECNICO)
    assert scene.together(deactivate, accept) == [attention.NotAvailable]
    scene.check(None)


def test_accepting_while_the_client_is_deactivated(scene, org):
    """El mismo aviso que si ya estaba inactivo antes de esperar."""

    def deactivate(session):
        organizations.change_client_state(
            session, scene.actors[ADMIN], org["client"], activo=False
        )

    accept = scene.do(attention.accept_incident, TECNICO)
    assert scene.together(deactivate, accept) == [attention.NotAvailable]
    scene.check(None)


def transfer(scene, who):
    return scene.do(
        attention.request_transfer,
        who,
        tecnico_id=scene.people["second"],
        motivo="Hay que revisar la red",
    )


def with_session(scene, action):
    """Hace la operación y la confirma."""
    scene.db.rollback()
    scene.db.execute(text("SELECT 1"))
    scene.db.rollback()
    action(scene.db)
    scene.db.rollback()
