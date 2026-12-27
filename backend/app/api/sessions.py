"""Endpoints para que cada persona vea y cierre sus sesiones abiertas."""

from datetime import datetime
from ipaddress import IPv4Address, IPv6Address
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.api.errors import COMMON_ERRORS, ErrorResponse
from app.api.pages import CurrentPage, Page
from app.api.security import AUTH_PATH, CurrentUser, DatabaseSession
from app.services.sessions import (
    TipoDispositivo,
    close_other_sessions,
    close_own_session,
    list_open_sessions,
)

router = APIRouter(
    prefix=f"{AUTH_PATH}/sessions", tags=["Sesiones"], responses=COMMON_ERRORS
)


class SessionResponse(BaseModel):
    id: UUID
    actual: bool = Field(description="Es la sesión que hace esta petición")
    tipo_dispositivo: TipoDispositivo
    dispositivo_info: str | None
    ip_creacion: IPv4Address | IPv6Address | None
    mantener_sesion: bool
    fecha_creacion: datetime
    fecha_ultima_actividad: datetime
    fecha_expiracion: datetime


@router.get("")
def list_sessions(
    current: CurrentUser, session: DatabaseSession, page: CurrentPage
) -> Page[SessionResponse]:
    """Dispositivos con la sesión abierta. Primero, el actual; después, por actividad."""
    rows, total = list_open_sessions(
        session, current, limit=page.por_pagina, offset=page.offset
    )
    return Page(
        elementos=[
            SessionResponse(
                id=row.identificador,
                actual=row.identificador == current.sesion,
                tipo_dispositivo=row.tipo_dispositivo,
                dispositivo_info=row.dispositivo_info,
                ip_creacion=row.ip_creacion,
                mantener_sesion=row.mantener_sesion,
                fecha_creacion=row.fecha_creacion,
                fecha_ultima_actividad=row.fecha_ultima_actividad,
                fecha_expiracion=row.fecha_expiracion,
            )
            for row in rows
        ],
        total=total,
        pagina=page.pagina,
        por_pagina=page.por_pagina,
    )


@router.post(
    "/{id}/close",
    status_code=204,
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
def close_one(id: UUID, current: CurrentUser, session: DatabaseSession) -> None:
    """Cierra la sesión de otro dispositivo. La actual se cierra con /auth/logout."""
    close_own_session(session, current, id)


@router.post("/close-others", status_code=204)
def close_others(current: CurrentUser, session: DatabaseSession) -> None:
    """Cierra todas las sesiones menos la actual."""
    close_other_sessions(session, current)
