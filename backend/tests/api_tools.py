"""Herramientas para probar la API por HTTP. Todos los datos son ficticios."""

import asyncio

import httpx
from integrity_tools import CURRENT, NEW, email, insert
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import ApiSettings
from app.db.base import Base
from app.models import RegistroActividad, Rol, SesionUsuario, Usuario
from app.services import changes, sessions
from app.services.permissions import AccessDenied

PC, MOVIL = "PC", "MOVIL"
RUC_1, RUC_2, RUC_3 = "20111111111", "20222222222", "20333333333"
WEB = "https://web.example"
WEB_HEADERS = {"Origin": WEB, "X-Soporte-Web": "1"}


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

    def login(self, identifier=email(Rol.JEFE_MYPE), password=CURRENT, **options):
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


def everything(db):
    """Todo lo guardado, para comprobar que nada cambió.

    Salvo la hora de la última actividad, que cambia con cada petición.
    """
    db.rollback()
    return {
        table.name: db.execute(
            select(*(c for c in table.c if c.name != "fecha_ultima_actividad")).order_by(
                *table.primary_key
            )
        ).all()
        for table in Base.metadata.sorted_tables
    }


def records(db):
    """La auditoría, en orden."""
    db.rollback()
    query = select(RegistroActividad).order_by(RegistroActividad.id)
    return db.scalars(query).all()


def allow_only(db, *permisos, rol=Rol.TECNICO):
    """Deja a ese rol únicamente esos permisos."""
    update(
        db,
        "UPDATE permiso_rol SET habilitado = (permiso = ANY(:p)) WHERE rol = :rol",
        p=[*permisos],
        rol=rol,
    )


def deactivate(db, table, id):
    update(db, f"UPDATE {table} SET estado = false WHERE id = :id", id=id)


def refused(action):
    """Devuelve el tipo del rechazo, en vez de lanzarlo."""

    def run(session):
        try:
            return action(session)
        except (
            changes.DuplicateRuc,
            changes.DuplicateClient,
            changes.DuplicateEmail,
            changes.InactiveRecord,
            AccessDenied,
        ) as error:
            return type(error)

    return run


def acting_as(engine, user_id):
    """Sesión abierta de esa persona, como la que reciben los servicios."""
    key = ApiSettings().jwt_secret
    with Session(engine) as session:
        tokens = sessions.open_session(
            session, key, user_id, tipo_dispositivo=sessions.TipoDispositivo.MOVIL
        )
        session.commit()
        return sessions.validate_session(session, key, tokens.access_token)


def in_progress(session, action):
    """Deja hecha la operación de una persona, sin confirmarla todavía."""
    commit, session.commit = session.commit, session.flush
    action(session)
    session.commit = commit


def add_link(db, user_id, **changes):
    db.rollback()
    link = insert(
        db.connection(),
        "token_recuperacion",
        usuario_id=user_id,
        **{"token_hash": f"{user_id:064x}"} | changes,
    )
    db.commit()
    return link


def assigned(device, user_id):
    found = device.call("GET", f"/users/{user_id}/addresses").json()
    return [(a["direccion"]["id"], a["es_principal"]) for a in found]
