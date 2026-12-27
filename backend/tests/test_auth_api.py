"""Autenticación por HTTP, con PostgreSQL real. Todas las claves son ficticias."""

import asyncio
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie

import httpx
import pytest
from fastapi.routing import APIRoute
from integrity_tools import CURRENT, CURRENT_HASH, NEW, USERNAMES, WRONG, email
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.api import auth
from app.api.security import (
    CurrentUser,
    DatabaseSession,
    allow_temporary_password,
    require_user,
)
from app.core.config import ApiSettings
from app.core.passwords import hash_password, verify_password
from app.core.tokens import ACCESS_LIFETIME
from app.main import create_app
from app.models import RegistroActividad, Rol, SesionUsuario, Usuario
from app.services import authentication, reservations, sessions

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
HOUR = timedelta(hours=1)
PC, MOVIL = "PC", "MOVIL"
every_device = pytest.mark.parametrize("device", [PC, MOVIL])

WEB = "https://web.example"
WEB_HEADERS = {"Origin": WEB, "X-Soporte-Web": "1"}


@pytest.fixture
def app(migrated_engine, people):
    """La API real, conectada a la base de pruebas."""
    app = create_app(ApiSettings(web_origins=WEB))
    app.state.engine = migrated_engine

    @app.get("/prueba")
    def protected(current: CurrentUser):
        return {"usuario": current.access.usuario_id}

    return app


class Client:
    """Envía peticiones a la API sin abrir un servidor, y conserva las cookies."""

    def __init__(self, app, address="127.0.0.1"):
        # Si un error saliera de la API, este transporte lo lanzaría en la prueba.
        self.transport = httpx.ASGITransport(app=app, client=(address, 1))
        self.cookies, self.headers = httpx.Cookies(), {}

    def request(self, method, path, *, headers=None, **content):
        async def send():
            async with httpx.AsyncClient(
                transport=self.transport,
                base_url="https://api.example",
                cookies=self.cookies,
                headers=self.headers,
            ) as client:
                response = await client.request(
                    method, path, headers=headers, **content
                )
                self.cookies = client.cookies
                return response

        return asyncio.run(send())


class Device:
    """Un navegador o un teléfono: recuerda sus tokens como lo haría la aplicación."""

    def __init__(self, app, kind):
        self.kind = kind
        self.http = Client(app)
        self.headers = WEB_HEADERS if kind == PC else {}
        self.access = self.refresh_token = None

    def call(self, method, path, body=None, **headers):
        auth = {"Authorization": f"Bearer {self.access}"} if self.access else {}
        return self.http.request(
            method, path, json=body, headers=self.headers | auth | headers
        )

    def _remember(self, response):
        if response.status_code == 200:
            self.access = response.json()["access_token"]
            self.refresh_token = response.json().get("refresh_token")
        return response

    def login(self, identifier=email(JEFE), password=CURRENT, **options):
        body = credentials(identifier, password, self.kind) | options
        return self._remember(self.call("POST", "/auth/login", body))

    def refresh(self):
        body = {"refresh_token": self.refresh_token} if self.kind == MOVIL else None
        return self._remember(self.call("POST", "/auth/refresh", body))

    def change_password(self, current=CURRENT, new=NEW):
        body = {
            "contrasena_actual": current.get_secret_value(),
            "contrasena_nueva": new.get_secret_value(),
        }
        return self.call("POST", "/auth/password", body)

    def me(self):
        return self.call("GET", "/auth/me")

    @property
    def cookie(self):
        return self.http.cookies.get("refresh_token")


def credentials(identifier, password, kind):
    return {
        "identificador": identifier,
        "contrasena": password.get_secret_value(),
        "tipo_dispositivo": kind,
    }


@pytest.fixture
def connect(app):
    """Abre un dispositivo con la sesión iniciada."""

    def _connect(kind, **options):
        device = Device(app, kind)
        assert device.login(**options).status_code == 200
        return device

    return _connect


@pytest.fixture
def db(migrated_engine):
    """Otra conexión: solo ve lo que ya está confirmado."""
    with Session(migrated_engine) as session:
        yield session


def sessions_of(db, user_id):
    db.rollback()
    query = select(SesionUsuario).filter_by(usuario_id=user_id)
    return db.scalars(query.order_by(SesionUsuario.id)).all()


def user_of(db, user_id):
    db.rollback()
    return db.get_one(Usuario, user_id)


def update(db, query, **values):
    db.rollback()
    db.execute(text(query), values)
    db.commit()


def let_time_pass(db, elapsed):
    update(
        db,
        "UPDATE sesion_usuario SET fecha_creacion = fecha_creacion - :t,"
        " fecha_expiracion = fecha_expiracion - :t,"
        " fecha_ultima_actividad = fecha_ultima_actividad - :t",
        t=elapsed,
    )


def code(response):
    return response.status_code, response.json()["codigo"]


def cookie_attributes(response):
    (header,) = response.headers.get_list("set-cookie")
    return SimpleCookie(header)["refresh_token"]


# --- Recorrido completo ---


@every_device
@pytest.mark.parametrize("rol", Rol)
def test_the_whole_journey(app, people, db, device, rol):
    device = Device(app, device)

    login = device.login(USERNAMES.get(rol, email(rol)))
    assert login.status_code == 200
    assert login.json()["token_type"] == "bearer"
    assert login.json()["expires_in"] == 15 * 60
    assert login.json()["debe_cambiar_contrasena"] is False

    me = device.me()
    assert me.json() == {
        "id": people[rol],
        "rol": rol,
        "nombres": "Ana María",
        "apellidos": "Peña Ñahui",
        "correo": email(rol),
        "nombre_usuario": USERNAMES.get(rol),
        "debe_cambiar_contrasena": False,
    }
    first = device.refresh_token or device.cookie
    renewed = device.refresh()
    assert renewed.status_code == 200
    assert renewed.json()["sesion_expira"] == login.json()["sesion_expira"]
    assert (device.refresh_token or device.cookie) != first
    assert device.call("POST", "/auth/activity").status_code == 204
    assert device.call("GET", "/prueba").json() == {"usuario": people[rol]}

    assert device.call("POST", "/auth/logout").status_code == 204
    assert code(device.me()) == (401, "SESION_INVALIDA")
    assert device.refresh().status_code == 401
    (row,) = sessions_of(db, people[rol])
    assert (row.tipo_dispositivo, row.motivo_revocacion) == (device.kind, "LOGOUT")


def test_saves_the_device_and_the_address(app, people, db):
    phone, browser = Device(app, MOVIL), Device(app, PC)
    phone.http = Client(app, address="203.0.113.7")
    browser.http = Client(app, address="desconocida")
    phone.login(dispositivo_info="Teléfono de Ana")
    browser.http.headers["User-Agent"] = "Navegador"
    browser.login()

    first, second = sessions_of(db, people[JEFE])
    assert (first.dispositivo_info, str(first.ip_creacion)) == (
        "Teléfono de Ana",
        "203.0.113.7",
    )
    # La dirección de la segunda no es válida y se omite, sin impedir el acceso.
    assert (second.dispositivo_info, second.ip_creacion) == ("Navegador", None)


def test_logout_only_closes_the_current_device(connect):
    browser, phone = connect(PC), connect(MOVIL)

    browser.call("POST", "/auth/logout")

    assert browser.me().status_code == 401
    assert phone.me().status_code == 200


# --- Contraseña temporal ---


@every_device
def test_a_temporary_password_blocks_everything_else(app, people, db, device):
    update(
        db,
        "UPDATE usuario SET debe_cambiar_contrasena = true WHERE id = :id",
        id=people[TRABAJADOR],
    )
    device, name = Device(app, device), USERNAMES[TRABAJADOR]
    assert device.login(name).json()["debe_cambiar_contrasena"] is True

    assert code(device.call("GET", "/prueba")) == (403, "CONTRASENA_TEMPORAL")
    # Lo imprescindible sí funciona, y renovar no permite saltarse la restricción.
    assert device.me().json()["debe_cambiar_contrasena"] is True
    assert device.call("POST", "/auth/activity").status_code == 204
    assert device.refresh().status_code == 200
    assert code(device.call("GET", "/prueba")) == (403, "CONTRASENA_TEMPORAL")
    assert code(device.change_password(new=CURRENT)) == (400, "CONTRASENA_REPETIDA")

    assert device.change_password().status_code == 204
    assert device.me().status_code == 401
    assert device.login(name, NEW).json()["debe_cambiar_contrasena"] is False
    assert device.call("GET", "/prueba").status_code == 200


def test_the_restriction_applies_to_sessions_already_open(connect, people, db):
    device = connect(MOVIL)
    assert device.call("GET", "/prueba").status_code == 200

    update(
        db,
        "UPDATE usuario SET debe_cambiar_contrasena = true WHERE id = :id",
        id=people[JEFE],
    )

    assert device.call("GET", "/prueba").status_code == 403


# Únicos endpoints sin sesión y únicos que admiten una contraseña temporal. Añadir otro
# exige escribirlo aquí: nadie puede dejar un endpoint abierto por olvido.
PUBLIC = {"/health", "/auth/login", "/auth/refresh"}
ANY_PASSWORD = {"/auth/logout", "/auth/activity", "/auth/me", "/auth/password"}


def test_every_other_endpoint_requires_a_definitive_password():
    def dependencies(dependant):
        for child in dependant.dependencies:
            yield child.call
            yield from dependencies(child)

    def routes(router):
        for route in router.routes:
            if isinstance(route, APIRoute):
                yield route
            elif hasattr(route, "original_router"):
                yield from routes(route.original_router)

    found = {"public": set(), "any": set()}
    app = create_app(ApiSettings())
    for route in routes(app.router):
        used = set(dependencies(route.dependant))
        if require_user in used:
            continue
        kind = "any" if allow_temporary_password in used else "public"
        found[kind].add(route.path)

    assert found == {"public": PUBLIC, "any": ANY_PASSWORD}


def test_protected_endpoints_reject_requests_without_a_session(app):
    client = Client(app)
    for headers in ({}, {"Authorization": "Bearer x"}, {"Authorization": "Basic eA=="}):
        for method, path in (
            ("GET", "/prueba"),
            ("GET", "/auth/me"),
            ("POST", "/auth/activity"),
            ("POST", "/auth/logout"),
        ):
            response = client.request(method, path, headers=headers)
            assert code(response) == (401, "SESION_INVALIDA")
            assert response.headers["www-authenticate"] == "Bearer"


# --- Un solo canal para el token de renovación ---


@pytest.mark.parametrize("keep", [False, True])
def test_a_browser_only_receives_the_token_in_a_protected_cookie(app, keep):
    device = Device(app, PC)
    for response in (device.login(mantener_sesion=keep), device.refresh()):
        cookie = cookie_attributes(response)
        assert cookie.value.count(".") == 2
        assert cookie["httponly"] is True
        assert cookie["secure"] is True
        assert cookie["samesite"].lower() == "strict"
        assert cookie["path"] == "/auth"
        assert cookie["domain"] == ""
        assert cookie["max-age"] == ""
        if keep:
            # Dura lo mismo que la sesión; renovar no la alarga.
            expires = parsedate_to_datetime(cookie["expires"])
            ends = datetime.fromisoformat(response.json()["sesion_expira"])
            assert abs(expires - ends) < timedelta(seconds=2)
        else:
            assert cookie["expires"] == ""
        assert "refresh_token" not in response.json()
        assert cookie.value not in response.text


def test_a_phone_only_receives_the_token_in_the_json(app):
    device = Device(app, MOVIL)
    for response in (device.login(), device.refresh()):
        assert response.json()["refresh_token"].count(".") == 2
        assert "set-cookie" not in response.headers


def test_only_a_browser_can_keep_the_session(app, people, db):
    response = Device(app, MOVIL).login(mantener_sesion=True)

    assert code(response) == (422, "DATOS_INVALIDOS")
    assert sessions_of(db, people[JEFE]) == []


# --- CSRF y origen ---

UNTRUSTED = {
    "sin nada": {},
    "sin cabecera propia": {"Origin": WEB},
    "cabecera propia incorrecta": {"Origin": WEB, "X-Soporte-Web": "0"},
    "sin origen": {"X-Soporte-Web": "1"},
    "otro sitio": WEB_HEADERS | {"Origin": "https://malo.example"},
    "origen nulo": WEB_HEADERS | {"Origin": "null"},
    "origen vacío": WEB_HEADERS | {"Origin": ""},
    "subdominio": WEB_HEADERS | {"Origin": "https://x.web.example"},
    "prefijo": WEB_HEADERS | {"Origin": "https://web.example.malo.example"},
    "sin cifrar": WEB_HEADERS | {"Origin": "http://web.example"},
    "otro puerto": WEB_HEADERS | {"Origin": "https://web.example:8443"},
}


@pytest.mark.parametrize("headers", UNTRUSTED.values(), ids=UNTRUSTED)
def test_other_pages_cannot_log_in_or_renew(connect, app, people, db, headers):
    device = connect(PC)
    before = sessions_of(db, people[JEFE])[0].refresh_token_hash

    device.headers = headers
    assert code(device.refresh()) == (403, "ORIGEN_NO_AUTORIZADO")
    stranger = Device(app, PC)
    stranger.headers = headers
    for password in (CURRENT, WRONG):
        response = stranger.login(password=password)
        assert code(response) == (403, "ORIGEN_NO_AUTORIZADO")
        assert "set-cookie" not in response.headers

    # No cambió nada: ni el token, ni las sesiones, ni el contador de intentos.
    (row,) = sessions_of(db, people[JEFE])
    assert (row.refresh_token_hash, row.fecha_revocacion) == (before, None)
    assert user_of(db, people[JEFE]).intentos_fallidos == 0
    device.headers = WEB_HEADERS
    assert device.refresh().status_code == 200


def test_the_cookie_alone_gives_no_access(connect):
    device = connect(PC)
    device.access = None

    for method, path in (("GET", "/prueba"), ("POST", "/auth/logout")):
        assert device.call(method, path).status_code == 401


def test_without_configured_origins_only_phones_work(app):
    app.state.settings = ApiSettings()

    assert code(Device(app, PC).login()) == (403, "ORIGEN_NO_AUTORIZADO")
    assert Device(app, MOVIL).login().status_code == 200


# --- Declarar otro tipo de dispositivo ---

BROWSER_SIGNS = {
    "nuestra web": WEB_HEADERS,
    "otro sitio": {"Origin": "https://malo.example"},
    "origen nulo": {"Origin": "null"},
    "sin origen": {"Sec-Fetch-Site": "same-origin"},
    "cookie": {"Cookie": "refresh_token=x"},
}


@pytest.mark.parametrize("headers", BROWSER_SIGNS.values(), ids=BROWSER_SIGNS)
def test_a_browser_cannot_pretend_to_be_a_phone(connect, app, people, db, headers):
    phone = connect(MOVIL)
    before = [row.refresh_token_hash for row in sessions_of(db, people[JEFE])]

    pretender = Device(app, MOVIL)
    pretender.headers = headers
    response = pretender.login()
    assert code(response) == (403, "ORIGEN_NO_AUTORIZADO")
    assert "refresh_token" not in response.text
    # Tampoco puede renovar el token de un teléfono.
    pretender.refresh_token = phone.refresh_token
    assert code(pretender.refresh()) == (403, "ORIGEN_NO_AUTORIZADO")

    assert [r.refresh_token_hash for r in sessions_of(db, people[JEFE])] == before
    assert phone.refresh().status_code == 200


def test_a_token_only_works_through_the_channel_of_its_session(
    connect, app, people, db
):
    browser, phone = connect(PC), connect(MOVIL)

    # El token de la cookie, enviado en el JSON como si fuera de un teléfono.
    pretend_phone = Device(app, MOVIL)
    pretend_phone.refresh_token = browser.cookie
    response = pretend_phone.refresh()
    assert code(response) == (401, "SESION_INVALIDA")
    # El token de un teléfono, enviado en la cookie.
    pretend_browser = Device(app, PC)
    pretend_browser.http.cookies.set("refresh_token", phone.refresh_token)
    response = pretend_browser.refresh()
    assert code(response) == (401, "SESION_INVALIDA")
    assert "set-cookie" not in response.headers

    # Las sesiones legítimas no se han visto afectadas.
    assert browser.refresh().status_code == 200
    assert phone.refresh().status_code == 200
    assert db.scalars(select(RegistroActividad)).all() == []


def test_reuse_is_detected_even_through_the_other_channel(connect, app, people, db):
    browser = connect(PC)
    stolen = browser.cookie
    browser.refresh()

    thief = Device(app, MOVIL)
    thief.refresh_token = stolen
    assert thief.refresh().status_code == 401

    (row,) = sessions_of(db, people[JEFE])
    assert row.motivo_revocacion == "TOKEN_REUTILIZADO"


# --- Borrar la cookie ---


@pytest.mark.parametrize("action", ["logout", "password"])
def test_the_cookie_is_deleted(connect, action):
    device = connect(PC, mantener_sesion=True)
    assert device.cookie

    if action == "logout":
        response = device.call("POST", "/auth/logout")
    else:
        response = device.change_password()

    assert response.status_code == 204
    cookie = cookie_attributes(response)
    # Solo se borra si coincide la ruta; los demás atributos se conservan.
    assert (cookie.value, cookie["max-age"], cookie["path"]) == ("", "0", "/auth")
    assert (cookie["httponly"], cookie["secure"]) == (True, True)
    assert cookie["samesite"].lower() == "strict"
    assert device.cookie is None


@pytest.mark.parametrize("action", ["logout", "password"])
def test_a_phone_receives_no_cookie_to_delete(connect, action):
    device = connect(MOVIL)
    if action == "logout":
        response = device.call("POST", "/auth/logout")
    else:
        response = device.change_password()

    assert response.status_code == 204
    assert "set-cookie" not in response.headers


# --- Rechazos que se guardan ---


@every_device
def test_failed_attempts_are_saved_and_block(app, people, db, device):
    device = Device(app, device)
    for number in range(1, 6):
        assert device.login(password=WRONG).status_code == 401
        assert user_of(db, people[JEFE]).intentos_fallidos == number

    assert user_of(db, people[JEFE]).bloqueado_hasta is not None
    assert device.login().status_code == 401
    assert sessions_of(db, people[JEFE]) == []


def test_every_refused_login_looks_the_same(app, people, db):
    update(db, "UPDATE usuario SET estado = false WHERE id = :id", id=people[TECNICO])
    update(
        db,
        "UPDATE usuario SET bloqueado_hasta = now() + interval '5 min' WHERE id = :id",
        id=people[ADMIN],
    )
    device = Device(app, MOVIL)

    responses = [
        device.login("nadie@a.example"),
        device.login("nadie"),
        device.login("con\x00nulo"),
        device.login(password=WRONG),
        device.login(email(TECNICO)),
        device.login(email(ADMIN)),
    ]

    assert code(responses[0]) == (401, "CREDENCIALES_INVALIDAS")
    assert len({(r.status_code, r.content, str(r.headers)) for r in responses}) == 1


@every_device
def test_a_reused_token_closes_the_session_and_is_recorded_once(
    connect, app, people, db, device
):
    device, other = connect(device), connect(MOVIL)
    thief = Device(app, device.kind)
    thief.refresh_token = device.refresh_token
    if device.kind == PC:
        thief.http.cookies.set("refresh_token", device.cookie)
    device.refresh()

    for _ in range(2):
        assert code(thief.refresh()) == (401, "SESION_INVALIDA")

    first, second = sessions_of(db, people[JEFE])
    assert first.motivo_revocacion == "TOKEN_REUTILIZADO"
    assert second.fecha_revocacion is None
    (record,) = db.scalars(select(RegistroActividad)).all()
    assert (record.accion, record.entidad_id) == ("TOKEN_REUTILIZADO", first.id)
    assert device.me().status_code == 401
    assert other.me().status_code == 200


def test_simultaneous_renewals_give_a_single_token(connect, app, people, db):
    phone = connect(MOVIL)
    copies = []
    for _ in range(2):
        copy = Device(app, MOVIL)
        copy.refresh_token = phone.refresh_token
        copies.append(copy)

    with ThreadPoolExecutor(2) as executor:
        statuses = sorted(
            r.status_code for r in executor.map(lambda c: c.refresh(), copies)
        )

    assert statuses == [200, 401]
    (row,) = sessions_of(db, people[JEFE])
    assert row.motivo_revocacion == "TOKEN_REUTILIZADO"


@pytest.mark.parametrize("operation", ["me", "refresh"])
def test_an_expired_session_is_saved_as_closed(connect, people, db, operation):
    device = connect(PC)
    let_time_pass(db, 2 * HOUR)

    assert code(getattr(device, operation)()) == (401, "SESION_INVALIDA")

    (row,) = sessions_of(db, people[JEFE])
    assert row.motivo_revocacion == "EXPIRADA"


def test_a_suspended_account_loses_access_immediately(connect, people, db):
    device = connect(MOVIL)
    update(db, "UPDATE usuario SET estado = false WHERE id = :id", id=people[JEFE])

    assert device.me().status_code == 401
    assert device.refresh().status_code == 401


# --- Actividad ---


@every_device
def test_renewing_does_not_count_as_activity(connect, people, db, device):
    device = connect(device)
    for _ in range(3):
        let_time_pass(db, HOUR / 2)
        before = sessions_of(db, people[JEFE])[0].fecha_ultima_actividad
        assert device.refresh().status_code == 200
        assert sessions_of(db, people[JEFE])[0].fecha_ultima_actividad == before

    let_time_pass(db, HOUR / 2)

    assert device.refresh().status_code == 401
    assert device.me().status_code == 401


@pytest.mark.parametrize(
    ("method", "path"), [("POST", "/auth/activity"), ("GET", "/prueba")]
)
def test_personal_requests_restart_the_counter(connect, db, method, path):
    device = connect(PC)
    for _ in range(3):
        let_time_pass(db, 1.5 * HOUR)
        assert device.call(method, path).is_success

    let_time_pass(db, 2 * HOUR)
    assert device.call(method, path).status_code == 401


# --- Cambiar la contraseña ---


def test_changing_the_password_closes_every_device(connect, app):
    browser, phone = connect(PC), connect(MOVIL)

    assert browser.change_password().status_code == 204

    for device in (browser, phone):
        assert device.me().status_code == 401
        assert device.refresh().status_code == 401
    assert phone.login().status_code == 401
    assert phone.login(password=NEW).status_code == 200


def test_rejected_changes_modify_nothing(connect, people, db):
    device = connect(PC)
    weak = device.change_password(new=SecretStr("corta"))
    assert code(weak) == (400, "CONTRASENA_NO_CUMPLE")
    assert "al menos 8 caracteres" in weak.json()["detail"]
    repeated = device.change_password(new=CURRENT)
    assert code(repeated) == (400, "CONTRASENA_REPETIDA")
    for _ in range(6):
        wrong = device.change_password(current=WRONG)
        assert code(wrong) == (400, "CONTRASENA_ACTUAL_INCORRECTA")
        assert "set-cookie" not in wrong.headers

    user = user_of(db, people[JEFE])
    assert (user.contrasena_hash, user.intentos_fallidos) == (CURRENT_HASH, 0)
    assert device.cookie
    assert device.me().status_code == 200


def test_changing_the_password_does_not_lift_a_block(connect, app, people, db):
    open_device, other = connect(PC), Device(app, MOVIL)
    for _ in range(5):
        other.login(password=WRONG)
    until = user_of(db, people[JEFE]).bloqueado_hasta
    assert until > datetime.now(UTC)

    # El bloqueo no cierra las sesiones: esta puede cambiar la contraseña.
    assert open_device.change_password().status_code == 204

    assert user_of(db, people[JEFE]).bloqueado_hasta == until
    assert other.login(password=NEW).status_code == 401
    update(db, "UPDATE usuario SET bloqueado_hasta = now()")
    assert other.login(password=NEW).status_code == 200


def test_a_failure_during_the_change_saves_nothing(connect, people, db, monkeypatch):
    device = connect(PC)

    def fail(*args):
        raise RuntimeError("fallo provocado")

    monkeypatch.setattr(authentication, "close_all_sessions", fail)
    response = device.change_password()

    assert code(response) == (500, "ERROR_INTERNO")
    assert "set-cookie" not in response.headers
    assert user_of(db, people[JEFE]).contrasena_hash == CURRENT_HASH
    assert device.me().status_code == 200


# --- CORS ---


def preflight(app, origin, method="POST", headers="content-type,x-soporte-web"):
    return Client(app).request(
        "OPTIONS",
        "/auth/login",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": headers,
        },
    )


def test_cors_only_allows_the_configured_origins(app):
    allowed = preflight(app, WEB, headers="authorization,content-type,x-soporte-web")
    assert allowed.status_code == 200
    assert allowed.headers["access-control-allow-origin"] == WEB
    assert allowed.headers["access-control-allow-credentials"] == "true"

    for origin in ("https://malo.example", "null", "http://web.example"):
        denied = preflight(app, origin)
        assert denied.status_code == 400
        assert "access-control-allow-origin" not in denied.headers
    assert preflight(app, WEB, method="DELETE").status_code == 400
    assert preflight(app, WEB, headers="x-otra").status_code == 400


def test_only_the_configured_web_can_read_the_responses(app):
    device = Device(app, PC)
    # También los errores: si no, la web no sabría qué ha ocurrido.
    for response in (device.login(), device.login(password=WRONG)):
        assert response.headers["access-control-allow-origin"] == WEB
        assert "Origin" in response.headers["vary"]

    device.headers = WEB_HEADERS | {"Origin": "https://malo.example"}
    for response in (device.login(), device.me()):
        assert "access-control-allow-origin" not in response.headers


# --- Errores y secretos ---

SECRET = "Secreto-Ficticio-9"
INVALID_BODIES = {
    "falta un campo": {"contrasena": SECRET},
    "tipo incorrecto": {"identificador": "a", "contrasena": [SECRET]},
    "demasiado larga": {"identificador": "a", "contrasena": SECRET * 100},
    "opción inexistente": {"tipo_dispositivo": SECRET, "contrasena": SECRET},
    "campo desconocido": {SECRET: SECRET},
    "no es un objeto": [SECRET],
    "solo un texto": SECRET,
    "móvil que mantiene": credentials("a", SecretStr(SECRET), MOVIL)
    | {"mantener_sesion": True},
    "nuevo dato": {"contrasena_actual": SECRET, "contrasena_nueva": {"x": SECRET}},
    "token con otro tipo": {"refresh_token": {"x": SECRET}},
    "token demasiado largo": {"refresh_token": SECRET * 1000},
}


@pytest.mark.parametrize("body", INVALID_BODIES.values(), ids=INVALID_BODIES)
def test_invalid_data_is_not_repeated(connect, caplog, body):
    caplog.set_level(logging.DEBUG)
    device = connect(MOVIL)

    responses = [
        device.call("POST", f"/auth/{path}", body)
        for path in ("login", "password", "refresh")
    ]

    assert 422 in {r.status_code for r in responses}
    for response in responses:
        assert response.status_code in (401, 403, 422)
        assert SECRET not in response.text
        assert "input" not in response.text
    assert SECRET not in caplog.text


def test_malformed_json_is_not_repeated(app):
    client = Client(app)
    for content in (f'{{"contrasena": "{SECRET}"', f"{SECRET}", b"\xff\xfe"):
        response = client.request(
            "POST",
            "/auth/login",
            content=content,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code in (400, 422)
        assert SECRET not in response.text


def test_invalid_data_says_which_field_fails(app):
    response = Client(app).request("POST", "/auth/login", json={"identificador": "a"})

    assert response.json() == {
        "detail": "Los datos enviados no son válidos.",
        "codigo": "DATOS_INVALIDOS",
        "errores": [
            {"campo": "body.contrasena", "tipo": "missing"},
            {"campo": "body.tipo_dispositivo", "tipo": "missing"},
        ],
    }


def test_a_database_error_does_not_show_the_row(app, people, caplog, capfd):
    caplog.set_level(logging.DEBUG)

    @app.get("/fallo")
    def fail(session: DatabaseSession):
        # PostgreSQL rechaza la fila y la incluye entera en su mensaje.
        session.execute(text("UPDATE usuario SET rol = 'X' WHERE id = 0 OR true"))

    @app.get("/fallo/{dato}")
    def fail_with_data(dato: str):
        raise ValueError(f"{CURRENT.get_secret_value()} {dato}")

    client = Client(app)
    responses = [
        client.request("GET", "/fallo", headers=WEB_HEADERS),
        client.request("GET", f"/fallo/{SECRET}"),
    ]

    for response in responses:
        assert response.status_code == 500
        assert response.json() == {
            "detail": "Ocurrió un error inesperado. Inténtalo de nuevo más tarde.",
            "codigo": "ERROR_INTERNO",
        }
    assert responses[0].headers["access-control-allow-origin"] == WEB
    # El registro permite localizar el fallo.
    records = [r.getMessage() for r in caplog.records if r.name == "app.api.errors"]
    assert len(records) == 2
    assert "GET /fallo:" in records[0] and "GET /fallo/{dato}:" in records[1]
    assert "SQLSTATE 23514" in records[0]
    assert "test_auth_api.py" in records[1] and "ValueError" in records[1]
    shown = "".join(records) + "".join(capfd.readouterr())
    for secret in ("argon2id", email(JEFE), SECRET, CURRENT.get_secret_value()):
        assert secret not in shown


def test_the_test_error_does_contain_the_hash(migrated_engine, people):
    """Garantiza que la prueba anterior comprueba algo."""
    with Session(migrated_engine) as session, pytest.raises(Exception) as caught:
        session.execute(text("UPDATE usuario SET rol = 'X'"))
    assert "argon2id" in str(caught.value)


def test_nothing_secret_is_logged_or_recorded(connect, app, people, db, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="sqlalchemy.engine")
    secrets, bodies = [CURRENT, NEW, WRONG], []
    for kind in (PC, MOVIL):
        device = connect(kind, password=CURRENT if kind == PC else NEW)
        stolen = Device(app, kind)
        stolen.refresh_token = device.refresh_token
        if kind == PC:
            stolen.http.cookies.set("refresh_token", device.cookie)
        for _ in range(2):
            token = device.cookie if kind == PC else device.refresh_token
            secrets += [SecretStr(token), SecretStr(device.access)]
            device.refresh()
        bodies += [stolen.refresh().text, device.login(password=WRONG).text]
        if kind == PC:
            device = connect(PC)
            bodies.append(device.change_password().text)

    hashes = db.scalars(select(Usuario.contrasena_hash)).all()
    hashes += db.scalars(select(SesionUsuario.refresh_token_hash)).all()
    audit = [str(r.detalle) for r in db.scalars(select(RegistroActividad))]
    assert len(audit) == 2
    everything = json.dumps([caplog.text, *capfd.readouterr(), *audit, *bodies])
    assert "UPDATE sesion_usuario" in everything
    for secret in [s.get_secret_value() for s in secrets] + hashes:
        assert secret not in everything


def test_responses_are_never_stored(connect):
    device = connect(PC)
    responses = [
        device.refresh(),
        device.me(),
        device.login(password=WRONG),
        device.call("POST", "/auth/login", {}),
        device.call("POST", "/auth/logout"),
    ]

    assert [r.status_code for r in responses] == [200, 200, 401, 422, 204]
    assert {r.headers["cache-control"] for r in responses} == {"no-store"}


def test_the_documentation_describes_the_api():
    schema = create_app(ApiSettings(docs_enabled=True)).openapi()

    assert {path for path in schema["paths"] if path.startswith("/auth")} == {
        "/auth/login",
        "/auth/refresh",
        "/auth/logout",
        "/auth/activity",
        "/auth/me",
        "/auth/password",
    }
    login = schema["paths"]["/auth/login"]["post"]
    assert [p["name"] for p in login["parameters"]] == ["X-Soporte-Web"]
    # FastAPI documentaría un 422 con el valor recibido, que ya no se devuelve.
    assert "HTTPValidationError" not in json.dumps(schema)
    assert re.search("InvalidDataResponse", json.dumps(login["responses"]["422"]))


# --- Tiempo de respuesta y recursos ocupados ---

REFUSED = [
    ("inexistente", WRONG),
    ("activa", WRONG),
    ("bloqueada", WRONG),
    ("bloqueada", CURRENT),
    ("suspendida", WRONG),
    ("suspendida", CURRENT),
]


@pytest.fixture
def account(people, db):
    """Prepara una cuenta en el estado indicado y devuelve su identificador."""

    def _account(state):
        if state == "inexistente":
            return "nadie@a.example"
        if state == "bloqueada":
            query = "UPDATE usuario SET bloqueado_hasta = now() + interval '1 hour'"
            update(db, query + ", intentos_fallidos = 5 WHERE id = :id", id=people[JEFE])
        if state == "suspendida":
            query = "UPDATE usuario SET estado = false WHERE id = :id"
            update(db, query, id=people[JEFE])
        db.close()
        return email(JEFE)

    return _account


@pytest.mark.parametrize(("state", "password"), REFUSED)
def test_every_refusal_waits_without_occupying_anything(
    app, account, migrated_engine, monkeypatch, state, password
):
    """La pausa oculta si la cuenta existe, sin hacer esperar a los demás."""
    identifier, sleep, pauses = account(state), auth.anyio.sleep, []

    async def checked_sleep(seconds):
        pauses.append(seconds)
        assert migrated_engine.pool.checkedout() == 0
        with migrated_engine.connect() as other:
            other.execute(text("SELECT FROM usuario FOR UPDATE NOWAIT"))
        await sleep(seconds)

    monkeypatch.setattr(auth.anyio, "sleep", checked_sleep)
    start = time.monotonic()
    response = Device(app, MOVIL).login(identifier, password)

    assert code(response) == (401, "CREDENCIALES_INVALIDAS")
    assert time.monotonic() - start >= authentication.REFUSAL_DELAY == 0.3
    assert len(pauses) == 1


def occupy(db, user_id, table="usuario", column="id"):
    """Ocupa la fila de una cuenta o sus sesiones, como otra operación sin terminar.

    PostgreSQL la libera a los 20 segundos: si la API esperase sin límite, la prueba
    fallaría en vez de quedarse detenida.
    """
    db.rollback()
    db.execute(text("SET LOCAL idle_in_transaction_session_timeout = '20s'"))
    query = f"SELECT FROM {table} WHERE {column} = :id FOR UPDATE"
    db.execute(text(query), {"id": user_id})


@pytest.mark.parametrize("password", [CURRENT, WRONG])
def test_a_busy_account_is_refused_like_any_other(
    app, people, db, monkeypatch, password
):
    """Deja de esperar antes de que acabe la pausa: tarda lo mismo que las demás."""
    assert authentication.LOGIN_WAIT < authentication.REFUSAL_DELAY
    monkeypatch.setattr(authentication, "REFUSAL_DELAY", 60)
    sleep, pauses = auth.anyio.sleep, []

    async def recorded_sleep(seconds):
        pauses.append(seconds)
        await sleep(0)

    monkeypatch.setattr(auth.anyio, "sleep", recorded_sleep)
    occupy(db, people[JEFE])

    # La fila sigue ocupada cuando llega la respuesta.
    assert code(Device(app, MOVIL).login(password=password)) == (
        401,
        "CREDENCIALES_INVALIDAS",
    )

    (pause,) = pauses
    assert 30 < pause <= 60 - authentication.LOGIN_WAIT
    # Ni cuenta el intento ni abre una sesión.
    assert user_of(db, people[JEFE]).intentos_fallidos == 0
    assert sessions_of(db, people[JEFE]) == []


def test_a_busy_account_cannot_change_its_password(connect, people, db, monkeypatch):
    monkeypatch.setattr(authentication, "CHANGE_WAIT", 0.2)
    device = connect(PC)
    occupy(db, people[JEFE])

    assert code(device.change_password()) == (503, "CUENTA_OCUPADA")

    assert user_of(db, people[JEFE]).contrasena_hash == CURRENT_HASH
    (row,) = sessions_of(db, people[JEFE])
    assert row.fecha_revocacion is None
    assert device.me().status_code == 200


def flood(app, wrong_logins, meanwhile):
    """Envía a la vez muchos inicios de sesión de una cuenta, y algo más entretanto."""

    async def send_all():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://api.example"
        ) as client:
            body = credentials(email(JEFE), WRONG, MOVIL)
            logins = [
                asyncio.create_task(client.post("/auth/login", json=body))
                for _ in range(wrong_logins)
            ]
            try:
                async with asyncio.timeout(30):
                    return await meanwhile(client)
            finally:
                responses = await asyncio.gather(*logins)
                assert {r.status_code for r in responses} == {401}

    return asyncio.run(send_all())


@pytest.mark.parametrize("wait", [None, 60], ids=["plazo real", "sin plazo"])
def test_a_busy_account_does_not_stop_the_others(
    app, connect, people, db, monkeypatch, wait
):
    """Aunque haya más peticiones que hilos y conexiones, las demás cuentas entran."""
    headers = {"Authorization": f"Bearer {connect(MOVIL).access}"}
    if wait:
        monkeypatch.setattr(authentication, "LOGIN_WAIT", wait)
    other_account = credentials(email(ADMIN), CURRENT, MOVIL)
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
        " AND datname = current_database()"
    )
    occupy(db, people[JEFE])

    async def use_the_api(client):
        try:
            highest = 0
            for _ in range(20):
                await asyncio.sleep(0.05)
                # Sin esto, PostgreSQL repetiría la primera respuesta.
                db.execute(text("SELECT pg_stat_clear_snapshot()"))
                highest = max(highest, db.scalar(waiting))
            login = await client.post("/auth/login", json=other_account)
            me = await client.get("/auth/me", headers=headers)
            return highest, login.status_code, me.status_code
        finally:
            db.rollback()

    # Sin plazo, 20 son más que las 10 conexiones; con él, 60 son más que los 40 hilos.
    result = flood(app, 20 if wait else 60, use_the_api)

    # Una sola conexión espera por la cuenta ocupada.
    assert result == (1, 200, 200)


OPERATIONS = {
    "consultar": lambda device: device.me(),
    "seguir conectado": lambda device: device.call("POST", "/auth/activity"),
    "renovar": lambda device: device.refresh(),
    "cerrar sesión": lambda device: device.call("POST", "/auth/logout"),
    "cambiar contraseña": lambda device: device.change_password(),
}


@pytest.mark.parametrize("operation", OPERATIONS.values(), ids=OPERATIONS)
@every_device
def test_a_busy_session_does_not_stop_the_others(
    app, connect, people, db, migrated_engine, device, operation
):
    """Aunque reciba más peticiones que hilos y conexiones, los demás trabajan."""
    device, other = connect(device), Device(app, MOVIL)
    assert other.login(email(ADMIN)).status_code == 200
    cookie, before = device.cookie, sessions_of(db, people[JEFE])[0]
    db.expunge(before)
    highest, finished = 0, threading.Event()

    def watch():
        nonlocal highest
        while not finished.wait(0.02):
            highest = max(highest, migrated_engine.pool.checkedout())

    def copy():
        copy = Device(app, device.kind)
        copy.access, copy.refresh_token = device.access, device.refresh_token
        if cookie:
            copy.http.cookies.set("refresh_token", cookie)
        return operation(copy)

    occupy(db, people[JEFE], "sesion_usuario", "usuario_id")
    # db ya tiene una conexión del grupo.
    with ThreadPoolExecutor(61) as executor:
        busy = [executor.submit(copy) for _ in range(60)]
        time.sleep(0.5)
        watcher = executor.submit(watch)
        try:
            assert not all(response.done() for response in busy)
            time.sleep(0.5)
            assert highest <= 2
            assert other.me().status_code == 200
            assert other.refresh().status_code == 200
            assert Device(app, MOVIL).login(email(ADMIN)).status_code == 200
        finally:
            finished.set()
            watcher.result()
        responses = [response.result() for response in busy]

    assert {code(r) for r in responses} == {(503, "CUENTA_OCUPADA")}
    assert not any("set-cookie" in r.headers for r in responses)
    # Nada ha cambiado: la sesión y sus tokens siguen sirviendo.
    (row,) = sessions_of(db, people[JEFE])
    assert row.fecha_revocacion is None
    assert row.refresh_token_hash == before.refresh_token_hash
    assert row.fecha_ultima_actividad == before.fecha_ultima_actividad
    assert user_of(db, people[JEFE]).contrasena_hash == CURRENT_HASH
    db.rollback()
    assert device.me().status_code == 200
    assert device.refresh().status_code == 200


@pytest.mark.parametrize("identifier", ["nadie@a.example", email(JEFE)])
def test_a_login_without_free_connections_is_refused_like_any_other(
    app, people, db, migrated_engine, monkeypatch, identifier
):
    """También con la contraseña correcta: no revela nada ni abre una sesión."""
    taken = []

    def verify(*args):
        result = verify_password(*args)
        taken.extend(migrated_engine.connect() for _ in range(10))
        return result

    monkeypatch.setattr(authentication, "verify_password", verify)
    try:
        start = time.monotonic()
        response = Device(app, MOVIL).login(identifier)
        elapsed = time.monotonic() - start
    finally:
        for connection in taken:
            connection.close()

    assert code(response) == (401, "CREDENCIALES_INVALIDAS")
    # Sin plazo propio esperaría los 10 segundos del grupo.
    assert elapsed < 5
    assert sessions_of(db, people[JEFE]) == []


def test_simultaneous_failures_of_one_account_are_all_counted(
    app, people, db, monkeypatch
):
    monkeypatch.setattr(authentication, "LOGIN_WAIT", 20)

    async def nothing(_):
        pass

    flood(app, 4, nothing)
    assert user_of(db, people[JEFE]).intentos_fallidos == 4
    flood(app, 8, nothing)

    user = user_of(db, people[JEFE])
    assert (user.intentos_fallidos, user.bloqueado_hasta is None) == (5, False)
    assert not reservations._turns


def test_no_connection_is_occupied_during_the_hashes(
    connect, people, migrated_engine, monkeypatch
):
    device, occupied = connect(MOVIL), []

    def recorded(calculate):
        def _calculate(*args):
            occupied.append(migrated_engine.pool.checkedout())
            return calculate(*args)

        return _calculate

    monkeypatch.setattr(authentication, "verify_password", recorded(verify_password))
    monkeypatch.setattr(authentication, "hash_password", recorded(hash_password))
    assert device.login().status_code == 200
    assert device.change_password().status_code == 204

    # Iniciar sesión, comprobar la actual, calcular la nueva y compararla.
    assert occupied == [0] * 4


def test_waiting_logins_do_not_stop_the_other_requests(
    app, connect, people, monkeypatch
):
    """Hay más inicios de sesión que hilos comunes (40) y que conexiones (10)."""
    device, release = connect(MOVIL), threading.Event()
    started = threading.Semaphore(0)

    def slow(*_):
        started.release()
        release.wait(60)
        return False

    monkeypatch.setattr(authentication, "verify_password", slow)
    body = credentials(email(JEFE), WRONG, MOVIL)
    headers = {"Authorization": f"Bearer {device.access}"}

    async def send_all():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://api.example"
        ) as client:
            logins = [
                asyncio.create_task(client.post("/auth/login", json=body))
                for _ in range(60)
            ]
            try:
                async with asyncio.timeout(30):
                    while not started.acquire(blocking=False):
                        await asyncio.sleep(0.02)
                    # Tiempo para que todos los demás lleguen a esperar su turno.
                    await asyncio.sleep(1)
                    me = await client.get("/auth/me", headers=headers)
            finally:
                release.set()
                responses = await asyncio.gather(*logins)
            return me, responses

    me, responses = asyncio.run(send_all())

    assert me.status_code == 200
    assert {r.status_code for r in responses} == {401}


@every_device
@pytest.mark.parametrize("cause", ["cerrada", "vencida", "token vencido"])
def test_the_session_must_still_be_valid_after_the_hashes(
    connect, people, db, monkeypatch, device, cause
):
    """Pudo cerrarse o vencer mientras se calculaban."""
    device = connect(device)

    def slow_hash(password):
        if cause == "cerrada":
            update(
                db,
                "UPDATE sesion_usuario SET fecha_revocacion = clock_timestamp(),"
                " motivo_revocacion = 'LOGOUT'",
            )
        elif cause == "vencida":
            let_time_pass(db, 2 * HOUR)
        else:
            monkeypatch.setattr("app.core.tokens.datetime", Later)
        db.close()
        return hash_password(password)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + ACCESS_LIFETIME

    monkeypatch.setattr(authentication, "hash_password", slow_hash)

    assert code(device.change_password()) == (401, "SESION_INVALIDA")
    user = user_of(db, people[JEFE])
    assert user.contrasena_hash == CURRENT_HASH
    (row,) = sessions_of(db, people[JEFE])
    assert row.motivo_revocacion == ("LOGOUT" if cause == "cerrada" else None)
