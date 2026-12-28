"""Herramientas para probar conversaciones e incidencias por HTTP. Datos ficticios."""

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
