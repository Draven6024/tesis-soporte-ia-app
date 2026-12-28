"""Qué debe cambiar con cada operación de atención de una incidencia, y nada más."""

from datetime import timedelta

from access_matrix import ADMIN, TECNICO
from api_tools import update
from incident_tools import offer, row
from integrity_tools import insert

ACTIONS = {
    "accept",
    "attention-request",
    "assignment",
    "cancel",
    "reject",
    "transfer",
    "interventions",
    "priority",
    "resolve",
    "confirm",
    "continue",
    "reopen",
}

# Lo que debe quedar vacío cuando no está resuelta ni cerrada.
NOT_SOLVED = dict.fromkeys(
    ("fecha_resolucion", "fecha_limite_confirmacion", "fecha_cierre", "motivo_cierre")
)


def applies(path):
    return path.startswith("/incidents/{id}/") and path.split("/")[-1] in ACTIONS


def _step(path):
    return path.removeprefix("/incidents/{id}/")


def _technicians(world, actor):
    """El que actúa, o el principal de la proveedora, y otro."""
    provider = world.providers[actor.provider]
    return provider.actors[TECNICO], provider.accounts[TECNICO]


def _settle(db, id, *, responsible):
    """Termina todo lo pendiente y la deja en atención o, sin responsable, abierta."""
    for query in (
        "UPDATE solicitud_atencion SET estado = 'ATENDIDA',"
        " atendida_por_usuario_id = (SELECT min(id) FROM usuario u WHERE"
        " u.empresa_proveedora_id = solicitud_atencion.empresa_proveedora_id),"
        " fecha_atencion = clock_timestamp()"
        " WHERE incidencia_id = :id AND estado = 'PENDIENTE'",
        "UPDATE asignacion_incidencia SET estado = 'FINALIZADA', motivo_fin = 'CIERRE',"
        " fecha_fin = clock_timestamp() WHERE incidencia_id = :id AND estado = 'VIGENTE'",
        "UPDATE asignacion_incidencia SET estado = 'CANCELADA',"
        " fecha_fin = clock_timestamp()"
        " WHERE incidencia_id = :id AND estado = 'PENDIENTE'",
        "UPDATE derivacion_incidencia SET estado = 'CANCELADA',"
        " fecha_respuesta = clock_timestamp()"
        " WHERE incidencia_id = :id AND estado = 'PENDIENTE'",
    ):
        update(db, query, id=id)
    update(
        db,
        "UPDATE incidencia SET tecnico_responsable_id = CAST(:t AS bigint),"
        " estado = CASE WHEN CAST(:t AS bigint) IS NULL THEN 'ABIERTA'"
        " ELSE 'EN_ATENCION' END, espera_respuesta = false,"
        " fecha_limite_respuesta = NULL, fecha_resolucion = NULL,"
        " fecha_limite_confirmacion = NULL, fecha_cierre = NULL, motivo_cierre = NULL"
        " WHERE id = :id",
        t=responsible,
        id=id,
    )
    if responsible is not None:
        update(
            db,
            "INSERT INTO asignacion_incidencia (incidencia_id, empresa_proveedora_id,"
            " tecnico_usuario_id, origen, estado, fecha_creacion, fecha_inicio)"
            " SELECT :id, empresa_proveedora_id, id, 'BANDEJA', 'VIGENTE', now(), now()"
            " FROM usuario WHERE id = :t",
            t=responsible,
            id=id,
        )


def _add(db, table, **values):
    db.rollback()
    insert(db.connection(), table, **values)
    db.commit()


def prepare(world, db, actor, path, id):
    """El estado en que esa operación tiene efecto."""
    step = _step(path)
    technician, other = _technicians(world, actor)
    provider = world.providers[actor.provider]
    common = {"incidencia_id": id, "empresa_proveedora_id": provider.id}
    waiting = step in ("accept", "attention-request") or step.startswith("assignment")
    received = step in ("transfer/accept", "transfer/reject")
    responsible = other if received else technician
    _settle(db, id, responsible=None if waiting else responsible)
    if waiting and step != "attention-request":
        _add(db, "solicitud_atencion", origen="DEVOLUCION", **common)
    if step in ("assignment/cancel", "assignment/reject"):
        _add(
            db,
            "asignacion_incidencia",
            tecnico_usuario_id=technician,
            asignada_por_usuario_id=provider.actors[ADMIN],
            **{"origen": "ADMINISTRADOR", "estado": "PENDIENTE"},
            **common,
        )
    if step in ("confirm", "continue"):
        update(
            db,
            "UPDATE incidencia SET estado = 'RESUELTA', fecha_resolucion = now(),"
            " fecha_limite_confirmacion = now() + interval '48 hours' WHERE id = :id",
            id=id,
        )
    if step == "reopen":
        close_unconfirmed(db, id)
    if step.startswith("transfer/"):
        _add(
            db,
            "derivacion_incidencia",
            origen_usuario_id=responsible,
            destino_usuario_id=technician if received else other,
            solicitada_por_usuario_id=provider.actors[ADMIN],
            **common,
        )


def answer_for(db, path, id):
    """El cuerpo de la petición, si responde a una reserva o a una derivación."""
    step = _step(path)
    if step in ("confirm", "continue"):
        solved = row(db, "incidencia", id).fecha_resolucion.isoformat()
        return {"fecha_resolucion": solved} | (
            {"calificacion": 4} if step == "confirm" else {}
        )
    if step == "reopen":
        return {"fecha_cierre": row(db, "incidencia", id).fecha_cierre.isoformat()}
    return offer(db, id, step) if "/" in step else None


def close_unconfirmed(db, id):
    """Cerrada hace una hora, porque nadie confirmó en 48."""
    update(
        db,
        "UPDATE incidencia SET estado = 'CERRADA',"
        " motivo_cierre = 'FALTA_DE_CONFIRMACION',"
        " fecha_creacion = LEAST(fecha_creacion, now() - interval '49 hours'),"
        " fecha_resolucion = now() - interval '49 hours',"
        " fecha_cierre = now() - interval '1 hour' WHERE id = :id",
        id=id,
    )
    update(
        db,
        "UPDATE asignacion_incidencia SET estado = 'FINALIZADA', motivo_fin = 'CIERRE',"
        " fecha_fin = clock_timestamp() WHERE incidencia_id = :id AND estado = 'VIGENTE'",
        id=id,
    )


def restore(world, db, actor, id):
    """Como en el escenario: la atiende el técnico que actúa."""
    _settle(db, id, responsible=_technicians(world, actor)[0])


def check(world, actor, path, id, body, before, after, changed, edited):
    """Tablas, columnas, historial y avisos exactos."""
    step, me = _step(path), world.id_of(actor)
    provider = world.providers[actor.provider]
    technician, other = _technicians(world, actor)
    admin = provider.actors[ADMIN]
    changed = dict(changed)

    def team(*roles):
        return {
            row.id
            for row in after["usuario"].values()
            if row.empresa_proveedora_id == provider.id
            and row.rol in roles
            and row.estado
        }

    def edit(table, row):
        return edited(before[table][row], after[table][row])

    incident = after["incidencia"][id]
    people = {incident.usuario_afectado_id, incident.creado_por_usuario_id}
    in_tray, everyone = "INCIDENCIA_EN_BANDEJA", team(ADMIN, TECNICO)
    # Operación: lo que se anota, lo que cambia en la incidencia y a quién se avisa.
    event, columns, notices = {
        "accept": (
            "ATENCION_ACEPTADA",
            {"estado": "EN_ATENCION", "tecnico_responsable_id": me},
            {("INCIDENCIA_ATENDIDA", p) for p in people},
        ),
        "attention-request": (
            "ATENCION_SOLICITADA",
            {},
            {(in_tray, p) for p in everyone},
        ),
        "assignment": (
            "ASIGNACION_RESERVADA",
            {},
            {("ASIGNACION_PENDIENTE", technician)},
        ),
        "assignment/cancel": (
            "ASIGNACION_CANCELADA",
            {},
            {("ASIGNACION_CANCELADA", technician)}
            | {(in_tray, p) for p in everyone},
        ),
        "assignment/reject": (
            "ASIGNACION_RECHAZADA",
            {},
            {("ASIGNACION_RECHAZADA", p) for p in team(ADMIN)}
            | {(in_tray, p) for p in everyone},
        ),
        "transfer": ("DERIVACION_SOLICITADA", {}, {("DERIVACION_PENDIENTE", other)}),
        "transfer/accept": (
            "DERIVACION_ACEPTADA",
            {"tecnico_responsable_id": me},
            {("DERIVACION_ACEPTADA", p) for p in (other, admin)},
        ),
        "transfer/reject": (
            "DERIVACION_RECHAZADA",
            {},
            {("DERIVACION_RECHAZADA", p) for p in (other, admin)},
        ),
        "transfer/cancel": (
            "DERIVACION_CANCELADA",
            {},
            {("DERIVACION_CANCELADA", p) for p in {technician, other} - {me}},
        ),
        "interventions": ("INTERVENCION", {}, set()),
        "priority": (
            "PRIORIDAD_CAMBIADA",
            {"prioridad_actual": "ALTA", "motivo_prioridad": body and body.get("motivo")},
            set(),
        ),
        "resolve": (
            "RESUELTA",
            {
                "estado": "RESUELTA",
                "fecha_resolucion": incident.fecha_resolucion,
                "fecha_limite_confirmacion": incident.fecha_resolucion
                and incident.fecha_resolucion + timedelta(hours=48),
            },
            {("INCIDENCIA_RESUELTA", p) for p in people},
        ),
        "confirm": (
            "CONFIRMADA",
            {
                "estado": "CERRADA",
                "motivo_cierre": "CONFIRMADA",
                "fecha_cierre": incident.fecha_cierre,
                "fecha_limite_confirmacion": None,
            },
            {("INCIDENCIA_CONFIRMADA", technician)},
        ),
        "continue": (
            "PROBLEMA_CONTINUA",
            {"estado": "EN_ATENCION"} | NOT_SOLVED,
            {("PROBLEMA_CONTINUA", technician)},
        ),
        "reopen": (
            "REABIERTA",
            {
                "estado": "EN_ATENCION",
                "espera_respuesta": True,
                "fecha_limite_respuesta": incident.fecha_limite_respuesta,
            }
            | NOT_SOLVED,
            {("INCIDENCIA_REABIERTA", technician)},
        ),
    }[step]

    (row,) = changed.pop("evento_incidencia")
    note = after["evento_incidencia"][row]
    assert (note.incidencia_id, note.usuario_id, note.tipo) == (id, me, event)
    if columns:
        assert changed.pop("incidencia") == {id}
        new = edit("incidencia", id)
        assert new.items() <= columns.items() and new
    told = [after["notificacion"][n] for n in changed.pop("notificacion", ())]
    assert {(n.tipo, n.usuario_id) for n in told} == notices
    assert len(told) == len(notices)
    assert all(n.incidencia_id == id and n.fecha_lectura is None for n in told)

    if step in ("accept", "transfer/accept"):
        # El saludo, y nada más, llega al cliente.
        (row,) = changed.pop("mensaje")
        message = after["mensaje"][row]
        assert (message.incidencia_id, message.tipo) == (id, "SISTEMA")
        assert after["usuario"][me].nombres in message.contenido
        assert changed.pop("conversacion") == {incident.conversacion_id}
        assert set(edit("conversacion", incident.conversacion_id)) == {
            "fecha_actualizacion"
        }
    if step in ("accept", "attention-request"):
        (row,) = changed.pop("solicitud_atencion")
        request = after["solicitud_atencion"][row]
        expected = (
            ("ATENDIDA", me) if step == "accept" else ("PENDIENTE", None)
        )
        assert (request.estado, request.atendida_por_usuario_id) == expected
    if step in ("accept", "transfer/accept") or step.startswith("assignment"):
        rows = changed.pop("asignacion_incidencia")
        states = sorted(
            (a.estado, a.tecnico_usuario_id)
            for a in (after["asignacion_incidencia"][r] for r in rows)
        )
        assert states == {
            "accept": [("VIGENTE", me)],
            "transfer/accept": [("FINALIZADA", other), ("VIGENTE", me)],
            "assignment": [("PENDIENTE", technician)],
            "assignment/cancel": [("CANCELADA", technician)],
            "assignment/reject": [("RECHAZADA", technician)],
        }[step]
    if step == "reopen":
        # La anterior terminó al cerrarse: es una nueva, con el mismo técnico.
        (row,) = changed.pop("asignacion_incidencia")
        new = after["asignacion_incidencia"][row]
        assert row not in before["asignacion_incidencia"]
        assert (new.estado, new.origen, new.tecnico_usuario_id) == (
            "VIGENTE",
            "REAPERTURA",
            technician,
        )
    if step == "confirm":
        (row,) = changed.pop("asignacion_incidencia")
        assert edit("asignacion_incidencia", row) == {
            "estado": "FINALIZADA",
            "motivo_fin": "CIERRE",
            "fecha_fin": incident.fecha_cierre,
        }
        (row,) = changed.pop("evaluacion_incidencia")
        rating = after["evaluacion_incidencia"][row]
        assert (rating.incidencia_id, rating.usuario_id, rating.calificacion) == (
            id,
            me,
            body["calificacion"],
        )
        # Quienes escribieron o intervinieron en esa incidencia, si los hay.
        for row in changed.pop("evaluacion_tecnico", ()):
            person = after["evaluacion_tecnico"][row]
            assert person.evaluacion_incidencia_id == rating.id
            assert person.tecnico_usuario_id in everyone
    if step.startswith("transfer"):
        (row,) = changed.pop("derivacion_incidencia")
        transfer = after["derivacion_incidencia"][row]
        assert transfer.incidencia_id == id
        assert transfer.estado == {
            "transfer": "PENDIENTE",
            "transfer/accept": "ACEPTADA",
            "transfer/reject": "RECHAZADA",
            "transfer/cancel": "CANCELADA",
        }[step]
    assert changed == {}, (step, changed)
