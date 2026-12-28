"""Endpoints de los avisos de la propia persona."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict

from app.api.errors import COMMON_ERRORS
from app.api.pages import CurrentPage, Page, RecordId, page_of
from app.api.security import CurrentUser, DatabaseSession, SnapshotSession
from app.services import notifications as service
from app.services.notifications import Aviso

router = APIRouter(tags=["Notificaciones"], responses=COMMON_ERRORS)


class NotificationResponse(BaseModel):
    """Sin textos: la aplicación muestra el que corresponda al tipo."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    tipo: Aviso
    incidencia_id: int | None
    ruc_id: int | None
    fecha_creacion: datetime
    fecha_lectura: datetime | None


class UnreadCount(BaseModel):
    no_leidas: int


@router.get("/notifications")
def list_notifications(
    current: CurrentUser,
    session: SnapshotSession,
    page: CurrentPage,
    no_leidas: Annotated[bool, Query(description="Solo las no leídas")] = False,
) -> Page[NotificationResponse]:
    rows, total = service.list_notifications(
        session,
        current.access.usuario_id,
        no_leidas=no_leidas,
        limit=page.por_pagina,
        offset=page.offset,
    )
    return page_of([NotificationResponse.model_validate(r) for r in rows], total, page)


@router.get("/notifications/unread")
def count_unread(current: CurrentUser, session: SnapshotSession) -> UnreadCount:
    """Para el contador de la campana."""
    return UnreadCount(
        no_leidas=service.count_unread(session, current.access.usuario_id)
    )


@router.post("/notifications/read", status_code=204)
def mark_all_as_read(current: CurrentUser, session: DatabaseSession) -> None:
    service.mark_as_read(session, current)


@router.post("/notifications/{id}/read", status_code=204)
def mark_as_read(id: RecordId, current: CurrentUser, session: DatabaseSession) -> None:
    service.mark_as_read(session, current, id)
