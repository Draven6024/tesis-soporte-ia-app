"""Qué debe quedar guardado después de cada operación permitida, y nada más.

Un 200 no demuestra que el cambio se haya hecho ni dónde. Aquí se comparan las filas de
antes y de después: solo pueden cambiar las previstas, y con los valores enviados.
"""

from datetime import datetime
from hashlib import sha256
from uuid import UUID

import attention_effects
import suspension_effects
from access_matrix import ADMIN, JEFE, SUCCESS, TECNICO, TRABAJADOR
from api_tools import add_link, everything, update
from pydantic import SecretStr

from app.core.passwords import verify_password

TABLES = {"clients": "cliente_empresarial", "rucs": "ruc", "addresses": "direccion_ruc"}
REGISTERED = {"technicians": TECNICO, "managers": JEFE, "workers": TRABAJADOR}


def table_of(path):
    return TABLES.get(path.split("/")[1], "usuario")


APART = ("sesion_usuario", "registro_actividad")


def saved(db, apart=APART):
    """Las filas de cada tabla, por su id. Las sesiones y la auditoría van aparte."""
    return {
        table: {row.id: row for row in rows}
        for table, rows in everything(db).items()
        if table not in apart
    }


def differences(before, after):
    """Los id de las filas nuevas, cambiadas o borradas de cada tabla."""
    found = {}
    for table, rows in after.items():
        old = before[table]
        ids = {id for id in old.keys() | rows.keys() if old.get(id) != rows.get(id)}
        if ids:
            found[table] = ids
    return found


def check_switched(path, id, me, provider_id, before, after):
    """Al desactivar o reactivar algo cambia exactamente lo previsto, y nada más."""
    found = differences(before, after)
    changed = {table: ids for table, ids in found.items() if table not in APART}
    suspension_effects.check(
        table_of(path), path, id, me, provider_id, before, after, changed, _edited
    )


def check_closed(before, after, user_id):
    """Se cierran las sesiones de esa cuenta desactivada, y ninguna otra cambia."""
    changed = differences(before, after).get("sesion_usuario", set())
    before, after = before["sesion_usuario"], after["sesion_usuario"]
    still_open = {id for id, row in before.items() if row.fecha_revocacion is None}
    assert changed == {id for id in still_open if before[id].usuario_id == user_id}
    for id in changed:
        when = after[id].fecha_revocacion
        assert when is not None
        assert _edited(before[id], after[id]) == {
            "fecha_revocacion": when,
            "motivo_revocacion": "CUENTA_DESACTIVADA",
        }


def check_noted(before, after, me, provider_id, entries):
    """La auditoría añade justo eso, en ese orden, y conserva lo anterior."""
    changed = differences(before, after).get("registro_actividad", set())
    assert not changed & before["registro_actividad"].keys()
    noted = [after["registro_actividad"][id] for id in sorted(changed)]
    for row, (accion, entidad, id, detalle) in zip(noted, entries, strict=True):
        _is_new(
            row,
            empresa_proveedora_id=provider_id,
            usuario_id=me,
            accion=accion,
            entidad=entidad,
            entidad_id=id,
            detalle=detalle,
        )


def perform(world, db, device, actor, case, *, company=None, added=None):
    """Hace una operación permitida y comprueba su efecto exacto.

    Prepara el estado que necesita, así que no depende de las anteriores. added son
    campos que no corresponden a la petición y que no deben tener efecto.
    """
    operation, target = case
    method, path = operation
    company = company or world.companies_of(actor)[-1]
    id = world.own(actor, target, company)
    if path.endswith("/reactivate"):
        update(db, f"UPDATE {table_of(path)} SET estado = false WHERE id = :id", id=id)
    if path.endswith("/revoke"):
        update(
            db,
            "UPDATE token_recuperacion SET fecha_revocacion = clock_timestamp()"
            " WHERE usuario_id = :id AND fecha_revocacion IS NULL",
            id=id,
        )
        add_link(db, id, token_hash=f"{world.ruc_number():0>64}")

    attention = attention_effects.applies(path)
    if attention:
        attention_effects.prepare(world, db, actor, path, id)
    switched = suspension_effects.applies(path)
    if switched:
        suspension_effects.prepare(db, path, id)

    before = saved(db)
    method, url, body = world.request(actor, operation, id, company)
    if attention:
        body = attention_effects.answer_for(db, path, id) or body
    answer = device.call(method, url, body if added is None else added | (body or {}))
    assert answer.status_code in SUCCESS, (case, answer.text)
    after = saved(db)
    changed = differences(before, after)
    provider = world.providers[actor.provider]
    if method == "GET":
        assert changed == {}, (case, changed)
    elif attention:
        attention_effects.check(
            world, actor, path, id, body, before, after, changed, _edited
        )
        attention_effects.restore(world, db, actor, id)
    elif switched:
        check_switched(path, id, world.id_of(actor), provider.id, before, after)
        suspension_effects.restore(db, path, id, before)
    else:
        content = answer.json() if answer.content else None
        me = world.id_of(actor)
        if path in ("/incidents", "/conversations/{id}/messages") or path.startswith(
            ("/incidents/", "/notifications/")
        ):
            _check_attention(
                path, id, body, content, me, provider, before, after, changed
            )
            return
        _check(path, id, body, content, provider, before, after, changed)

    if path.endswith("/deactivate"):
        update(db, f"UPDATE {table_of(path)} SET estado = true WHERE id = :id", id=id)


# Las pone PostgreSQL al crear la fila.
AUTOMATIC = {
    "id",
    "fecha_registro",
    "fecha_creacion",
    "fecha_asignacion",
    "fecha_hora",
}


def _is_new(row, **expected):
    """Exige el valor de todas las columnas, para no pasar por alto ninguna."""
    found = row._asdict()
    for name in AUTOMATIC & found.keys():
        assert found.pop(name) is not None, name
    assert found == expected


def _edited(before, after):
    """Las columnas que cambiaron en una fila, con su valor nuevo."""
    old = before._asdict()
    return {k: v for k, v in after._asdict().items() if v != old[k]}


def _check(path, id, body, content, provider, before, after, changed):
    last = path.split("/")[-1]
    if path in ("/clients", "/clients/{id}/rucs", "/rucs/{id}/addresses"):
        _check_organization(path, id, body, content, provider, after, changed)
    elif last in REGISTERED:
        _check_account(REGISTERED[last], id, body, content, provider, after, changed)
    elif path == "/users/{id}/addresses":
        _check_assignments(id, body, before, after, changed)
    elif last == "recovery-link":
        ((table, (link,)),) = changed.items()
        assert table == "token_recuperacion" and link not in before[table]
        _is_new(
            after[table][link],
            usuario_id=id,
            token_hash=sha256(content["token"].encode()).hexdigest(),
            fecha_expiracion=datetime.fromisoformat(content["fecha_expiracion"]),
            fecha_uso=None,
            fecha_revocacion=None,
        )
    else:
        # Una fila que ya existía: solo cambia lo pedido.
        ((table, (row,)),) = changed.items()
        edited = _edited(before[table][row], after[table][row])
        if path == "/permissions":
            key = after[table][row]
            assert (table, key.empresa_proveedora_id) == ("permiso_rol", provider.id)
            assert (key.rol, key.permiso) == (body["rol"], body["permiso"])
            assert edited == {"habilitado": body["habilitado"]}
        elif last == "revoke":
            # El que estaba pendiente, y no uno anterior: no queda ninguno por usar.
            assert table == "token_recuperacion"
            assert set(edited) == {"fecha_revocacion"}
            assert before[table][row].fecha_revocacion is None
            assert not [
                link
                for link in after[table].values()
                if link.usuario_id == id and link.fecha_revocacion is None
            ]
            assert after[table][row].usuario_id == id
        else:
            expected = {
                k: v for k, v in body.items() if not k.startswith("confirma_")
            }
            assert (table, row) == (table_of(path), id)
            assert edited == expected, (path, edited)


def _check_organization(path, id, body, content, provider, after, changed):
    """El cliente, el RUC y la dirección nuevos quedan uno dentro del otro."""
    expected, data, address = {}, body, content
    if path != "/rucs/{id}/addresses":
        if path == "/clients":
            data, id = body["ruc"], content["cliente"]["id"]
            expected["cliente_empresarial"] = {id}
            _is_new(
                after["cliente_empresarial"][id],
                empresa_proveedora_id=provider.id,
                nombre=body["nombre"],
                correo=body["correo"],
                telefono=None,
                estado=True,
            )
        client_id, id, address = id, content["ruc"]["id"], content["direccion"]
        expected["ruc"] = {id}
        _is_new(
            after["ruc"][id],
            empresa_proveedora_id=provider.id,
            cliente_empresarial_id=client_id,
            numero_ruc=data["numero_ruc"],
            razon_social=data["razon_social"],
            estado=True,
        )
    expected["direccion_ruc"] = {address["id"]}
    _is_new(
        after["direccion_ruc"][address["id"]],
        ruc_id=id,
        direccion=data["direccion"],
        estado=True,
    )
    assert changed == expected, changed


def _check_account(rol, client_id, body, content, provider, after, changed):
    """La cuenta tiene el rol del endpoint, su dueño y la contraseña entregada."""
    id = content["usuario"]["id"]
    expected = {"usuario", "historial_contrasena"}
    if rol != TECNICO:
        expected.add("conversacion")
        (conversation,) = changed["conversacion"]
        row = after["conversacion"][conversation]
        _is_new(
            row,
            usuario_id=id,
            cliente_empresarial_id=client_id,
            fecha_actualizacion=row.fecha_creacion,
        )
    if rol == TRABAJADOR:
        expected.add("usuario_direccion")
        (assignment,) = changed["usuario_direccion"]
        address = body["direccion_principal_id"]
        _is_new(
            after["usuario_direccion"][assignment],
            usuario_id=id,
            cliente_empresarial_id=client_id,
            ruc_id=after["direccion_ruc"][address].ruc_id,
            direccion_ruc_id=address,
            es_principal=True,
            fecha_fin=None,
        )
    assert set(changed) == expected
    assert changed["usuario"] == {id}
    password_hash = after["usuario"][id].contrasena_hash
    assert verify_password(SecretStr(content["contrasena_temporal"]), password_hash)
    (password,) = changed["historial_contrasena"]
    _is_new(
        after["historial_contrasena"][password],
        usuario_id=id,
        contrasena_hash=password_hash,
    )
    _is_new(
        after["usuario"][id],
        rol=rol,
        empresa_proveedora_id=provider.id if rol == TECNICO else None,
        cliente_empresarial_id=None if rol == TECNICO else client_id,
        nombres=body["nombres"],
        apellidos=body["apellidos"],
        correo=body["correo"],
        nombre_usuario=None,
        telefono=None,
        contrasena_hash=password_hash,
        debe_cambiar_contrasena=True,
        intentos_fallidos=0,
        bloqueado_hasta=None,
        ultimo_acceso=None,
        estado=True,
    )


def _check_attention(path, id, body, content, me, provider, before, after, changed):
    """Conversaciones, incidencias y avisos."""
    if path.startswith("/notifications/"):
        # Solo los propios que estaban sin leer; puede no quedar ninguno.
        mine = {
            row.id
            for row in before["notificacion"].values()
            if row.usuario_id == me and row.fecha_lectura is None
        }
        if path != "/notifications/read":
            mine &= {id}
        assert changed == ({"notificacion": mine} if mine else {})
        for row in mine:
            edited = _edited(before["notificacion"][row], after["notificacion"][row])
            assert set(edited) == {"fecha_lectura"}
        return
    if path == "/incidents/{id}":
        assert set(changed) == {"incidencia", "evento_incidencia"}
        assert changed["incidencia"] == {id}
        edited = _edited(before["incidencia"][id], after["incidencia"][id])
        assert edited == {"titulo": body["titulo"]}
        (event,) = changed["evento_incidencia"]
        _is_new(
            after["evento_incidencia"][event],
            incidencia_id=id,
            usuario_id=me,
            tipo="TITULO_CORREGIDO",
            detalle={},
        )
        return

    # Un mensaje, y con él quizá una incidencia nueva.
    expected = {"mensaje": {content["id"]}}
    if path == "/incidents":
        incident = content["id"]
        (message,) = changed["mensaje"]
        expected = {"mensaje": {message}, "incidencia": {incident}}
        text = body["descripcion"]
        (conversation,) = changed["conversacion"]
        owner = after["conversacion"][conversation]
        assert owner.usuario_id == me
        _is_new(
            after["incidencia"][incident],
            empresa_proveedora_id=provider.id,
            cliente_empresarial_id=owner.cliente_empresarial_id,
            conversacion_id=conversation,
            ruc_id=body["ruc_id"],
            usuario_afectado_id=me,
            creado_por_usuario_id=me,
            titulo=text,
            estado="ABIERTA",
            espera_respuesta=False,
            **dict.fromkeys(
                (
                    "tecnico_responsable_id",
                    "prioridad_actual",
                    "prioridad_sugerida_ia",
                    "motivo_prioridad",
                    "fecha_resolucion",
                    "fecha_limite_confirmacion",
                    "fecha_limite_respuesta",
                    "fecha_suspension",
                    "fecha_cierre",
                    "motivo_cierre",
                )
            ),
        )
        (request,) = expected["solicitud_atencion"] = changed["solicitud_atencion"]
        _is_new(
            after["solicitud_atencion"][request],
            incidencia_id=incident,
            empresa_proveedora_id=provider.id,
            solicitada_por_usuario_id=me,
            origen="REPORTE",
            estado="PENDIENTE",
            atendida_por_usuario_id=None,
            fecha_atencion=None,
        )
        expected["evento_incidencia"] = changed["evento_incidencia"]
        events = [after["evento_incidencia"][e] for e in expected["evento_incidencia"]]
        assert {(e.incidencia_id, e.usuario_id, e.tipo) for e in events} == {
            (incident, me, "REPORTADA"),
            (incident, me, "ATENCION_SOLICITADA"),
        }
        expected["notificacion"] = changed["notificacion"]
        told = [after["notificacion"][n] for n in expected["notificacion"]]
        people = {
            row.id
            for row in after["usuario"].values()
            if row.empresa_proveedora_id == provider.id and row.estado
            and row.rol in (ADMIN, TECNICO)
        }
        if after["usuario"][me].rol == TRABAJADOR:
            people |= {
                row.id
                for row in after["usuario"].values()
                if row.cliente_empresarial_id == owner.cliente_empresarial_id
                and row.rol == JEFE
                and row.estado
            }
        assert {n.usuario_id for n in told} == people and len(told) == len(people)
        assert {n.incidencia_id for n in told} == {incident}
    else:
        text, message = body["contenido"], content["id"]
        incident = id if path.startswith("/incidents/") else None
        conversation = (
            after["incidencia"][id].conversacion_id if incident is not None else id
        )
    expected["conversacion"] = {conversation}
    assert changed == expected
    edited = _edited(
        before["conversacion"][conversation], after["conversacion"][conversation]
    )
    assert set(edited) == {"fecha_actualizacion"}
    _is_new(
        after["mensaje"][message],
        conversacion_id=conversation,
        incidencia_id=incident,
        remitente_usuario_id=me,
        tipo="USUARIO",
        contenido=text,
        identificador_envio=UUID(body["identificador_envio"]),
    )


def _check_assignments(id, body, before, after, changed):
    """Las anteriores terminan, sin cambiar nada más, y empiezan las pedidas."""
    assert set(changed) == {"usuario_direccion"}
    old, new = before["usuario_direccion"], after["usuario_direccion"]
    started = {}
    for row in changed["usuario_direccion"]:
        assert new[row].usuario_id == id
        if row in old:
            assert set(_edited(old[row], new[row])) == {"fecha_fin"}
            assert old[row].fecha_fin is None
        else:
            started[new[row].direccion_ruc_id] = new[row]
    wanted = dict.fromkeys(body["adicionales"], False) | {body["principal_id"]: True}
    assert started.keys() == wanted.keys()
    for address, row in started.items():
        _is_new(
            row,
            usuario_id=id,
            cliente_empresarial_id=after["usuario"][id].cliente_empresarial_id,
            ruc_id=after["direccion_ruc"][address].ruc_id,
            direccion_ruc_id=address,
            es_principal=wanted[address],
            fecha_fin=None,
        )
    current = [r for r in new.values() if r.usuario_id == id and r.fecha_fin is None]
    assert len(current) == len(wanted)
