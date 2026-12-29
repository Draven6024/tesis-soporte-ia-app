"""Herramientas para probar conversaciones e incidencias por HTTP. Datos ficticios."""

from collections import Counter
from uuid import uuid4

from integrity_tools import insert
from sqlalchemy import text

from app.models import Rol

PROBLEM = "La impresora de la caja no imprime."

# Cada operación que modifica conversaciones, incidencias o avisos, y quién la hace en
# test_waiting_incidents.py.
CASE_WRITES = {
    ("POST", "/conversations/{id}/messages"): Rol.JEFE_MYPE,
    ("POST", "/incidents"): Rol.JEFE_MYPE,
    ("PATCH", "/incidents/{id}"): Rol.TECNICO,
    ("POST", "/incidents/{id}/messages"): Rol.TECNICO,
    ("POST", "/incidents/{id}/accept"): Rol.TECNICO,
    ("POST", "/incidents/{id}/attention-request"): Rol.JEFE_MYPE,
    ("POST", "/incidents/{id}/assignment"): Rol.ADMINISTRADOR_SOPORTE,
    ("POST", "/incidents/{id}/assignment/cancel"): Rol.ADMINISTRADOR_SOPORTE,
    ("POST", "/incidents/{id}/assignment/reject"): Rol.TECNICO,
    ("POST", "/incidents/{id}/transfer"): Rol.ADMINISTRADOR_SOPORTE,
    ("POST", "/incidents/{id}/transfer/accept"): Rol.TECNICO,
    ("POST", "/incidents/{id}/transfer/reject"): Rol.TECNICO,
    ("POST", "/incidents/{id}/transfer/cancel"): Rol.ADMINISTRADOR_SOPORTE,
    ("POST", "/incidents/{id}/interventions"): Rol.TECNICO,
    ("PUT", "/incidents/{id}/priority"): Rol.TECNICO,
    ("POST", "/incidents/{id}/resolve"): Rol.TECNICO,
    ("POST", "/incidents/{id}/confirm"): Rol.JEFE_MYPE,
    ("POST", "/incidents/{id}/continue"): Rol.JEFE_MYPE,
    ("POST", "/incidents/{id}/reopen"): Rol.JEFE_MYPE,
    ("POST", "/notifications/read"): Rol.ADMINISTRADOR_SOPORTE,
    ("POST", "/notifications/{id}/read"): Rol.ADMINISTRADOR_SOPORTE,
}


def envelope(**values):
    """Una petición con su identificador de envío, que nunca se repite."""
    return {"identificador_envio": str(uuid4())} | values


def report(device, ruc_id, **changes):
    body = envelope(ruc_id=ruc_id, descripcion=PROBLEM) | changes
    return device.call("POST", "/incidents", body)


def reported(device, ruc_id, **changes):
    """Reporta un problema nuevo y devuelve su número."""
    answer = report(device, ruc_id, confirma_nueva=True, **changes)
    assert answer.status_code == 201, answer.text
    return answer.json()["id"]


def say(device, incident_id, contenido="Ya la reinicié.", **changes):
    body = envelope(contenido=contenido) | changes
    return device.call("POST", f"/incidents/{incident_id}/messages", body)


def conversation_of(db, user_id):
    db.rollback()
    query = text("SELECT id FROM conversacion WHERE usuario_id = :id")
    return db.scalar(query, {"id": user_id})


def row(db, table, id):
    db.rollback()
    return db.execute(text(f"SELECT * FROM {table} WHERE id = :id"), {"id": id}).one()


def rows(db, table, **filters):
    """Las filas que coinciden, en orden."""
    db.rollback()
    condition = " AND ".join(f"{name} = :{name}" for name in filters) or "true"
    query = text(f"SELECT * FROM {table} WHERE {condition} ORDER BY id")
    return db.execute(query, filters).all()


def check_finished(db, assignment, motivo, when):
    """Terminó por ese motivo y a esa hora exacta, y ya no hay otro responsable.

    assignment es la fila tal como estaba antes, vigente. Lo demás no cambia: a quién, por
    qué vía y desde cuándo.
    """
    saved = row(db, "asignacion_incidencia", assignment.id)
    assert assignment.estado == "VIGENTE"
    assert saved._asdict() == assignment._asdict() | {
        "estado": "FINALIZADA",
        "motivo_fin": motivo,
        "fecha_fin": when,
    }
    others = rows(db, "asignacion_incidencia", incidencia_id=assignment.incidencia_id)
    assert not [a for a in others if a.estado in ("PENDIENTE", "VIGENTE")]


def check_consistent(db):
    """Lo que siempre debe cumplirse, termine como termine cada operación."""
    active = {
        table: {found.id for found in rows(db, table, estado=True)}
        for table in ("cliente_empresarial", "ruc", "usuario")
    }
    waiting = Counter(
        r.incidencia_id for r in rows(db, "solicitud_atencion", estado="PENDIENTE")
    )
    responsible, reserved, offered = {}, {}, {}
    for a in rows(db, "asignacion_incidencia", estado="VIGENTE"):
        responsible.setdefault(a.incidencia_id, []).append(a.tecnico_usuario_id)
    for a in rows(db, "asignacion_incidencia", estado="PENDIENTE"):
        reserved[a.incidencia_id] = a.tecnico_usuario_id
    for d in rows(db, "derivacion_incidencia", estado="PENDIENTE"):
        offered[d.incidencia_id] = d.destino_usuario_id
        assert responsible[d.incidencia_id] == [d.origen_usuario_id], d
    for i in rows(db, "incidencia"):
        usable = (
            i.cliente_empresarial_id in active["cliente_empresarial"]
            and i.ruc_id in active["ruc"]
        )
        # Suspendida si su RUC o su empresa están inactivos, salvo que esté cerrada.
        expected = i.estado != "CERRADA" and not usable
        assert (i.fecha_suspension is not None) == expected, i
        # O espera a un técnico, o tiene uno solo; cerrada, ninguna de las dos cosas.
        assert waiting[i.id] == (i.estado == "ABIERTA"), i
        attended = i.estado in ("EN_ATENCION", "RESUELTA")
        current = [i.tecnico_responsable_id] if attended else []
        assert responsible.get(i.id, []) == current, i
        assert i.id not in reserved or i.estado == "ABIERTA", i
        assert i.id not in offered or i.estado == "EN_ATENCION", i
        if i.estado == "EN_ATENCION" and usable:
            assert i.tecnico_responsable_id in active["usuario"], i
    # Nadie inactivo tiene algo por responder.
    assert {*reserved.values(), *offered.values()} <= active["usuario"]


def notices(db, incident_id):
    """A quién se avisó de esa incidencia, y de qué."""
    return sorted(
        (n.tipo, n.usuario_id) for n in rows(db, "notificacion", incidencia_id=incident_id)
    )


def offer(db, incident_id, step):
    """La petición para responder a la última reserva o derivación de esa incidencia."""
    kind = step.split("/")[0]
    if kind == "assignment":
        found = rows(
            db, "asignacion_incidencia", incidencia_id=incident_id, origen="ADMINISTRADOR"
        )
    else:
        found = rows(db, "derivacion_incidencia", incidencia_id=incident_id)
    return {"oferta_id": found[-1].id if found else 2**63 - 1}


def give(db, incident_id, technician_id):
    """Pone a un responsable directamente en la base de datos."""
    db.rollback()
    connection = db.connection()
    connection.execute(
        text(
            "UPDATE incidencia SET estado = 'EN_ATENCION', tecnico_responsable_id = :t"
            " WHERE id = :id"
        ),
        {"t": technician_id, "id": incident_id},
    )
    connection.execute(
        text(
            "UPDATE solicitud_atencion SET estado = 'ATENDIDA',"
            " atendida_por_usuario_id = :t, fecha_atencion = now()"
            " WHERE incidencia_id = :id AND estado = 'PENDIENTE'"
        ),
        {"t": technician_id, "id": incident_id},
    )
    connection.execute(
        text(
            "INSERT INTO asignacion_incidencia (incidencia_id, empresa_proveedora_id,"
            " tecnico_usuario_id, origen, estado, fecha_creacion, fecha_inicio)"
            " SELECT :id, empresa_proveedora_id, id, 'BANDEJA', 'VIGENTE', now(), now()"
            " FROM usuario WHERE id = :t"
        ),
        {"t": technician_id, "id": incident_id},
    )
    db.commit()


def add_person(db, rol, *, mail, **owner):
    """Otra cuenta, con su conversación si es de un cliente."""
    db.rollback()
    connection = db.connection()
    id = insert(connection, "usuario", rol=rol, correo=mail, **owner)
    if rol in (Rol.JEFE_MYPE, Rol.TRABAJADOR):
        insert(connection, "conversacion", usuario_id=id, **owner)
    db.commit()
    return id


def fill(db, org, kind, count, limit="interval '1 hour'", *, assigned=False):
    """Crea muchas incidencias del trabajador de esa empresa.

    limit es su plazo respecto de ahora. Las vencidas tienen también la asignación de su
    técnico, que se termina al aplicar el plazo; con assigned, todas las que lo tienen.
    """
    db.rollback()
    # Resueltas hace 48 horas menos lo que les queda; reabiertas, hace 2 horas menos.
    values = {
        "ABIERTA": "'ABIERTA', false, NULL, NULL, NULL, NULL, NULL",
        "RESUELTA": "'RESUELTA', false, t - interval '48 hours', t, NULL, NULL, NULL",
        "REABIERTA": "'EN_ATENCION', true, NULL, NULL, t, NULL, NULL",
        "CERRADA": "'CERRADA', false, t - interval '50 hours', NULL, NULL,"
        " t - interval '49 hours', 'CONFIRMADA'",
    }[kind]
    db.execute(
        text(
            "INSERT INTO incidencia (empresa_proveedora_id, cliente_empresarial_id,"
            " conversacion_id, ruc_id, usuario_afectado_id, creado_por_usuario_id,"
            " tecnico_responsable_id, titulo, fecha_creacion, estado,"
            " espera_respuesta, fecha_resolucion, fecha_limite_confirmacion,"
            " fecha_limite_respuesta, fecha_cierre, motivo_cierre)"
            " SELECT :provider, :client, :conversation, :ruc, :worker, :worker,"
            f" :technician, 'Problema', t - interval '60 hours', {values}"
            f" FROM (SELECT now() + {limit} + n * interval '1 millisecond' AS t"
            " FROM generate_series(1, :count) n) dates"
        ),
        {
            "provider": org["id"],
            "client": org["client"],
            "conversation": conversation_of(db, org[Rol.TRABAJADOR]),
            "ruc": org["ruc"],
            "worker": org[Rol.TRABAJADOR],
            "technician": None if kind == "ABIERTA" else org[Rol.TECNICO],
            "count": count,
        },
    )
    db.execute(
        text(
            "INSERT INTO solicitud_atencion (incidencia_id, empresa_proveedora_id,"
            " solicitada_por_usuario_id, origen)"
            " SELECT id, empresa_proveedora_id, creado_por_usuario_id, 'REPORTE'"
            " FROM incidencia i WHERE estado = 'ABIERTA' AND NOT EXISTS"
            " (SELECT FROM solicitud_atencion WHERE incidencia_id = i.id)"
        )
    )
    db.execute(
        text(
            "INSERT INTO asignacion_incidencia (incidencia_id,"
            " empresa_proveedora_id, tecnico_usuario_id, origen, estado,"
            " fecha_creacion, fecha_inicio)"
            " SELECT id, empresa_proveedora_id, tecnico_responsable_id, 'BANDEJA',"
            " 'VIGENTE', fecha_creacion, fecha_creacion FROM incidencia i"
            " WHERE estado NOT IN ('ABIERTA', 'CERRADA') AND (:all"
            " OR least(fecha_limite_confirmacion, fecha_limite_respuesta) < now())"
            " AND NOT EXISTS (SELECT FROM asignacion_incidencia"
            " WHERE incidencia_id = i.id)"
        ),
        {"all": assigned},
    )
    db.commit()
