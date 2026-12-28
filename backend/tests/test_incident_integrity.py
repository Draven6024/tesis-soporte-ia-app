"""PostgreSQL aplica las reglas de conversaciones, incidencias y atención."""

import json
from uuid import uuid4

import pytest
from integrity_tools import (
    CHECK,
    FOREIGN_KEY,
    NO_PERMISSION,
    NOT_NULL,
    RUC_A,
    RUC_B,
    TOO_LONG,
    UNIQUE,
    delete_all_rows,
    insert,
    rejected,
)
from sqlalchemy import text

CREATED = "2026-01-01T00:00Z"
SOLVED = "2026-01-02T00:00Z"
TOO_SOON = "2026-01-03T23:59:59Z"
LIMIT = "2026-01-04T00:00Z"
LATER = "2026-01-05T00:00Z"
MUCH_LATER = "2026-02-01T00:00Z"

# Tablas que la aplicación solo puede consultar y ampliar.
APPEND_ONLY = [
    "mensaje",
    "evento_incidencia",
    "evaluacion_incidencia",
    "evaluacion_tecnico",
]
# Tablas que cambian, pero de las que no se borra nada.
KEPT = [
    "conversacion",
    "incidencia",
    "solicitud_atencion",
    "asignacion_incidencia",
    "derivacion_incidencia",
]


class Company:
    """Un cliente con su RUC, un jefe y dos trabajadores, cada uno con conversación."""

    def __init__(self, connection, provider, name, number):
        self.provider, self.connection = provider, connection
        owner = {"empresa_proveedora_id": provider}
        self.id = insert(connection, "cliente_empresarial", nombre=name, **owner)
        self.ruc = insert(
            connection,
            "ruc",
            cliente_empresarial_id=self.id,
            numero_ruc=number,
            **owner,
        )
        self.manager = self.person("JEFE_MYPE")
        self.worker = self.person("TRABAJADOR")
        self.colleague = self.person("TRABAJADOR")
        self.chat = self.conversation(self.worker)
        self.other_chat = self.conversation(self.colleague)

    def person(self, rol):
        return insert(
            self.connection,
            "usuario",
            rol=rol,
            correo=f"{uuid4()}@x.example",
            cliente_empresarial_id=self.id,
        )

    def conversation(self, user):
        return insert(
            self.connection,
            "conversacion",
            usuario_id=user,
            cliente_empresarial_id=self.id,
        )

    def incident(self, **changes):
        """Una incidencia del trabajador, abierta y sin técnico salvo que se indique."""
        values = {
            "empresa_proveedora_id": self.provider,
            "cliente_empresarial_id": self.id,
            "conversacion_id": self.chat,
            "ruc_id": self.ruc,
            "usuario_afectado_id": self.worker,
            "creado_por_usuario_id": self.worker,
            "fecha_creacion": CREATED,
        }
        return insert(self.connection, "incidencia", **values | changes)


class World:
    """Dos proveedoras. La primera tiene dos clientes y tres personas de soporte."""

    def __init__(self, connection):
        self.connection = connection
        self.provider = insert(connection, "empresa_proveedora", ruc=RUC_A)
        self.foreign_provider = insert(connection, "empresa_proveedora", ruc=RUC_B)
        self.sun = Company(connection, self.provider, "Sol", "20500000001")
        self.moon = Company(connection, self.provider, "Luna", "20500000002")
        self.foreign = Company(connection, self.foreign_provider, "Mar", "20500000003")
        self.admin = self.staff("ADMINISTRADOR_SOPORTE", self.provider)
        self.technician = self.staff("TECNICO", self.provider)
        self.second = self.staff("TECNICO", self.provider)
        self.outsider = self.staff("TECNICO", self.foreign_provider)

    def staff(self, rol, provider):
        return insert(
            self.connection,
            "usuario",
            rol=rol,
            correo=f"{uuid4()}@x.example",
            empresa_proveedora_id=provider,
        )

    def add(self, table, incident, **changes):
        """Una fila válida de una tabla que depende de esa incidencia."""
        provider = {"empresa_proveedora_id": self.provider}
        values = {
            "mensaje": {
                "conversacion_id": self.sun.chat,
                "remitente_usuario_id": self.sun.worker,
                "identificador_envio": str(uuid4()),
            },
            "solicitud_atencion": provider
            | {"solicitada_por_usuario_id": self.sun.worker},
            "asignacion_incidencia": provider
            | {
                "tecnico_usuario_id": self.technician,
                "asignada_por_usuario_id": self.admin,
                "fecha_inicio": LATER,
            },
            "derivacion_incidencia": provider
            | {
                "origen_usuario_id": self.technician,
                "destino_usuario_id": self.second,
                "solicitada_por_usuario_id": self.technician,
            },
            "evento_incidencia": {"usuario_id": self.technician},
            "notificacion": {"usuario_id": self.technician},
            "evaluacion_incidencia": provider | {"usuario_id": self.sun.worker},
        }[table]
        return insert(
            self.connection, table, incidencia_id=incident, **values | changes
        )


@pytest.fixture
def world(connection):
    return World(connection)


@pytest.fixture
def incident(world):
    return world.sun.incident()


# --- Conversaciones ---


def test_each_client_user_has_at_most_one_conversation(connection, world):
    with rejected(connection, UNIQUE, "uq_conversacion_usuario_id"):
        world.sun.conversation(world.sun.worker)

    assert world.sun.conversation(world.sun.manager)


@pytest.mark.parametrize("who", ["admin", "technician"])
def test_support_staff_cannot_have_a_conversation(connection, world, who):
    user = getattr(world, who)
    key = "fk_conversacion_usuario_id_cliente_empresarial_id"

    # Ni indicando un cliente que no tienen ni dejándolo vacío.
    with rejected(connection, FOREIGN_KEY, key):
        world.sun.conversation(user)
    with rejected(connection, NOT_NULL, column="cliente_empresarial_id"):
        insert(
            connection, "conversacion", usuario_id=user, cliente_empresarial_id=None
        )


def test_a_conversation_belongs_to_the_client_of_its_user(connection, world):
    key = "fk_conversacion_usuario_id_cliente_empresarial_id"

    with rejected(connection, FOREIGN_KEY, key):
        world.moon.conversation(world.sun.manager)


# --- Incidencias: a quién pertenecen ---


def test_a_manager_can_report_for_a_worker(world):
    assert world.sun.incident(creado_por_usuario_id=world.sun.manager)


@pytest.mark.parametrize(
    ("column", "value", "key"),
    [
        # La conversación es de otra persona.
        ("conversacion_id", lambda w: w.sun.other_chat, "conversacion"),
        ("usuario_afectado_id", lambda w: w.sun.colleague, "conversacion"),
        ("conversacion_id", lambda w: w.moon.chat, "conversacion"),
        ("conversacion_id", lambda w: w.foreign.chat, "conversacion"),
        # De otro cliente o de otra proveedora.
        ("ruc_id", lambda w: w.moon.ruc, "ruc"),
        ("ruc_id", lambda w: w.foreign.ruc, "ruc"),
        ("creado_por_usuario_id", lambda w: w.moon.manager, "creado_por"),
        ("creado_por_usuario_id", lambda w: w.technician, "creado_por"),
        ("empresa_proveedora_id", lambda w: w.foreign_provider, "cliente"),
    ],
)
def test_an_incident_cannot_mix_people_or_companies(
    connection, world, column, value, key
):
    with rejected(connection, FOREIGN_KEY, f"fk_incidencia_{key}"):
        world.sun.incident(**{column: value(world)})


@pytest.mark.parametrize("who", ["technician", "admin"])
def test_support_staff_can_be_responsible(world, who):
    responsible = {"tecnico_responsable_id": getattr(world, who)}

    assert world.sun.incident(estado="EN_ATENCION", **responsible)


@pytest.mark.parametrize(
    "who", [lambda w: w.outsider, lambda w: w.sun.manager, lambda w: w.sun.worker]
)
def test_others_cannot_be_responsible(connection, world, who):
    with rejected(connection, FOREIGN_KEY, "fk_incidencia_tecnico_responsable"):
        world.sun.incident(estado="EN_ATENCION", tecnico_responsable_id=who(world))


# --- Incidencias: estados, plazos y suspensión ---

ATTENDED = {"estado": "EN_ATENCION"}
WAITING = ATTENDED | {"espera_respuesta": True, "fecha_limite_respuesta": LIMIT}
RESOLVED = {
    "estado": "RESUELTA",
    "fecha_resolucion": SOLVED,
    "fecha_limite_confirmacion": LIMIT,
}
CLOSED = {
    "estado": "CERRADA",
    "fecha_resolucion": SOLVED,
    "fecha_cierre": LATER,
    "motivo_cierre": "CONFIRMADA",
}
# Las 48 horas exactas desde SOLVED, y un segundo menos.
EXPIRED = CLOSED | {"fecha_cierre": LIMIT, "motivo_cierre": "FALTA_DE_CONFIRMACION"}
SUSPENDED = {"fecha_suspension": SOLVED}


def with_state(world, values, **changes):
    values = values | changes
    if values.get("estado", "ABIERTA") != "ABIERTA":
        values = {"tecnico_responsable_id": world.technician} | values
    return world.sun.incident(**values)


@pytest.mark.parametrize(
    "values",
    [
        {},
        ATTENDED,
        WAITING,
        RESOLVED,
        CLOSED,
        EXPIRED,
        # El cliente puede confirmar antes de que venza el plazo.
        CLOSED | {"fecha_cierre": TOO_SOON},
        # Con un plazo nuevo después de una suspensión.
        RESOLVED | {"fecha_limite_confirmacion": MUCH_LATER},
        SUSPENDED,
        ATTENDED | SUSPENDED,
        # Al suspender desaparece el plazo, pero se recuerda que lo había.
        WAITING | SUSPENDED | {"fecha_limite_respuesta": None},
        RESOLVED | SUSPENDED | {"fecha_limite_confirmacion": None},
        {"prioridad_actual": "CRITICA", "motivo_prioridad": "Nadie puede vender"},
        {"prioridad_sugerida_ia": "ALTA"},
    ],
)
def test_valid_incidents(world, values):
    assert with_state(world, values)


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"estado": "PENDIENTE"}, "estado_valido"),
        ({"titulo": "  "}, "titulo_no_vacio"),
        ({"prioridad_actual": "URGENTE", "motivo_prioridad": "x"}, "prioridad_actual"),
        ({"prioridad_sugerida_ia": "URGENTE"}, "prioridad_sugerida_ia"),
        ({"prioridad_actual": "ALTA"}, "prioridad_justificada"),
        ({"motivo_prioridad": "Sin prioridad"}, "prioridad_justificada"),
        (
            {"prioridad_actual": "ALTA", "motivo_prioridad": " "},
            "motivo_prioridad_no_vacio",
        ),
        (ATTENDED | {"tecnico_responsable_id": None}, "responsable"),
        (RESOLVED | {"tecnico_responsable_id": None}, "responsable"),
        (CLOSED | {"tecnico_responsable_id": None}, "responsable"),
        (RESOLVED | {"fecha_limite_confirmacion": None}, "plazo_confirmacion"),
        (ATTENDED | {"fecha_limite_confirmacion": LIMIT}, "plazo_confirmacion"),
        (CLOSED | {"fecha_limite_confirmacion": LIMIT}, "plazo_confirmacion"),
        (RESOLVED | {"fecha_limite_confirmacion": TOO_SOON}, "plazo_minimo"),
        (EXPIRED | {"fecha_cierre": TOO_SOON}, "plazo_minimo"),
        (ATTENDED | {"fecha_resolucion": SOLVED}, "resolucion"),
        (CLOSED | {"fecha_resolucion": None}, "resolucion"),
        (RESOLVED | {"fecha_resolucion": "2025-12-31T00:00Z"}, "fechas"),
        (CLOSED | {"fecha_cierre": None}, "cierre"),
        (CLOSED | {"motivo_cierre": None}, "cierre"),
        (ATTENDED | {"motivo_cierre": "CONFIRMADA"}, "cierre"),
        (CLOSED | {"motivo_cierre": "OTRO"}, "motivo_cierre_valido"),
        (CLOSED | {"fecha_cierre": CREATED}, "fechas"),
        (WAITING | {"fecha_limite_respuesta": None}, "plazo_respuesta"),
        (ATTENDED | {"fecha_limite_respuesta": LIMIT}, "plazo_respuesta"),
        ({"espera_respuesta": True, "fecha_limite_respuesta": LIMIT}, "espera"),
        (CLOSED | SUSPENDED, "suspension"),
        (WAITING | SUSPENDED, "plazo_respuesta"),
        (RESOLVED | SUSPENDED, "plazo_confirmacion"),
    ],
)
def test_inconsistent_incidents(connection, world, values, constraint):
    names = {
        "prioridad_actual": "prioridad_actual_valido",
        "prioridad_sugerida_ia": "prioridad_sugerida_ia_valido",
        "espera": "espera_respuesta",
    }
    name = f"ck_incidencia_{names.get(constraint, constraint)}"
    with rejected(connection, CHECK, name):
        with_state(world, values)


def test_an_open_incident_has_no_responsible(connection, world):
    with rejected(connection, CHECK, "ck_incidencia_responsable"):
        world.sun.incident(tecnico_responsable_id=world.technician)


# --- Mensajes ---


def test_messages_with_and_without_incident(world, incident):
    assert world.add("mensaje", incident)
    assert world.add("mensaje", None)
    automatic = {"remitente_usuario_id": None, "identificador_envio": None}
    assert world.add("mensaje", incident, tipo="SISTEMA", **automatic)


def test_a_message_belongs_to_the_conversation_of_its_incident(
    connection, world, incident
):
    for chat in (world.sun.other_chat, world.moon.chat, world.foreign.chat):
        with rejected(connection, FOREIGN_KEY, "fk_mensaje_incidencia"):
            world.add("mensaje", incident, conversacion_id=chat)


def test_a_message_sent_twice_is_not_duplicated(connection, world, incident):
    sent = {"identificador_envio": str(uuid4())}
    world.add("mensaje", incident, **sent)

    with rejected(
        connection, UNIQUE, "uq_mensaje_remitente_usuario_id_identificador_envio"
    ):
        world.add("mensaje", incident, **sent)
    # Otra persona podría coincidir por azar: no debe perder su mensaje.
    assert world.add(
        "mensaje", incident, remitente_usuario_id=world.sun.manager, **sent
    )


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"remitente_usuario_id": None}, "remitente"),
        ({"identificador_envio": None}, "remitente"),
        ({"tipo": "SISTEMA"}, "remitente"),
        ({"tipo": "GEMINI"}, "tipo_valido"),
        ({"contenido": " "}, "contenido_no_vacio"),
    ],
)
def test_invalid_messages(connection, world, incident, values, constraint):
    if values.get("tipo") == "GEMINI":
        values = values | {"remitente_usuario_id": None, "identificador_envio": None}
    with rejected(connection, CHECK, f"ck_mensaje_{constraint}"):
        world.add("mensaje", incident, **values)


def test_a_message_has_a_maximum_length(connection, world, incident):
    assert world.add("mensaje", incident, contenido="ñ" * 5000)
    with rejected(connection, TOO_LONG):
        world.add("mensaje", incident, contenido="ñ" * 5001)


# --- Solicitudes de atención ---


def test_only_one_request_can_be_pending(connection, world, incident):
    first = world.add("solicitud_atencion", incident)
    with rejected(connection, UNIQUE, "uq_solicitud_atencion_pendiente"):
        world.add("solicitud_atencion", incident)

    connection.execute(
        text(
            "UPDATE solicitud_atencion SET estado = 'ATENDIDA',"
            " fecha_atencion = clock_timestamp(), atendida_por_usuario_id = :user"
            " WHERE id = :id"
        ),
        {"user": world.technician, "id": first},
    )
    assert world.add("solicitud_atencion", incident)
    # Las de otra incidencia no cuentan.
    assert world.add("solicitud_atencion", world.sun.incident())


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"origen": "OTRO"}, "origen_valido"),
        ({"estado": "CANCELADA"}, "estado_valido"),
        ({"solicitada_por_usuario_id": None}, "solicitante"),
        ({"origen": "DEVOLUCION"}, "solicitante"),
        ({"estado": "ATENDIDA"}, "atencion"),
        ({"fecha_atencion": LATER}, "atencion"),
    ],
)
def test_invalid_requests(connection, world, incident, values, constraint):
    with rejected(connection, CHECK, f"ck_solicitud_atencion_{constraint}"):
        world.add("solicitud_atencion", incident, **values)


def test_the_system_can_return_an_incident_to_the_tray(world, incident):
    returned = {"origen": "DEVOLUCION", "solicitada_por_usuario_id": None}

    assert world.add("solicitud_atencion", incident, **returned)


# --- Asignaciones ---

RESERVED = {"estado": "PENDIENTE", "origen": "ADMINISTRADOR", "fecha_inicio": None}
FINISHED = {"estado": "FINALIZADA", "fecha_fin": LATER, "motivo_fin": "CIERRE"}
DECLINED = RESERVED | {"estado": "RECHAZADA", "fecha_fin": LATER}


@pytest.mark.parametrize("first", [{}, RESERVED], ids=["vigente", "reservada"])
@pytest.mark.parametrize("second", [{}, RESERVED], ids=["vigente", "reservada"])
def test_an_incident_has_one_responsible_or_one_reservation(
    connection, world, incident, first, second
):
    dates = {"fecha_creacion": SOLVED}
    world.add("asignacion_incidencia", incident, **dates | first)

    with rejected(connection, UNIQUE, "uq_asignacion_incidencia_abierta"):
        world.add(
            "asignacion_incidencia",
            incident,
            **dates | {"tecnico_usuario_id": world.second} | second,
        )


def test_the_history_keeps_every_assignment(world, incident):
    dates = {"fecha_creacion": SOLVED}
    for past in (FINISHED, FINISHED, DECLINED, DECLINED | {"estado": "CANCELADA"}):
        assert world.add("asignacion_incidencia", incident, **dates | past)
    assert world.add("asignacion_incidencia", incident, **dates)


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"estado": "OTRO"}, "estado_valido"),
        ({"origen": "OTRO"}, "origen_valido"),
        (FINISHED | {"motivo_fin": "OTRO"}, "motivo_fin_valido"),
        *(
            (values | {"origen": "BANDEJA"}, "reserva")
            for values in (RESERVED, DECLINED, DECLINED | {"estado": "CANCELADA"})
        ),
        (RESERVED | {"asignada_por_usuario_id": None}, "autor"),
        ({"origen": "ADMINISTRADOR", "asignada_por_usuario_id": None}, "autor"),
        ({"fecha_inicio": None}, "inicio"),
        (RESERVED | {"fecha_inicio": LATER}, "inicio"),
        ({"fecha_fin": LATER}, "fin"),
        (FINISHED | {"fecha_fin": None}, "fin"),
        (FINISHED | {"motivo_fin": None}, "fin"),
        (DECLINED | {"motivo_fin": "CIERRE"}, "fin"),
        ({"fecha_inicio": CREATED}, "fechas"),
        (FINISHED | {"fecha_fin": LIMIT}, "fechas"),
    ],
)
def test_invalid_assignments(connection, world, incident, values, constraint):
    if constraint == "estado_valido":
        # Sin fechas, que dependen del estado.
        values = values | {"fecha_inicio": None, "fecha_fin": LATER}
    with rejected(connection, CHECK, f"ck_asignacion_incidencia_{constraint}"):
        world.add(
            "asignacion_incidencia", incident, **{"fecha_creacion": SOLVED} | values
        )


@pytest.mark.parametrize(
    "who", [lambda w: w.outsider, lambda w: w.sun.manager, lambda w: w.sun.worker]
)
def test_only_staff_of_the_provider_can_assign(connection, world, incident, who):
    with rejected(connection, FOREIGN_KEY, "fk_asignacion_incidencia_asignada_por"):
        world.add(
            "asignacion_incidencia",
            incident,
            **RESERVED | {"asignada_por_usuario_id": who(world)},
        )


def test_an_assignment_caused_by_the_client_has_no_author(world, incident):
    reopened = {"origen": "REAPERTURA", "asignada_por_usuario_id": None}
    assert world.add(
        "asignacion_incidencia", incident, **{"fecha_creacion": SOLVED} | reopened
    )


# --- Derivaciones ---


def test_only_one_transfer_can_be_pending(connection, world, incident):
    first = world.add("derivacion_incidencia", incident)
    with rejected(connection, UNIQUE, "uq_derivacion_incidencia_pendiente"):
        world.add("derivacion_incidencia", incident, destino_usuario_id=world.admin)

    connection.execute(
        text(
            "UPDATE derivacion_incidencia SET estado = 'RECHAZADA',"
            " fecha_respuesta = clock_timestamp() WHERE id = :id"
        ),
        {"id": first},
    )
    assert world.add("derivacion_incidencia", incident)


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"estado": "VENCIDA", "fecha_respuesta": LATER}, "estado_valido"),
        ({"estado": "ACEPTADA"}, "respuesta"),
        ({"fecha_respuesta": LATER}, "respuesta"),
        ({"motivo": " "}, "motivo_no_vacio"),
    ],
)
def test_invalid_transfers(connection, world, incident, values, constraint):
    with rejected(connection, CHECK, f"ck_derivacion_incidencia_{constraint}"):
        world.add(
            "derivacion_incidencia", incident, **{"fecha_creacion": SOLVED} | values
        )


def test_nobody_transfers_an_incident_to_themselves(connection, world, incident):
    with rejected(connection, CHECK, "ck_derivacion_incidencia_personas"):
        world.add(
            "derivacion_incidencia", incident, destino_usuario_id=world.technician
        )


# --- Historial y notificaciones ---


@pytest.mark.parametrize("detail", ["[]", '"texto"', "null"])
def test_event_detail_must_be_an_object(connection, world, incident, detail):
    with rejected(connection, CHECK, "ck_evento_incidencia_detalle_objeto"):
        world.add("evento_incidencia", incident, detalle=detail)


def test_events_accept_a_detail_and_no_author(world, incident):
    detail = json.dumps({"anterior": None, "nuevo": "ALTA"})

    assert world.add("evento_incidencia", incident, usuario_id=None, detalle=detail)


def test_a_notification_can_be_about_a_ruc_or_an_incident(world, incident):
    assert world.add("notificacion", incident)
    assert world.add("notificacion", None, ruc_id=world.sun.ruc)


@pytest.mark.parametrize("table", ["evento_incidencia", "notificacion"])
def test_the_type_is_required(connection, world, incident, table):
    with rejected(connection, CHECK, f"ck_{table}_tipo_no_vacio"):
        world.add(table, incident, tipo="")


def test_a_notification_is_not_read_before_being_created(connection, world, incident):
    with rejected(connection, CHECK, "ck_notificacion_fechas"):
        world.add("notificacion", incident, fecha_lectura=CREATED)


# --- Evaluaciones ---


@pytest.mark.parametrize("stars", [1, 5])
def test_an_incident_is_evaluated_once(connection, world, incident, stars):
    assert world.add("evaluacion_incidencia", incident, calificacion=stars)

    with rejected(connection, UNIQUE, "uq_evaluacion_incidencia_incidencia_id"):
        world.add("evaluacion_incidencia", incident)


@pytest.mark.parametrize("stars", [0, 6, -1])
def test_stars_go_from_one_to_five(connection, world, incident, stars):
    with rejected(connection, CHECK, "ck_evaluacion_incidencia_calificacion"):
        world.add("evaluacion_incidencia", incident, calificacion=stars)


def test_an_evaluation_needs_stars(connection, world, incident):
    with rejected(connection, NOT_NULL, column="calificacion"):
        world.add("evaluacion_incidencia", incident, calificacion=None)


def test_each_participant_is_linked_once(connection, world, incident):
    link = {
        "evaluacion_incidencia_id": world.add("evaluacion_incidencia", incident),
        "empresa_proveedora_id": world.provider,
    }
    for user in (world.technician, world.second):
        assert insert(
            connection, "evaluacion_tecnico", tecnico_usuario_id=user, **link
        )

    with rejected(connection, UNIQUE, "uq_evaluacion_tecnico_participante"):
        insert(
            connection, "evaluacion_tecnico", tecnico_usuario_id=world.second, **link
        )
    for user in (world.outsider, world.sun.worker):
        with rejected(connection, FOREIGN_KEY, "fk_evaluacion_tecnico_tecnico"):
            insert(connection, "evaluacion_tecnico", tecnico_usuario_id=user, **link)
    with rejected(connection, FOREIGN_KEY, "fk_evaluacion_tecnico_evaluacion"):
        insert(
            connection,
            "evaluacion_tecnico",
            tecnico_usuario_id=world.outsider,
            **link | {"empresa_proveedora_id": world.foreign_provider},
        )


# --- Aislamiento de las tablas que dependen de una incidencia ---


@pytest.mark.parametrize(
    ("table", "column", "key"),
    [
        ("solicitud_atencion", "atendida_por_usuario_id", "atendida_por"),
        ("asignacion_incidencia", "tecnico_usuario_id", "tecnico"),
        ("derivacion_incidencia", "origen_usuario_id", "origen"),
        ("derivacion_incidencia", "destino_usuario_id", "destino"),
        ("derivacion_incidencia", "solicitada_por_usuario_id", "solicitada_por"),
    ],
)
def test_only_staff_of_the_same_provider_takes_part(
    connection, world, incident, table, column, key
):
    extra = {}
    if table == "solicitud_atencion":
        extra = {"estado": "ATENDIDA", "fecha_atencion": "2999-01-01T00:00Z"}
    elif table == "asignacion_incidencia":
        extra = {"fecha_creacion": SOLVED}

    for user in (world.outsider, world.sun.manager, world.sun.worker):
        with rejected(connection, FOREIGN_KEY, f"fk_{table}_{key}"):
            world.add(table, incident, **extra, **{column: user})
    assert world.add(table, incident, **extra, **{column: world.admin})


@pytest.mark.parametrize(
    "table",
    [
        "solicitud_atencion",
        "asignacion_incidencia",
        "derivacion_incidencia",
        "evaluacion_incidencia",
    ],
)
def test_the_provider_of_the_row_is_that_of_the_incident(
    connection, world, incident, table
):
    changes = {"empresa_proveedora_id": world.foreign_provider}
    if table == "asignacion_incidencia":
        changes |= {
            "tecnico_usuario_id": world.outsider,
            "asignada_por_usuario_id": world.outsider,
            "fecha_creacion": SOLVED,
        }
    if table == "derivacion_incidencia":
        other = world.staff("TECNICO", world.foreign_provider)
        changes |= {
            "origen_usuario_id": world.outsider,
            "destino_usuario_id": other,
            "solicitada_por_usuario_id": other,
        }
    with rejected(connection, FOREIGN_KEY, f"fk_{table}_incidencia"):
        world.add(table, incident, **changes)


# --- Lo que no se puede modificar ni borrar ---


def fill(world):
    """Una fila en cada tabla protegida."""
    incident = world.sun.incident()
    dates = {"asignacion_incidencia": {"fecha_creacion": SOLVED}}
    ids = {
        table: world.add(table, incident, **dates.get(table, {}))
        for table in [*APPEND_ONLY[:3], *KEPT[2:]]
    }
    ids["evaluacion_tecnico"] = insert(
        world.connection,
        "evaluacion_tecnico",
        evaluacion_incidencia_id=ids["evaluacion_incidencia"],
        empresa_proveedora_id=world.provider,
        tecnico_usuario_id=world.technician,
    )
    return ids


CHANGES = {
    "mensaje": ["contenido = 'Otro'", "fecha_creacion = now()", "incidencia_id = NULL"],
    "evento_incidencia": ["tipo = 'OTRO'", "detalle = '{}'", "usuario_id = NULL"],
    "evaluacion_incidencia": [
        "calificacion = 1",
        "usuario_id = usuario_id",
        # PostgreSQL lo admite en una columna de identidad: daría otro número.
        "id = DEFAULT",
    ],
    "evaluacion_tecnico": ["tecnico_usuario_id = tecnico_usuario_id"],
}


@pytest.mark.parametrize("table", APPEND_ONLY)
def test_protected_rows_cannot_be_modified(connection, world, table):
    fill(world)
    query = text(f"SELECT * FROM {table}")
    before = connection.execute(query).all()

    for change in CHANGES[table]:
        with rejected(connection, NO_PERMISSION):
            connection.execute(text(f"UPDATE {table} SET {change}"))
    with rejected(connection, NO_PERMISSION):
        connection.execute(
            text(
                f"MERGE INTO {table} t USING empresa_proveedora p ON true"
                " WHEN MATCHED THEN DELETE"
            )
        )
    assert before and connection.execute(query).all() == before


def test_the_editable_column_of_an_evaluation_cannot_change(connection, world):
    """Ni antes de anotar a los participantes.

    PostgreSQL comprueba primero si alguno la usa, algo que exige un permiso que la
    aplicación no tiene. Además, la ata la clave de la incidencia.
    """
    evaluation = world.add("evaluacion_incidencia", world.sun.incident())
    query = text(
        "UPDATE evaluacion_incidencia SET empresa_proveedora_id = :provider"
        " WHERE id = :id"
    )
    values = {"provider": world.foreign_provider, "id": evaluation}
    with rejected(connection, NO_PERMISSION):
        connection.execute(query, values)


@pytest.mark.parametrize("table", [*APPEND_ONLY, *KEPT])
def test_nothing_of_an_incident_can_be_deleted(connection, world, table):
    fill(world)

    for statement in (f"DELETE FROM {table}", f"TRUNCATE {table} CASCADE"):
        with rejected(connection, NO_PERMISSION):
            connection.execute(text(statement))
    assert connection.scalar(text(f"SELECT count(*) FROM {table}")) > 0


PRIVILEGES = text(
    "SELECT p FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE',"
    " 'TRUNCATE']) p WHERE has_table_privilege(:table, p)"
)
EDITABLE_COLUMNS = text(
    "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(:table)"
    " AND attnum > 0 AND has_column_privilege(attrelid, attnum, 'UPDATE')"
)


def test_privileges_survive_cleaning_the_database(migrated_engine):
    def privileges():
        with migrated_engine.connect() as connection:
            return {
                table: (
                    set(connection.scalars(PRIVILEGES, {"table": table})),
                    set(connection.scalars(EDITABLE_COLUMNS, {"table": table})),
                )
                for table in APPEND_ONLY
            } | {
                table: set(connection.scalars(PRIVILEGES, {"table": table}))
                for table in KEPT
            }

    read_and_add = {"SELECT", "INSERT"}
    expected = {table: (read_and_add, set()) for table in APPEND_ONLY}
    # Hace falta en una columna para que otra tabla pueda apuntar a esta. No
    # puede cambiar: es la proveedora de la incidencia.
    expected["evaluacion_incidencia"] = (read_and_add, {"empresa_proveedora_id"})
    expected |= {table: read_and_add | {"UPDATE"} for table in KEPT}

    assert privileges() == expected
    delete_all_rows(migrated_engine)
    assert privileges() == expected
