"""Endpoints para resolver, confirmar, continuar y reabrir una incidencia."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter
from pydantic import AwareDatetime, BaseModel, Field

from app.api.errors import COMMON_ERRORS, CONFLICT
from app.api.incidents import IncidentForClient, IncidentForSupport, incident_response
from app.api.pages import RecordId
from app.api.security import CurrentUser, DatabaseSession
from app.services import resolution as service

router = APIRouter(tags=["Resolución"], responses=COMMON_ERRORS | CONFLICT)


class NewSolution(BaseModel):
    identificador_envio: UUID = Field(
        description="Uno por solución. Repetir la petición con el mismo no la repite"
    )


class SolutionAnswer(BaseModel):
    """A cuál se responde: una respuesta atrasada no debe valer para otra posterior."""

    fecha_resolucion: AwareDatetime = Field(
        description="La de la incidencia, tal como se recibió"
    )


class ClosureToReopen(BaseModel):
    fecha_cierre: AwareDatetime = Field(
        description="La de la incidencia, tal como se recibió"
    )


class Rating(SolutionAnswer):
    calificacion: Annotated[
        int, Field(strict=True, ge=1, le=5, description="Estrellas. Es obligatoria")
    ]


@router.post("/incidents/{id}/resolve")
def resolve_incident(
    id: RecordId, data: NewSolution, current: CurrentUser, session: DatabaseSession
) -> IncidentForSupport:
    """Solo su responsable. El cliente tiene 48 horas para confirmar."""
    return incident_response(
        service.resolve_incident(session, current, id, data.identificador_envio)
    )


@router.post("/incidents/{id}/confirm")
def confirm_incident(
    id: RecordId, data: Rating, current: CurrentUser, session: DatabaseSession
) -> IncidentForClient:
    """Cierra la incidencia. Lo hace la persona afectada o su jefe."""
    return incident_response(
        service.confirm_incident(session, current, id, **data.model_dump())
    )


@router.post("/incidents/{id}/continue")
def continue_incident(
    id: RecordId, data: SolutionAnswer, current: CurrentUser, session: DatabaseSession
) -> IncidentForClient:
    """«El problema continúa», dentro de las 48 horas."""
    return incident_response(
        service.continue_incident(session, current, id, **data.model_dump())
    )


@router.post("/incidents/{id}/reopen")
def reopen_incident(
    id: RecordId, data: ClosureToReopen, current: CurrentUser, session: DatabaseSession
) -> IncidentForClient:
    """Solo si se cerró por falta de confirmación."""
    return incident_response(
        service.reopen_incident(session, current, id, **data.model_dump())
    )
