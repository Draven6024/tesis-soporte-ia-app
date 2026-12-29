"""Qué debe cambiar al desactivar o reactivar algo, también en sus incidencias.

Las reglas de 6.9, 6.10 y 11, escritas aparte del servicio: solo pueden cambiar las filas
previstas, con los valores previstos, y se avisa exactamente a quien corresponde.
"""

import attention_effects
from access_matrix import ADMIN, JEFE, TECNICO, TRABAJADOR
from api_tools import update

# De quién dependen las incidencias que se suspenden.
OWNERS = {"clients": "cliente_empresarial_id", "rucs": "ruc_id"}


def applies(path):
    return path.endswith(("/deactivate", "/reactivate"))


def _kind(path):
    return path.split("/")[1]


def _affected(path, id, before):
    """Las que cambian: las del RUC o la empresa, o las que atiende ese técnico.

    Una suspendida conserva a su técnico: se decide al recuperarla.
    """
    kind = _kind(path)
    not_closed = [i for i in before["incidencia"].values() if i.estado != "CERRADA"]
    if kind in OWNERS:
        return [i for i in not_closed if getattr(i, OWNERS[kind]) == id]
    if path == "/users/{id}/deactivate":
        attended = [i for i in not_closed if i.estado == "EN_ATENCION"]
        theirs = [i for i in attended if i.tecnico_responsable_id == id]
        return [i for i in theirs if i.fecha_suspension is None]
    return []


def prepare(db, path, id):
    """Lo que se va a reactivar tiene suspendidas sus incidencias."""
    if path.endswith("/reactivate") and _kind(path) in OWNERS:
        update(
            db,
            "UPDATE incidencia SET fecha_suspension = clock_timestamp(),"
            " fecha_limite_confirmacion = NULL, fecha_limite_respuesta = NULL"
            f" WHERE {OWNERS[_kind(path)]} = :id AND estado <> 'CERRADA'",
            id=id,
        )


def restore(db, path, id, before):
    """Como en el escenario: ninguna suspendida, y cada una con su técnico."""
    for incident in _affected(path, id, before):
        if _kind(path) == "users":
            attention_effects.settle(db, incident.id, responsible=id)
        else:
            query = "UPDATE incidencia SET fecha_suspension = NULL WHERE id = :id"
            update(db, query, id=incident.id)


def _told_about_a_ruc(id, after, incidents):
    """Los jefes, los trabajadores de ese RUC y los técnicos de sus incidencias."""
    client = after["ruc"][id].cliente_empresarial_id
    there = {
        a.usuario_id
        for a in after["usuario_direccion"].values()
        if a.ruc_id == id and a.fecha_fin is None
    }
    technicians = {i.tecnico_responsable_id for i in incidents}
    return {
        user.id
        for user in after["usuario"].values()
        if user.estado
        and (
            (user.rol == JEFE and user.cliente_empresarial_id == client)
            or (user.rol == TRABAJADOR and user.id in there)
            or user.id in technicians
        )
    }


def check(table, path, id, me, provider_id, before, after, changed, edited):
    kind, on = _kind(path), path.endswith("/reactivate")
    changed = dict(changed)
    incidents = _affected(path, id, before)
    if incidents:
        assert changed.pop("incidencia") == {i.id for i in incidents}
    changes = {i.id: edited(i, after["incidencia"][i.id]) for i in incidents}
    events, notices = [], []
    if kind == "users" and incidents:
        _check_returned(id, incidents, changes, before, after, changed, edited)
        staff = [
            user
            for user in after["usuario"].values()
            if user.empresa_proveedora_id == provider_id
            and user.estado
            and user.rol in (ADMIN, TECNICO)
        ]
        reason = {"tecnico_id": id, "motivo": "TECNICO_DESACTIVADO"}
        for i in incidents:
            events += [(i.id, None, "DEVUELTA_A_BANDEJA", reason)]
            events += [(i.id, None, "ATENCION_SOLICITADA", {"origen": "DEVOLUCION"})]
            notices += [(i.id, None, "INCIDENCIA_EN_BANDEJA", u.id) for u in staff]
            admins = [u for u in staff if u.rol == ADMIN]
            notices += [(i.id, None, "TECNICO_DESACTIVADO", u.id) for u in admins]
    elif incidents:
        dates = {after["incidencia"][i.id].fecha_suspension for i in incidents}
        (date,) = dates
        assert (date is None) == on
        assert all(change == {"fecha_suspension": date} for change in changes.values())
        event = "RECUPERADA" if on else "SUSPENDIDA"
        cause = {"causa": "RUC" if kind == "rucs" else "CLIENTE"}
        events = [(i.id, me, event, cause) for i in incidents]
    if kind == "rucs":
        notice = "RUC_REACTIVADO" if on else "RUC_DESACTIVADO"
        people = _told_about_a_ruc(id, after, incidents)
        notices += [(None, id, notice, person) for person in people]
    found = [after["evento_incidencia"][e] for e in changed.pop("evento_incidencia", ())]
    found = [(e.incidencia_id, e.usuario_id, e.tipo, e.detalle) for e in found]
    assert sorted(found, key=str) == sorted(events, key=str)
    found = [after["notificacion"][n] for n in changed.pop("notificacion", ())]
    assert len(found) == len(notices)
    assert {(n.incidencia_id, n.ruc_id, n.tipo, n.usuario_id) for n in found} == (
        set(notices)
    )
    # Y la fila que se pidió: es lo único que queda.
    assert changed == {table: {id}}, (path, changed)
    assert edited(before[table][id], after[table][id]) == {"estado": on}, path


def _check_returned(id, incidents, changes, before, after, changed, edited):
    """Vuelven a la bandeja: termina su asignación y empieza a esperar a otro."""
    returned = {"estado": "ABIERTA", "tecnico_responsable_id": None}
    assert all(change == returned for change in changes.values())
    ids = sorted(i.id for i in incidents)
    ended = changed.pop("asignacion_incidencia")
    for row in ended:
        old, new = (rows["asignacion_incidencia"][row] for rows in (before, after))
        assert (old.estado, old.tecnico_usuario_id) == ("VIGENTE", id)
        assert edited(old, new) == {
            "estado": "FINALIZADA",
            "motivo_fin": "TECNICO_DESACTIVADO",
            "fecha_fin": new.fecha_fin,
        }
    assert sorted(after["asignacion_incidencia"][r].incidencia_id for r in ended) == ids
    asked = [after["solicitud_atencion"][r] for r in changed.pop("solicitud_atencion")]
    assert sorted(r.incidencia_id for r in asked) == ids
    assert {(r.estado, r.origen, r.solicitada_por_usuario_id) for r in asked} == {
        ("PENDIENTE", "DEVOLUCION", None)
    }
