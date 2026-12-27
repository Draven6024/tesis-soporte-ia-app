"""Ver y cerrar las sesiones propias, por HTTP y con PostgreSQL real."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from api_tools import MOVIL, PC, code, let_time_pass, sessions_of, update
from integrity_tools import email, wait_until_blocked
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import ApiSettings
from app.models import Rol
from app.services import sessions

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
LIST = "/auth/sessions"


def listed(device, **params):
    query = "&".join(f"{k}={v}" for k, v in params.items())
    response = device.call("GET", f"{LIST}?{query}")
    assert response.status_code == 200
    return response.json()


def close(device, session_id):
    return device.call("POST", f"{LIST}/{session_id}/close")


def current_id(device):
    (own,) = [s["id"] for s in listed(device)["elementos"] if s["actual"]]
    return own


@pytest.mark.parametrize("rol", Rol)
def test_everyone_sees_only_their_own_sessions(connect, people, db, rol):
    for other in Rol:
        connect(MOVIL, email(other))
    browser = connect(PC, email(rol), mantener_sesion=True, dispositivo_info="Oficina")

    page = listed(browser)

    assert (page["total"], page["pagina"], page["por_pagina"]) == (2, 1, 20)
    phone_row, browser_row = sessions_of(db, people[rol])
    first, second = page["elementos"]
    assert first == {
        "id": str(browser_row.identificador),
        "actual": True,
        "tipo_dispositivo": "PC",
        "dispositivo_info": "Oficina",
        "ip_creacion": "127.0.0.1",
        "mantener_sesion": True,
        "fecha_creacion": first["fecha_creacion"],
        "fecha_ultima_actividad": first["fecha_ultima_actividad"],
        "fecha_expiracion": first["fecha_expiracion"],
    }
    created = datetime.fromisoformat(first["fecha_creacion"])
    assert created == browser_row.fecha_creacion
    assert datetime.fromisoformat(first["fecha_expiracion"]) - created == timedelta(30)
    assert (second["id"], second["actual"]) == (str(phone_row.identificador), False)


def test_closed_and_expired_sessions_are_not_listed(connect, people, db):
    connect(MOVIL).call("POST", "/auth/logout")
    connect(MOVIL)
    kept = connect(PC, mantener_sesion=True)
    let_time_pass(db, timedelta(hours=2))
    # La vencida sigue sin cerrar en la base: nadie la ha usado desde entonces.
    assert [s.fecha_revocacion is None for s in sessions_of(db, people[JEFE])] == [
        False,
        True,
        True,
    ]

    assert [s["id"] for s in listed(kept)["elementos"]] == [current_id(kept)]

    let_time_pass(db, timedelta(days=29))
    recent = connect(MOVIL)
    assert listed(recent)["total"] == 2
    let_time_pass(db, timedelta(hours=22))
    # Ahora también ha terminado el plazo máximo de la que se mantenía.
    assert listed(connect(MOVIL))["total"] == 1


def test_the_current_session_goes_first_and_pages_do_not_repeat(connect, people, db):
    current = connect(MOVIL)
    for _ in range(4):
        connect(MOVIL)
    ids = [str(s.identificador) for s in sessions_of(db, people[JEFE])]
    # Todas las demás son más recientes que la actual, también después de consultarla.
    update(
        db,
        "UPDATE sesion_usuario SET fecha_ultima_actividad ="
        " fecha_ultima_actividad + interval '1 hour' WHERE identificador <> :id",
        id=ids[0],
    )

    pages = [listed(current, pagina=n, por_pagina=2) for n in (1, 2, 3, 4)]

    assert [s["id"] for p in pages for s in p["elementos"]] == [ids[0], *ids[:0:-1]]
    assert [len(p["elementos"]) for p in pages] == [2, 2, 1, 0]
    assert {p["total"] for p in pages} == {5}


@pytest.mark.parametrize(
    "query", ["pagina=0", "pagina=100001", "por_pagina=0", "por_pagina=101", "pagina=x"]
)
def test_invalid_pages_are_refused(connect, query):
    response = connect(MOVIL).call("GET", f"{LIST}?{query}")
    assert code(response) == (422, "DATOS_INVALIDOS")


def test_closing_a_device_only_affects_that_one(connect, people, db):
    current, lost, other = connect(PC), connect(MOVIL), connect(MOVIL)

    assert close(current, current_id(lost)).status_code == 204

    assert code(lost.me()) == (401, "SESION_INVALIDA")
    assert lost.refresh().status_code == 401
    assert current.me().status_code == other.me().status_code == 200
    motives = [s.motivo_revocacion for s in sessions_of(db, people[JEFE])]
    assert motives == [None, "LOGOUT", None]
    # Repetirlo no cambia nada.
    assert code(close(current, uuid4())) == (404, "SESION_NO_ENCONTRADA")


def test_nobody_can_close_the_session_of_another_person(connect):
    victim = connect(MOVIL, email(TRABAJADOR))
    target = current_id(victim)

    for rol in (ADMIN, TECNICO, JEFE):
        attacker = connect(MOVIL, email(rol))
        foreign, unknown = close(attacker, target), close(attacker, uuid4())
        # No se puede distinguir una sesión ajena de una inexistente.
        assert code(foreign) == (404, "SESION_NO_ENCONTRADA")
        assert foreign.content == unknown.content
        assert attacker.call("POST", f"{LIST}/close-others").status_code == 204
    assert victim.me().status_code == 200


def test_the_current_session_is_closed_with_logout(connect):
    device = connect(PC)
    assert code(close(device, current_id(device))) == (409, "SESION_ACTUAL")
    assert device.me().status_code == 200


def test_closing_the_others_keeps_the_current_one(connect, people, db):
    others = [connect(MOVIL), connect(PC)]
    current = connect(PC)

    assert current.call("POST", f"{LIST}/close-others").status_code == 204

    assert [d.me().status_code for d in others] == [401, 401]
    assert current.refresh().status_code == 200
    assert listed(current)["total"] == 1
    motives = [s.motivo_revocacion for s in sessions_of(db, people[JEFE])]
    assert motives == ["LOGOUT", "LOGOUT", None]


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", ""), ("POST", f"/{uuid4()}/close"), ("POST", "/close-others")],
)
def test_a_temporary_password_does_not_give_access(connect, people, db, method, path):
    device = connect(MOVIL)
    update(
        db,
        "UPDATE usuario SET debe_cambiar_contrasena = true WHERE id = :id",
        id=people[JEFE],
    )
    assert code(device.call(method, LIST + path)) == (403, "CONTRASENA_TEMPORAL")


def _run_while_held(engine, query, values, operation):
    """Ejecuta la operación mientras otra transacción tiene ocupada una fila."""
    with ThreadPoolExecutor(1) as executor, Session(engine) as holder:
        holder.execute(text(query), values)
        return executor.submit(operation).result(timeout=30)


HOLD_USER = "SELECT 1 FROM usuario WHERE id = :id FOR UPDATE"
HOLD_SESSION = "SELECT 1 FROM sesion_usuario WHERE identificador = :id FOR UPDATE"


def test_a_busy_row_is_reported_and_nothing_is_closed(
    connect, migrated_engine, people, db, monkeypatch
):
    current, other = connect(PC), connect(MOVIL)
    target = current_id(other)
    monkeypatch.setattr(sessions, "SESSION_WAIT", 0.3)

    for query, id, operation in (
        (HOLD_SESSION, target, lambda: close(current, target)),
        (
            HOLD_SESSION,
            target,
            lambda: current.call("POST", f"{LIST}/close-others"),
        ),
        (
            HOLD_USER,
            people[JEFE],
            lambda: current.call("POST", f"{LIST}/close-others"),
        ),
    ):
        response = _run_while_held(migrated_engine, query, {"id": id}, operation)
        assert code(response) == (503, "CUENTA_OCUPADA")

    assert all(s.fecha_revocacion is None for s in sessions_of(db, people[JEFE]))
    assert current.call("POST", f"{LIST}/close-others").status_code == 204


def test_a_login_in_progress_is_also_closed(connect, migrated_engine, people, db):
    """Una sesión que se abre a la vez no puede quedar abierta sin que nadie lo sepa."""
    current = connect(PC)
    with ThreadPoolExecutor(1) as executor, Session(migrated_engine) as login:
        sessions.open_session(
            login,
            ApiSettings().jwt_secret,
            people[JEFE],
            tipo_dispositivo=sessions.TipoDispositivo.MOVIL,
        )
        closing = executor.submit(current.call, "POST", f"{LIST}/close-others")
        wait_until_blocked(migrated_engine, "", closing)
        login.commit()
        assert closing.result(timeout=30).status_code == 204

    assert [s.motivo_revocacion for s in sessions_of(db, people[JEFE])] == [
        None,
        "LOGOUT",
    ]


@pytest.mark.parametrize("one", [True, False], ids=["una", "todas"])
def test_a_session_closed_meanwhile_cannot_close_the_others(
    connect, migrated_engine, people, db, one
):
    """Quien pierde la sesión mientras espera ya no puede cerrar las demás."""
    current, other = connect(PC), connect(MOVIL)
    path = f"{LIST}/{current_id(other)}/close" if one else f"{LIST}/close-others"
    with ThreadPoolExecutor(1) as executor, Session(migrated_engine) as holder:
        holder.execute(text(HOLD_USER), {"id": people[JEFE]})
        closing = executor.submit(current.call, "POST", path)
        wait_until_blocked(migrated_engine, "", closing)
        holder.execute(
            text(
                "UPDATE sesion_usuario SET fecha_revocacion = now(),"
                " motivo_revocacion = 'ADMINISTRATIVA' WHERE tipo_dispositivo = 'PC'"
            )
        )
        holder.commit()
        assert code(closing.result(timeout=30)) == (401, "SESION_INVALIDA")

    assert other.me().status_code == 200
