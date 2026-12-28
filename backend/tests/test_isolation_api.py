"""Nadie ve, cuenta ni cambia lo que está fuera de su alcance, en la API real.

Se comprueba de la proveedora A hacia la B, de la B hacia la A, y entre los dos clientes
de cada una. Quién alcanza qué lo dice la tabla de access_matrix.
"""

from uuid import uuid4

import pytest
from access_effects import perform
from access_matrix import (
    ACCESS,
    ACTORS,
    ADMIN,
    CASES,
    DENIED,
    JEFE,
    MISSING,
    PERMISSIONS,
    TECNICO,
    TRABAJADOR,
    Actor,
    needs,
    reason,
)
from api_tools import deactivate, everything, sessions_of, update
from sqlalchemy import text

from app.db.base import Base

MARKS = {f"Marca-{provider}{number}" for provider in "AB" for number in (1, 2)}

everyone = pytest.mark.parametrize("actor", ACTORS, ids=str)
those_who_manage = pytest.mark.parametrize(
    "actor", [a for a in ACTORS if a.rol != TRABAJADOR], ids=str
)

# A qué proveedora pertenece cada fila.
_OF_USER = (
    " JOIN usuario u ON u.id = t.usuario_id"
    " LEFT JOIN cliente_empresarial c ON c.id = u.cliente_empresarial_id"
    " WHERE :id = COALESCE(u.empresa_proveedora_id, c.empresa_proveedora_id)"
)
OWNED = {
    "empresa_proveedora": " WHERE t.id = :id",
    "cliente_empresarial": " WHERE t.empresa_proveedora_id = :id",
    "ruc": " WHERE t.empresa_proveedora_id = :id",
    "direccion_ruc": " JOIN ruc r ON r.id = t.ruc_id"
    " WHERE r.empresa_proveedora_id = :id",
    "usuario": " LEFT JOIN cliente_empresarial c ON c.id = t.cliente_empresarial_id"
    " WHERE :id = COALESCE(t.empresa_proveedora_id, c.empresa_proveedora_id)",
    "usuario_direccion": _OF_USER,
    "historial_contrasena": _OF_USER,
    "token_recuperacion": _OF_USER,
    "sesion_usuario": _OF_USER,
    "permiso_rol": " WHERE t.empresa_proveedora_id = :id",
    "registro_actividad": " WHERE t.empresa_proveedora_id = :id",
    "conversacion": _OF_USER,
    "incidencia": " WHERE t.empresa_proveedora_id = :id",
    "mensaje": " JOIN conversacion v ON v.id = t.conversacion_id"
    " JOIN cliente_empresarial c ON c.id = v.cliente_empresarial_id"
    " WHERE c.empresa_proveedora_id = :id",
    "solicitud_atencion": " WHERE t.empresa_proveedora_id = :id",
    "asignacion_incidencia": " WHERE t.empresa_proveedora_id = :id",
    "derivacion_incidencia": " WHERE t.empresa_proveedora_id = :id",
    "evento_incidencia": " JOIN incidencia i ON i.id = t.incidencia_id"
    " WHERE i.empresa_proveedora_id = :id",
    "notificacion": _OF_USER,
    "evaluacion_incidencia": " WHERE t.empresa_proveedora_id = :id",
    "evaluacion_tecnico": " WHERE t.empresa_proveedora_id = :id",
}


def rows_of(db, provider_id):
    db.rollback()
    return {
        table: db.execute(
            text(f"SELECT t.* FROM {table} t{condition} ORDER BY t.id"),
            {"id": provider_id},
        ).all()
        for table, condition in OWNED.items()
    }


def visible_marks(actor):
    """Las marcas de los clientes que esa persona puede ver."""
    numbers = (1, 2) if actor.company is None else (actor.company + 1,)
    return {f"Marca-{actor.provider}{number}" for number in numbers}


# --- Lo que no le corresponde ---


@everyone
def test_what_is_out_of_reach_looks_missing(world, db, actor):
    """Ajeno e inexistente reciben la misma respuesta, y nada cambia."""
    device = world.device(actor)
    before, checked = everything(db), 0
    for operation, target in CASES:
        if target is None:
            if needs(actor.rol, operation, target) is None:
                answer = device.call(*world.request(actor, operation, None))
                assert reason(answer) == DENIED, operation
                checked += 1
            continue
        missing = device.call(*world.request(actor, operation, MISSING))
        assert reason(missing) == DENIED, operation
        for id in world.out_of_reach(actor, operation, target):
            answer = device.call(*world.request(actor, operation, id))
            assert reason(answer) == DENIED, (operation, target, id)
            assert answer.content == missing.content
            assert set(answer.headers) == set(missing.headers)
            checked += 1
    assert everything(db) == before
    # Al menos, los dos clientes de la otra proveedora en cada operación.
    assert checked >= 100


# Las mismas reglas de alcance, escritas en SQL y sin usar el escenario.
_ALL = {
    "client": "SELECT id, empresa_proveedora_id p, id c FROM cliente_empresarial",
    "ruc": "SELECT id, empresa_proveedora_id p, cliente_empresarial_id c FROM ruc",
    "address": "SELECT d.id, r.empresa_proveedora_id p, r.cliente_empresarial_id c"
    " FROM direccion_ruc d JOIN ruc r ON r.id = d.ruc_id",
}
_ALL_USERS = (
    "SELECT u.id, COALESCE(u.empresa_proveedora_id, c.empresa_proveedora_id) p, c.id c"
    " FROM usuario u LEFT JOIN cliente_empresarial c ON c.id = u.cliente_empresarial_id"
    " WHERE u.rol = :rol"
)
_ALL["used_ruc"] = (
    _ALL["ruc"] + " r WHERE EXISTS (SELECT FROM incidencia WHERE ruc_id = r.id)"
)
# Con su dueño, el rol de este y quién la atiende.
_OF_PEOPLE = {
    "conversation": "SELECT v.id, c.empresa_proveedora_id p, c.id c, u.id u, u.rol,"
    " NULL tech FROM conversacion v JOIN usuario u ON u.id = v.usuario_id"
    " JOIN cliente_empresarial c ON c.id = u.cliente_empresarial_id",
    "incident": "SELECT i.id, i.empresa_proveedora_id p, i.cliente_empresarial_id c,"
    " u.id u, u.rol, i.tecnico_responsable_id tech FROM incidencia i"
    " JOIN usuario u ON u.id = i.usuario_afectado_id",
    "notification": "SELECT id, usuario_id u FROM notificacion",
}
_OF_PEOPLE["own_conversation"] = _OF_PEOPLE["conversation"]
_OF_PEOPLE["offered"] = _OF_PEOPLE["incident"]


def _beyond(row, target, actor, me, provider_id, client_id):
    """Fuera del alcance de quien actúa, según 6.2, 7.1 y 11."""
    if target in ("notification", "own_conversation") or actor.rol == TRABAJADOR:
        return row.u != me
    if row.p != provider_id:
        return True
    if actor.rol == JEFE:
        return row.c != client_id or (row.u != me and row.rol != TRABAJADOR)
    return actor.rol == TECNICO and target != "offered" and row.tech != me


@everyone
def test_what_is_out_of_reach_is_exactly_what_the_rules_say(world, db, actor):
    """Si la herramienta omitiera registros, la prueba anterior no valdría."""
    provider = world.providers[actor.provider]
    mine = None if actor.company is None else provider.companies[actor.company].client
    for operation, target in CASES:
        if target is None:
            continue
        if target in _OF_PEOPLE:
            allowed = needs(actor.rol, operation, target) is not None
            me = world.id_of(actor)
            expected = [
                row.id
                for row in db.execute(text(_OF_PEOPLE[target]))
                if not allowed
                or _beyond(row, target, actor, me, provider.id, mine)
            ]
            found = world.out_of_reach(actor, operation, target)
            assert found == sorted(expected), (operation, target)
            assert len(found) >= 8
            continue
        query, values = _ALL.get(target, _ALL_USERS), {}
        if target not in _ALL:
            values = {"rol": target}
        allowed = needs(actor.rol, operation, target) is not None
        expected = [
            row.id
            for row in db.execute(text(query), values)
            if not allowed
            or row.p != provider.id
            or (mine is not None and row.c != mine)
            or (target == actor.rol and row.id == world.id_of(actor))
        ]
        found = world.out_of_reach(actor, operation, target)
        assert found == sorted(expected), (operation, target)
        assert len(found) >= {"client": 2, "ruc": 4, "address": 6}.get(target, 2)


# --- Lo que ve ---


@everyone
def test_no_answer_contains_data_of_others(world, actor):
    device = world.device(actor)
    other = "B" if actor.provider == "A" else "A"
    hidden = MARKS - visible_marks(actor) | {f"Marca-{other}"}
    seen = set()
    for operation, target in CASES:
        if operation[0] != "GET" or needs(actor.rol, operation, target) is None:
            continue
        answer = device.call(*world.request(actor, operation, world.own(actor, target)))
        assert answer.status_code == 200, (operation, target)
        assert not [mark for mark in hidden if mark in answer.text], operation
        seen |= {mark for mark in MARKS if mark in answer.text}
    for path in ("/auth/me", "/auth/sessions"):
        assert not [m for m in hidden if m in device.call("GET", path).text]
    # Comprueba que las marcas sí aparecen cuando corresponde.
    assert seen == visible_marks(actor)


def expected_lists(world, actor):
    """Qué debe contener cada lista de quien actúa: ni más ni menos."""
    provider = world.providers[actor.provider]
    companies = provider.companies
    if actor.company is not None:
        companies = [companies[actor.company]]
    lists = {"/clients": [c.client for c in companies]}
    if actor.rol == ADMIN:
        lists["/technicians"] = [provider.actors[TECNICO], provider.accounts[TECNICO]]
    for company in companies:
        lists[f"/clients/{company.client}/rucs"] = company.rucs
        *main, last = company.addresses
        lists[f"/rucs/{company.main_ruc}/addresses"] = main
        lists[f"/rucs/{company.ruc}/addresses"] = [last]
        lists[f"/clients/{company.client}/workers"] = [
            company.actors[TRABAJADOR],
            company.accounts[TRABAJADOR],
        ]
        if actor.rol != JEFE:
            lists[f"/clients/{company.client}/managers"] = [
                company.actors[JEFE],
                company.accounts[JEFE],
            ]
    return lists


@those_who_manage
def test_lists_and_totals_do_not_count_what_belongs_to_others(world, db, actor):
    device = world.device(actor)

    def ids(path, **filters):
        """Recorre la lista entera de uno en uno, y comprueba el total."""
        found, page, total, totals = [], 1, 1, set()
        while page <= total:
            query = {"pagina": page, "por_pagina": 1} | filters
            url = f"{path}?" + "&".join(f"{k}={v}" for k, v in query.items())
            answer = device.call("GET", url).json()
            found += [element["id"] for element in answer["elementos"]]
            # Uno en cada página, o ninguno si la lista está vacía.
            assert len(answer["elementos"]) == min(1, answer["total"]), url
            page, total = page + 1, answer["total"]
            totals.add(total)
        assert totals == {len(found)}, path  # El mismo en todas las páginas.
        return sorted(found)

    lists = expected_lists(world, actor)
    assert len(lists) == {ADMIN: 12, TECNICO: 11, JEFE: 5}[actor.rol]
    for path, expected in lists.items():
        assert ids(path) == sorted(expected), path
        assert ids(path, activo="true") == sorted(expected), path
        assert ids(path, activo="false") == [], path

    # Los registros inactivos de otros tampoco se cuentan.
    for provider in world.providers.values():
        for company in provider.companies:
            if company.mark not in visible_marks(actor):
                deactivate(db, "cliente_empresarial", company.client)
                for rol in (JEFE, TRABAJADOR):
                    deactivate(db, "usuario", company.accounts[rol])
        if provider.mark != f"Marca-{actor.provider}":
            deactivate(db, "usuario", provider.accounts[TECNICO])
    for path, expected in lists.items():
        assert ids(path) == sorted(expected), path
        assert ids(path, activo="false") == [], path


@those_who_manage
def test_one_record_and_its_assignments_are_the_requested_ones(world, actor):
    device = world.device(actor)

    def get(path):
        answer = device.call("GET", path)
        assert answer.status_code == 200, path
        return answer.json()

    for company in world.companies_of(actor):
        assert get(f"/clients/{company.client}")["nombre"] == company.mark
        assert get(f"/clients/{company.client}")["id"] == company.client
        for people in (company.actors, company.accounts):
            for rol, assigned in ((TRABAJADOR, [company.main_address]), (JEFE, [])):
                if actor.rol == JEFE and rol == JEFE:
                    continue
                user = get(f"/users/{people[rol]}")
                assert (user["id"], user["rol"]) == (people[rol], rol)
                assert user["cliente_empresarial_id"] == company.client
                found = get(f"/users/{people[rol]}/addresses")
                assert [a["direccion"]["id"] for a in found] == assigned
                assert all(a["es_principal"] for a in found)
    if actor.rol == ADMIN:
        technician = world.own(actor, TECNICO)
        assert get(f"/users/{technician}")["id"] == technician
        assert get(f"/users/{technician}/addresses") == []


@pytest.mark.parametrize("label", "AB")
def test_each_administrator_sees_the_permissions_of_their_provider(world, db, label):
    """Con valores distintos en cada proveedora, para poder distinguirlas."""
    hidden = {"A": "RUC_CAMBIAR_ESTADO", "B": "CLIENTES_MODIFICAR"}
    for provider, permiso in hidden.items():
        update(
            db,
            "UPDATE permiso_rol SET habilitado = false"
            " WHERE empresa_proveedora_id = :id AND permiso = :permiso",
            id=world.providers[provider].id,
            permiso=permiso,
        )
    device = world.device(Actor(label, ADMIN))
    found = {
        (p["rol"], p["permiso"]): p["habilitado"]
        for p in device.call("GET", "/permissions").json()
    }
    assert found == {
        (rol, permiso): permiso != hidden[label]
        for rol, group in PERMISSIONS.items()
        for permiso in group
    }


@everyone
def test_lists_of_conversations_incidents_and_notifications(world, db, actor):
    """Contienen todo lo que esa persona alcanza, y el total no cuenta nada más."""
    device, me = world.device(actor), world.id_of(actor)
    provider = world.providers[actor.provider]
    mine = None if actor.company is None else provider.companies[actor.company].client
    lists = {"incident": "/incidents", "notification": "/notifications"}
    if actor.rol != TECNICO:
        lists["conversation"] = "/conversations"
    for target, path in lists.items():
        expected = sorted(
            row.id
            for row in db.execute(text(_OF_PEOPLE[target]))
            if not _beyond(row, target, actor, me, provider.id, mine)
        )
        answer = device.call("GET", f"{path}?por_pagina=100").json()
        assert sorted(e["id"] for e in answer["elementos"]) == expected, path
        assert answer["total"] == len(expected) > 0
    unread = device.call("GET", "/notifications/unread").json()
    assert unread == {"no_leidas": 1}


# --- Lo que cambia ---


@those_who_manage
def test_what_is_allowed_works_and_only_touches_the_own_company(world, db, actor):
    """En cada cliente a su alcance. Una API que rechazara todo pasaría las demás."""
    device = world.device(actor)
    other = world.providers["B" if actor.provider == "A" else "A"]
    provider = world.providers[actor.provider]
    before, mine = rows_of(db, other.id), rows_of(db, provider.id)
    # Para un jefe, tampoco cambia nada del otro cliente de su proveedora.
    neighbour = None
    if actor.rol == JEFE:
        neighbour = provider.companies[1 - actor.company]
        near = rows_of_company(db, neighbour.client)
    for company in world.companies_of(actor):
        for case in CASES:
            if needs(actor.rol, *case) is None:
                continue
            # Lo que no depende de un cliente se hace una sola vez.
            if case[1] in (None, TECNICO) and company is not provider.companies[0]:
                continue
            perform(world, db, device, actor, case, company=company)
    assert rows_of(db, other.id) == before
    assert rows_of(db, provider.id) != mine
    if neighbour:
        assert rows_of_company(db, neighbour.client) == near


def rows_of_company(db, client_id):
    db.rollback()
    queries = {
        "cliente_empresarial": "SELECT * FROM cliente_empresarial WHERE id = :id",
        "ruc": "SELECT * FROM ruc WHERE cliente_empresarial_id = :id ORDER BY id",
        "direccion_ruc": "SELECT d.* FROM direccion_ruc d JOIN ruc r ON r.id = d.ruc_id"
        " WHERE r.cliente_empresarial_id = :id ORDER BY d.id",
        "usuario": "SELECT * FROM usuario WHERE cliente_empresarial_id = :id"
        " ORDER BY id",
        "usuario_direccion": "SELECT * FROM usuario_direccion"
        " WHERE cliente_empresarial_id = :id ORDER BY id",
        "conversacion": "SELECT * FROM conversacion WHERE cliente_empresarial_id = :id"
        " ORDER BY id",
        "incidencia": "SELECT * FROM incidencia WHERE cliente_empresarial_id = :id"
        " ORDER BY id",
        "mensaje": "SELECT m.* FROM mensaje m JOIN conversacion v"
        " ON v.id = m.conversacion_id WHERE v.cliente_empresarial_id = :id ORDER BY m.id",
    }
    return {k: db.execute(text(q), {"id": client_id}).all() for k, q in queries.items()}


# --- Lo que se escribe dentro de la petición ---


@those_who_manage
def test_an_address_of_others_cannot_be_used(world, db, actor):
    """El registro es propio, pero la dirección indicada no: como si no existiera."""
    device = world.device(actor)
    company = world.providers[actor.provider].companies[
        1 if actor.company is None else actor.company
    ]
    worker = company.accounts[TRABAJADOR]
    person = {"nombres": "Ana", "apellidos": "Peña"}
    beyond = [
        c.main_address
        for p in world.providers.values()
        for c in p.companies
        if c is not company
    ]
    assert len(beyond) == 3
    before = everything(db)

    def requests(address):
        path = f"/users/{worker}"
        yield (
            "POST",
            f"/clients/{company.client}/workers",
            person | {"direccion_principal_id": address},
        )
        yield "PUT", path + "/addresses", {"principal_id": address, "adicionales": []}
        yield (
            "PUT",
            path + "/addresses",
            {"principal_id": company.main_address, "adicionales": [address]},
        )

    for address in beyond:
        for theirs, nobody in zip(requests(address), requests(MISSING), strict=True):
            answer = device.call(*theirs)
            assert answer.status_code in (403, 404, 409), (theirs, answer.text)
            assert answer.content == device.call(*nobody).content
    assert everything(db) == before

    deactivate(db, "usuario", worker)
    before = everything(db)
    path = f"/users/{worker}/reactivate"
    nobody = device.call("POST", path, {"direccion_principal_id": MISSING})
    for address in beyond:
        answer = device.call("POST", path, {"direccion_principal_id": address})
        assert answer.status_code in (403, 404, 409)
        assert answer.content == nobody.content
    assert everything(db) == before


@pytest.mark.parametrize(
    "actor", [a for a in ACTORS if a.rol in (JEFE, TRABAJADOR)], ids=str
)
def test_a_report_cannot_mention_a_ruc_or_a_person_of_others(world, db, actor):
    device = world.device(actor)
    own = world.companies_of(actor)[0]
    operation = ("POST", "/incidents")
    before = everything(db)

    def send(**changes):
        method, path, body = world.request(actor, operation, None)
        return device.call(method, path, body | changes)

    others = [c for p in world.providers.values() for c in p.companies if c is not own]
    people = [id for c in others for id in (*c.actors.values(), *c.accounts.values())]
    # Dentro de su empresa, tampoco otro jefe ni, para un trabajador, nadie más.
    people.append(own.accounts[JEFE])
    if actor.rol == TRABAJADOR:
        people += [own.actors[JEFE], own.accounts[TRABAJADOR]]
    for field, ids in (
        ("ruc_id", [ruc for c in others for ruc in c.rucs]),
        ("usuario_afectado_id", people),
    ):
        nobody = send(**{field: MISSING})
        assert nobody.status_code in (403, 409)
        for id in ids:
            answer = send(**{field: id})
            assert (answer.status_code, answer.content) == (
                nobody.status_code,
                nobody.content,
            ), (field, id)
    assert everything(db) == before


@pytest.mark.parametrize("whose", ["otra proveedora", "otro cliente"])
@those_who_manage
def test_fields_added_by_hand_change_nothing(world, db, actor, whose):
    """No se puede elegir la organización, el rol ni el estado de lo que se crea."""
    device = world.device(actor)
    provider = world.providers[actor.provider]
    company = world.companies_of(actor)[-1]
    if whose == "otra proveedora":
        provider = world.providers["B" if actor.provider == "A" else "A"]
        decoy = provider.companies[0]
    else:
        (decoy,) = (c for c in provider.companies if c is not company)
    added = {
        "empresa_proveedora_id": provider.id,
        "cliente_empresarial_id": decoy.client,
        "ruc_id": decoy.main_ruc,
        "usuario_id": decoy.accounts[TRABAJADOR],
        "activo": False,
        "estado": False,
        "debe_cambiar_contrasena": False,
        "contrasena_hash": "x",
    }
    same_id = {"clients": decoy.client, "rucs": decoy.ruc, "addresses": decoy.address}
    tried = 0
    for case in CASES:
        (method, path), _ = case
        if method == "GET" or needs(actor.rol, *case) is None:
            continue
        fields = dict(added)
        fields["id"] = same_id.get(path.split("/")[1], decoy.accounts[TRABAJADOR])
        if path != "/permissions":  # Allí, rol es un campo propio de la petición.
            fields["rol"] = ADMIN
        # perform() comprueba qué filas cambian, con qué valores y a quién pertenecen.
        perform(world, db, device, actor, case, company=company, added=fields)
        tried += 1
    assert tried == {ADMIN: 48, TECNICO: 37, JEFE: 12}[actor.rol]


# --- Sesiones ---


@everyone
def test_the_session_of_another_person_cannot_be_closed(world, db, actor):
    device = world.device(actor)
    for other in ACTORS:
        if other == actor:
            continue
        world.device(other)
        (theirs,) = sessions_of(db, world.id_of(other))
        path = "/auth/sessions/{}/close"
        answer = device.call("POST", path.format(theirs.identificador))
        nobody = device.call("POST", path.format(uuid4()))
        assert answer.status_code == 404
        assert answer.content == nobody.content
    assert device.call("POST", "/auth/sessions/close-others").status_code == 204
    for person in ACTORS:
        (session,) = sessions_of(db, world.id_of(person))
        assert session.motivo_revocacion is None, person


def test_nothing_is_left_out_of_the_comparisons():
    """Una tabla o una operación nueva deben añadirse aquí."""
    assert set(OWNED) == set(Base.metadata.tables)
    assert {operation for operation, _ in CASES} == set(ACCESS)
