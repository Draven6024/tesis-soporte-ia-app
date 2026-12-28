"""Endpoints de conversaciones, mensajes e incidencias.

El cliente y el personal de soporte reciben respuestas distintas: el cliente nunca ve la
prioridad, quién es el responsable ni el historial interno.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from enum import StrEnum
from functools import partial
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy.orm import Session

from app.api.errors import COMMON_ERRORS, CONFLICT, PossibleDuplicatesResponse
from app.api.pages import MAX_ID, CurrentPage, Page, RecordId, clean, page_of
from app.api.security import (
    CurrentUser,
    DatabaseSession,
    IncidentDataSnapshot,
    IncidentSnapshot,
    SnapshotSession,
    read_on_time,
)
from app.models import Incidencia, Mensaje, Rol
from app.models.incidents import EstadoIncidencia, MotivoCierre, Prioridad, TipoMensaje
from app.services import incidents as service
from app.services import messages
from app.services.cases import STAFF, Evento
from app.services.fields import clean_long_text
from app.services.incidents import DeQuien, IncidentView
from app.services.messages import MessageView

router = APIRouter(responses=COMMON_ERRORS)


# --- Lo que se recibe ---

BodyId = Annotated[int, Field(ge=1, le=MAX_ID)]
QueryId = Annotated[int | None, Query(ge=1, le=MAX_ID)]
Contenido = Annotated[
    str, AfterValidator(partial(clean_long_text, Mensaje, "contenido"))
]
Whose = Annotated[DeQuien, Query(description="Las propias, las de trabajadores o todas")]
States = Annotated[
    list[EstadoIncidencia] | None, Query(description="Uno o varios. Vacío: todos")
]


class _Sending(BaseModel):
    identificador_envio: UUID = Field(
        description="Lo genera la aplicación, uno por envío. Si repite la petición con el"
        " mismo por un corte de red, no se duplica."
    )


class NewMessage(_Sending):
    contenido: Contenido


class NewIncident(_Sending):
    ruc_id: BodyId
    descripcion: Contenido
    usuario_afectado_id: BodyId | None = Field(
        default=None, description="Para un jefe que reporta por uno de sus trabajadores"
    )
    confirma_nueva: StrictBool = Field(
        default=False, description="Es un problema distinto de los que siguen sin cerrar"
    )


class IncidentChanges(BaseModel):
    titulo: Annotated[str, clean(Incidencia, "titulo")]


class MessageRange(BaseModel):
    """Qué mensajes se piden. Sin límites, los últimos."""

    antes_de: int | None = Query(default=None, ge=1, le=MAX_ID)
    despues_de: int | None = Query(default=None, ge=0, le=MAX_ID)
    limite: int = Query(default=50, ge=1, le=100)

    def options(self) -> dict[str, int | None]:
        return {
            "antes_de": self.antes_de,
            "despues_de": self.despues_de,
            "limit": self.limite,
        }


CurrentRange = Annotated[MessageRange, Depends()]


# --- Lo que se devuelve ---


class EstadoVisible(StrEnum):
    """Lo que ve el cliente."""

    PENDIENTE = "PENDIENTE"
    ATENDIDO = "ATENDIDO"
    POR_CONFIRMAR = "POR_CONFIRMAR"
    CERRADA = "CERRADA"


_VISIBLE = {
    EstadoIncidencia.ABIERTA: EstadoVisible.PENDIENTE,
    EstadoIncidencia.EN_ATENCION: EstadoVisible.ATENDIDO,
    EstadoIncidencia.RESUELTA: EstadoVisible.POR_CONFIRMAR,
    EstadoIncidencia.CERRADA: EstadoVisible.CERRADA,
}


class PersonResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    nombres: str
    apellidos: str


class RucToReport(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    numero_ruc: str
    razon_social: str


class SuggestedRuc(RucToReport):
    sugerido: bool = Field(description="Es el de la dirección principal")


class ConversationResponse(BaseModel):
    id: int
    usuario: PersonResponse
    rol: Rol
    cliente_empresarial_id: int
    fecha_actualizacion: datetime


class _IncidentResponse(BaseModel):
    id: int
    conversacion_id: int
    titulo: str
    ruc: RucToReport
    afectado: PersonResponse
    creado_por: PersonResponse
    suspendida: bool
    fecha_creacion: datetime
    fecha_resolucion: datetime | None
    fecha_limite_confirmacion: datetime | None
    fecha_cierre: datetime | None
    motivo_cierre: str | None
    puede_reabrirse: bool = Field(description="Se cerró por falta de confirmación")
    segundos_para_confirmar: int | None = Field(description="Tiempo que queda")


class IncidentForClient(_IncidentResponse):
    estado: EstadoVisible


class IncidentForSupport(_IncidentResponse):
    """Incluye datos que el cliente no debe ver."""

    estado: EstadoIncidencia
    cliente_empresarial_id: int
    responsable: PersonResponse | None
    prioridad: Prioridad | None
    motivo_prioridad: str | None
    fecha_limite_respuesta: datetime | None


IncidentResponse = IncidentForSupport | IncidentForClient


class SenderResponse(BaseModel):
    nombres: str
    apellidos: str
    de_soporte: bool


class MessageResponse(BaseModel):
    id: int
    incidencia_id: int | None
    tipo: TipoMensaje
    contenido: str
    propio: bool
    # Vacío si lo escribió la aplicación.
    remitente: SenderResponse | None
    fecha_creacion: datetime


class MessagesResponse(BaseModel):
    elementos: list[MessageResponse] = Field(description="Del más antiguo al más nuevo")
    hay_mas: bool = Field(description="Quedan más en la dirección pedida")


class EventResponse(BaseModel):
    id: int
    tipo: Evento
    usuario: PersonResponse | None = Field(description="null si actuó el sistema")
    detalle: dict[str, Any]
    fecha_hora: datetime


def _seconds_left(limit: datetime | None) -> int | None:
    if limit is None:
        return None
    return max(0, int((limit - datetime.now(UTC)).total_seconds()))


def incident_response(view: IncidentView) -> IncidentResponse:
    row = view.incidencia
    common = {
        name: getattr(row, name)
        for name in _IncidentResponse.model_fields
        if hasattr(row, name)
    } | {
        "ruc": RucToReport.model_validate(view.ruc),
        "afectado": PersonResponse.model_validate(view.afectado),
        "creado_por": PersonResponse.model_validate(view.creado_por),
        "suspendida": view.suspendida,
        "puede_reabrirse": row.motivo_cierre == MotivoCierre.FALTA_DE_CONFIRMACION
        and view.activa
        and view.afectado.estado,
        "segundos_para_confirmar": _seconds_left(row.fecha_limite_confirmacion),
    }
    if not view.para_soporte:
        return IncidentForClient(**common, estado=_VISIBLE[row.estado])
    responsible = view.responsable
    return IncidentForSupport(
        **common,
        estado=row.estado,
        cliente_empresarial_id=row.cliente_empresarial_id,
        responsable=PersonResponse.model_validate(responsible) if responsible else None,
        prioridad=row.prioridad_actual,
        motivo_prioridad=row.motivo_prioridad,
        fecha_limite_respuesta=row.fecha_limite_respuesta,
    )


def _message(view: MessageView, current: CurrentUser) -> MessageResponse:
    row, sender = view.mensaje, view.remitente
    return MessageResponse(
        id=row.id,
        incidencia_id=row.incidencia_id,
        tipo=row.tipo,
        contenido=row.contenido,
        propio=row.remitente_usuario_id == current.access.usuario_id,
        remitente=sender
        and SenderResponse(
            nombres=sender.nombres,
            apellidos=sender.apellidos,
            de_soporte=sender.rol in STAFF,
        ),
        fecha_creacion=row.fecha_creacion,
    )


def _messages(
    found: tuple[list[MessageView], bool], current: CurrentUser
) -> MessagesResponse:
    views, more = found
    return MessagesResponse(
        elementos=[_message(view, current) for view in views], hay_mas=more
    )


# --- Conversaciones ---


@router.get("/conversations", tags=["Conversaciones"])
def list_conversations(
    current: CurrentUser,
    session: SnapshotSession,
    page: CurrentPage,
    de: Whose = DeQuien.TODAS,
    cliente_id: QueryId = None,
) -> Page[ConversationResponse]:
    """La propia y, para un jefe, las de sus trabajadores. Los técnicos no tienen acceso."""
    rows, total = service.list_conversations(
        session,
        current.access.usuario_id,
        de=de,
        cliente_id=cliente_id,
        limit=page.por_pagina,
        offset=page.offset,
    )
    elements = [
        ConversationResponse(
            id=conversation.id,
            usuario=PersonResponse.model_validate(user),
            rol=user.rol,
            cliente_empresarial_id=conversation.cliente_empresarial_id,
            fecha_actualizacion=conversation.fecha_actualizacion,
        )
        for conversation, user in rows
    ]
    return page_of(elements, total, page)


@router.get("/conversations/{id}/messages", tags=["Conversaciones"])
def list_conversation_messages(
    id: RecordId, current: CurrentUser, session: SnapshotSession, tramo: CurrentRange
) -> MessagesResponse:
    """Todos los de la conversación, también los de sus incidencias."""
    found = messages.list_conversation_messages(
        session, current.access.usuario_id, id, **tramo.options()
    )
    return _messages(found, current)


@router.post(
    "/conversations/{id}/messages",
    status_code=201,
    tags=["Conversaciones"],
    responses=CONFLICT,
)
def send_to_conversation(
    id: RecordId, data: NewMessage, current: CurrentUser, session: DatabaseSession
) -> MessageResponse:
    """Envía un mensaje sin incidencia. Los técnicos no lo ven.

    Para pedir ayuda hay que reportar un problema o hablar con un técnico.
    """
    view = messages.send_to_conversation(session, current, id, **data.model_dump())
    return _message(view, current)


# --- Incidencias ---


@router.get("/incidents/rucs", tags=["Incidencias"])
def list_rucs_to_report(
    current: CurrentUser, session: SnapshotSession, usuario_afectado_id: QueryId = None
) -> list[SuggestedRuc]:
    """RUC que se pueden elegir al reportar. Primero, el sugerido."""
    rows = service.list_rucs_to_report(
        session, current.access.usuario_id, usuario_afectado_id
    )
    return [
        SuggestedRuc(**RucToReport.model_validate(ruc).model_dump(), sugerido=suggested)
        for ruc, suggested in rows
    ]


@router.post(
    "/incidents",
    status_code=201,
    tags=["Incidencias"],
    responses={409: {"model": PossibleDuplicatesResponse}},
)
def report_incident(
    data: NewIncident, current: CurrentUser, session: DatabaseSession
) -> IncidentResponse:
    """Reporta un problema y pide un técnico.

    Si la persona afectada tiene otras sin cerrar con ese RUC, las devuelve con el código
    POSIBLES_DUPLICADOS. Para registrarla de todos modos se envía confirma_nueva.

    Espera dos segundos como máximo antes de empezar a confirmar; lo ya empezado puede
    acabar después. Si no llega respuesta, o llega un error 500 o 503, se repite con el
    mismo identificador_envio: si ya se había guardado, devuelve esa misma incidencia.
    """
    view = service.report_incident(session, current, **data.model_dump())
    return incident_response(view)


def open_incidents_snapshot(
    current: CurrentUser,
    session: DatabaseSession,
    page: CurrentPage,
    de: Whose = DeQuien.TODAS,
    estado: States = None,
    ruc_id: QueryId = None,
    cliente_id: QueryId = None,
) -> Iterator[Session]:
    """Con los plazos cumplidos, solo los que cambiarían lo que pide."""
    scope = service.changes_the_page(
        current.access,
        service.matching(current.access, de, ruc_id, cliente_id),
        estado or [],
        limit=page.por_pagina,
        offset=page.offset,
    )
    yield from read_on_time(session, current, scope)


IncidentsSnapshot = Annotated[
    Session, Depends(open_incidents_snapshot, scope="function")
]


@router.get("/incidents", tags=["Incidencias"])
def list_incidents(
    current: CurrentUser,
    session: IncidentsSnapshot,
    page: CurrentPage,
    de: Whose = DeQuien.TODAS,
    estado: States = None,
    ruc_id: QueryId = None,
    cliente_id: QueryId = None,
) -> Page[IncidentResponse]:
    """Un técnico ve las que atiende y las que cerró siendo su responsable."""
    views, total = service.list_incidents(
        session,
        current.access.usuario_id,
        de=de,
        estados=estado or [],
        ruc_id=ruc_id,
        cliente_id=cliente_id,
        limit=page.por_pagina,
        offset=page.offset,
    )
    return page_of([incident_response(view) for view in views], total, page)


@router.get("/incidents/{id}", tags=["Incidencias"])
def get_incident(
    id: RecordId, current: CurrentUser, session: IncidentSnapshot
) -> IncidentResponse:
    return incident_response(
        service.get_incident(session, current.access.usuario_id, id)
    )


@router.patch("/incidents/{id}", tags=["Incidencias"], responses=CONFLICT)
def change_title(
    id: RecordId, data: IncidentChanges, current: CurrentUser, session: DatabaseSession
) -> IncidentResponse:
    """Corrige el título. Solo el técnico responsable o el administrador."""
    return incident_response(service.change_title(session, current, id, data.titulo))


@router.get("/incidents/{id}/messages", tags=["Incidencias"])
def list_incident_messages(
    id: RecordId, current: CurrentUser, session: IncidentDataSnapshot, tramo: CurrentRange
) -> MessagesResponse:
    """El primero es la descripción original."""
    found = messages.list_incident_messages(
        session, current.access.usuario_id, id, **tramo.options()
    )
    return _messages(found, current)


@router.post(
    "/incidents/{id}/messages",
    status_code=201,
    tags=["Incidencias"],
    responses=CONFLICT,
)
def send_to_incident(
    id: RecordId, data: NewMessage, current: CurrentUser, session: DatabaseSession
) -> MessageResponse:
    view = messages.send_to_incident(session, current, id, **data.model_dump())
    return _message(view, current)


@router.get("/incidents/{id}/events", tags=["Incidencias"])
def list_events(
    id: RecordId, current: CurrentUser, session: IncidentSnapshot, page: CurrentPage
) -> Page[EventResponse]:
    """Historial interno. Solo para el técnico responsable y el administrador."""
    rows, total = service.list_events(
        session,
        current.access.usuario_id,
        id,
        limit=page.por_pagina,
        offset=page.offset,
    )
    elements = [
        EventResponse(
            id=event.id,
            tipo=event.tipo,
            usuario=PersonResponse.model_validate(user) if user else None,
            detalle=event.detalle,
            fecha_hora=event.fecha_hora,
        )
        for event, user in rows
    ]
    return page_of(elements, total, page)
