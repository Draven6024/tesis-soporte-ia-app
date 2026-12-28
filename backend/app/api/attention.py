"""Endpoints de la atención: bandeja común, reservas, derivaciones e intervenciones.

Antes de aceptar solo se muestra el número de la incidencia, la fecha y la hora.
"""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from app.api.errors import COMMON_ERRORS, CONFLICT
from app.api.incidents import (
    BodyId,
    IncidentForSupport,
    IncidentResponse,
    PersonResponse,
    RucToReport,
    incident_response,
)
from app.api.pages import CurrentPage, Page, RecordId, clean, page_of
from app.api.security import (
    CurrentUser,
    DatabaseSession,
    IncidentDataSnapshot,
    IncidentSnapshot,
    OffersSnapshot,
    SnapshotSession,
    TraySnapshot,
)
from app.models import DerivacionIncidencia, Incidencia, Rol
from app.models.incidents import (
    EstadoAsignacion,
    EstadoDerivacion,
    MotivoFin,
    OrigenAsignacion,
    Prioridad,
)
from app.services import attention as service
from app.services.attention import TipoPendiente

router = APIRouter(tags=["Atención"], responses=COMMON_ERRORS)

Motivo = Annotated[str, clean(DerivacionIncidencia, "motivo")]


# --- Lo que se recibe ---


class TechnicianChoice(BaseModel):
    tecnico_id: BodyId


class Offer(BaseModel):
    """A cuál se responde: una respuesta atrasada no debe valer para otra posterior."""

    oferta_id: BodyId = Field(description="El número de la reserva o la derivación")


class NewTransfer(TechnicianChoice):
    motivo: Motivo


class NewIntervention(BaseModel):
    descripcion: Motivo


class PriorityChange(BaseModel):
    prioridad: Prioridad
    motivo: Annotated[str, clean(Incidencia, "motivo_prioridad", required=True)]


# --- Lo que se devuelve ---


class WaitingIncident(BaseModel):
    """Vista previa. No debe añadirse nada más: todavía no la ha aceptado."""

    incidencia_id: int
    fecha: datetime = Field(description="Desde cuándo espera")


class PendingAnswer(WaitingIncident):
    tipo: TipoPendiente
    oferta_id: int = Field(description="Hay que indicarlo al responder")


class AssignmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    origen: OrigenAsignacion
    estado: EstadoAsignacion
    fecha_creacion: datetime
    fecha_inicio: datetime | None
    fecha_fin: datetime | None
    motivo_fin: MotivoFin | None


class AssignmentOf(AssignmentResponse):
    tecnico: PersonResponse


class TransferResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    motivo: str
    estado: EstadoDerivacion
    fecha_creacion: datetime
    fecha_respuesta: datetime | None


class TransferBetween(TransferResponse):
    origen: PersonResponse
    destino: PersonResponse


class AttentionHistory(BaseModel):
    asignaciones: list[AssignmentOf]
    derivaciones: list[TransferBetween]


class AddressOfPerson(BaseModel):
    direccion: str
    es_principal: bool
    activa: bool = Field(description="Lo están la dirección y su RUC")
    ruc: RucToReport


class AffectedPerson(PersonResponse):
    rol: Rol
    correo: str | None
    telefono: str | None
    direcciones: list[AddressOfPerson] = Field(description="Primero, la principal")


# --- Antes de aceptar ---


@router.get("/attention/tray")
def list_tray(
    current: CurrentUser, session: TraySnapshot, page: CurrentPage
) -> Page[WaitingIncident]:
    """La bandeja común de la proveedora. Primero, lo que lleva más tiempo."""
    rows, total = service.list_tray(
        session, current.access.usuario_id, limit=page.por_pagina, offset=page.offset
    )
    elements = [WaitingIncident(incidencia_id=id, fecha=date) for id, date in rows]
    return page_of(elements, total, page)


@router.get("/attention/pending")
def list_pending(
    current: CurrentUser, session: OffersSnapshot, page: CurrentPage
) -> Page[PendingAnswer]:
    """Reservas y derivaciones que esperan mi respuesta."""
    rows, total = service.list_pending_for(
        session, current.access.usuario_id, limit=page.por_pagina, offset=page.offset
    )
    elements = [
        PendingAnswer(tipo=kind, oferta_id=offer, incidencia_id=id, fecha=date)
        for kind, offer, id, date in rows
    ]
    return page_of(elements, total, page)


@router.get("/attention/technicians")
def list_colleagues(
    current: CurrentUser, session: SnapshotSession
) -> list[PersonResponse]:
    """Los demás técnicos activos, para elegir a quién derivar o asignar."""
    people = service.list_colleagues(session, current.access.usuario_id)
    return [PersonResponse.model_validate(person) for person in people]


@router.post("/incidents/{id}/accept", responses=CONFLICT)
def accept_incident(
    id: RecordId, current: CurrentUser, session: DatabaseSession
) -> IncidentForSupport:
    """Acepta una de la bandeja o la que se le reservó. Gana la primera persona."""
    return incident_response(service.accept_incident(session, current, id))


# --- Pedir un técnico ---


@router.post("/incidents/{id}/attention-request", responses=CONFLICT)
def ask_for_technician(
    id: RecordId, current: CurrentUser, session: DatabaseSession
) -> IncidentResponse:
    """«Hablar con un técnico». Si ya hay una atención pendiente o en curso, no repite."""
    return incident_response(service.ask_for_technician(session, current, id))


# --- Reservas del administrador ---


@router.post("/incidents/{id}/assignment", responses=CONFLICT)
def reserve_for(
    id: RecordId, data: TechnicianChoice, current: CurrentUser, session: DatabaseSession
) -> IncidentForSupport:
    """La reserva para un técnico, que debe aceptarla. Solo el administrador."""
    return incident_response(service.reserve_for(session, current, id, data.tecnico_id))


@router.post("/incidents/{id}/assignment/cancel", responses=CONFLICT)
def cancel_reservation(
    id: RecordId, data: Offer, current: CurrentUser, session: DatabaseSession
) -> IncidentForSupport:
    return incident_response(
        service.cancel_reservation(session, current, id, data.oferta_id)
    )


@router.post("/incidents/{id}/assignment/reject", status_code=204, responses=CONFLICT)
def reject_reservation(
    id: RecordId, data: Offer, current: CurrentUser, session: DatabaseSession
) -> None:
    """El técnico no la acepta y vuelve a la bandeja."""
    service.reject_reservation(session, current, id, data.oferta_id)


# --- Derivaciones ---


@router.post("/incidents/{id}/transfer", responses=CONFLICT)
def request_transfer(
    id: RecordId, data: NewTransfer, current: CurrentUser, session: DatabaseSession
) -> IncidentForSupport:
    """La propone a otro técnico. Hasta que acepte, el responsable es el mismo."""
    return incident_response(
        service.request_transfer(session, current, id, **data.model_dump())
    )


@router.post("/incidents/{id}/transfer/accept", responses=CONFLICT)
def accept_transfer(
    id: RecordId, data: Offer, current: CurrentUser, session: DatabaseSession
) -> IncidentForSupport:
    return incident_response(
        service.accept_transfer(session, current, id, data.oferta_id)
    )


@router.post("/incidents/{id}/transfer/reject", status_code=204, responses=CONFLICT)
def reject_transfer(
    id: RecordId, data: Offer, current: CurrentUser, session: DatabaseSession
) -> None:
    service.reject_transfer(session, current, id, data.oferta_id)


@router.post("/incidents/{id}/transfer/cancel", responses=CONFLICT)
def cancel_transfer(
    id: RecordId, data: Offer, current: CurrentUser, session: DatabaseSession
) -> IncidentForSupport:
    """El técnico de origen o el administrador."""
    return incident_response(
        service.cancel_transfer(session, current, id, data.oferta_id)
    )


# --- Trabajar en ella ---


@router.post("/incidents/{id}/interventions", responses=CONFLICT)
def record_intervention(
    id: RecordId, data: NewIntervention, current: CurrentUser, session: DatabaseSession
) -> IncidentForSupport:
    """Anota un trabajo hecho fuera del chat. El cliente no lo ve."""
    return incident_response(
        service.record_intervention(session, current, id, data.descripcion)
    )


@router.put("/incidents/{id}/priority", responses=CONFLICT)
def change_priority(
    id: RecordId, data: PriorityChange, current: CurrentUser, session: DatabaseSession
) -> IncidentForSupport:
    return incident_response(
        service.change_priority(session, current, id, **data.model_dump())
    )


@router.get("/incidents/{id}/affected-person")
def get_affected_person(
    id: RecordId, current: CurrentUser, session: IncidentDataSnapshot
) -> AffectedPerson:
    """El panel lateral del técnico: datos de la persona y sus direcciones."""
    found = service.get_affected_person(session, current.access.usuario_id, id)
    person = found.usuario
    return AffectedPerson(
        id=person.id,
        nombres=person.nombres,
        apellidos=person.apellidos,
        rol=person.rol,
        correo=person.correo,
        telefono=person.telefono,
        direcciones=[
            AddressOfPerson(
                direccion=address.direccion,
                es_principal=assigned.es_principal,
                activa=address.estado and ruc.estado,
                ruc=RucToReport.model_validate(ruc),
            )
            for assigned, address, ruc in found.direcciones
        ],
    )


@router.get("/incidents/{id}/assignments")
def get_attention_history(
    id: RecordId, current: CurrentUser, session: IncidentSnapshot
) -> AttentionHistory:
    """Responsables, reservas y derivaciones, en orden. El cliente no los ve."""

    def base(model, row):
        return model.model_validate(row).model_dump()

    person = PersonResponse.model_validate
    found = service.get_attention_history(session, current.access.usuario_id, id)
    return AttentionHistory(
        asignaciones=[
            AssignmentOf(**base(AssignmentResponse, row), tecnico=person(user))
            for row, user in found.asignaciones
        ],
        derivaciones=[
            TransferBetween(
                **base(TransferResponse, row),
                origen=person(origin),
                destino=person(destination),
            )
            for row, origin, destination in found.derivaciones
        ],
    )
