"""Endpoints de técnicos, jefes, trabajadores y sus direcciones asignadas."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.api.errors import COMMON_ERRORS, CONFLICT, ErrorResponse
from app.api.hashing import run_hashing
from app.api.organizations import AddressResponse, address_response
from app.api.pages import (
    MAX_ID,
    CurrentPage,
    OnlyActive,
    Page,
    RecordId,
    clean,
    page_of,
)
from app.api.security import CurrentUser, DatabaseSession
from app.models import Rol, Usuario, UsuarioDireccion
from app.services import users as service

router = APIRouter(responses=COMMON_ERRORS)


# --- Lo que se recibe ---

Nombres = Annotated[str, clean(Usuario, "nombres")]
Apellidos = Annotated[str, clean(Usuario, "apellidos")]
Correo = Annotated[str, clean(Usuario, "correo", required=True)]
Telefono = Annotated[str | None, clean(Usuario, "telefono")]
AddressId = Annotated[int, Field(ge=1, le=MAX_ID)]


class NewStaff(BaseModel):
    """Datos de un técnico o de un jefe."""

    nombres: Nombres
    apellidos: Apellidos
    correo: Correo
    telefono: Telefono = None


class NewWorker(BaseModel):
    nombres: Nombres
    apellidos: Apellidos
    correo: Annotated[str | None, clean(Usuario, "correo")] = Field(
        default=None, description="Sin él, se genera un nombre de usuario"
    )
    telefono: Telefono = None
    direccion_principal_id: AddressId


# Como en los clientes: lo que no se envía no cambia.
class UserChanges(BaseModel):
    nombres: Nombres = Field(default=None)
    apellidos: Apellidos = Field(default=None)
    telefono: Telefono = None


class Reactivation(BaseModel):
    direccion_principal_id: AddressId | None = Field(
        default=None,
        description="Solo para un trabajador: sustituye a su dirección principal",
    )


class EmailCorrection(BaseModel):
    correo: Correo
    confirma_identidad: StrictBool = Field(
        default=False,
        description="Obligatorio. Quien lo envía declara: "
        f"«{service.EMAIL_STATEMENT}» Queda en la auditoría.",
    )


class Assignments(BaseModel):
    principal_id: AddressId | None = Field(
        description="Obligatoria para un trabajador; null si un jefe no tiene"
    )
    adicionales: set[AddressId]


# --- Lo que se devuelve ---


class UserSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    rol: Rol
    cliente_empresarial_id: int | None
    nombres: str
    apellidos: str
    correo: str | None
    nombre_usuario: str | None
    telefono: str | None
    activo: bool = Field(validation_alias="estado")
    fecha_registro: datetime


class CreatedUser(BaseModel):
    usuario: UserSummary
    # Sin repr: no debe aparecer si el objeto se escribe en un registro.
    contrasena_temporal: str = Field(repr=False, description="Solo se muestra esta vez")


class RecoveryLinkResponse(BaseModel):
    token: str = Field(repr=False, description="Solo se muestra esta vez. Sirve una vez")
    fecha_expiracion: datetime


class AssignmentResponse(BaseModel):
    es_principal: bool
    fecha_asignacion: datetime
    direccion: AddressResponse


def _assignment(row: UsuarioDireccion) -> AssignmentResponse:
    address = row.direccion_ruc
    return AssignmentResponse(
        es_principal=row.es_principal,
        fecha_asignacion=row.fecha_asignacion,
        direccion=address_response(address, address.ruc.estado),
    )


# --- Registrar y listar ---


async def _register(
    session: DatabaseSession,
    current: CurrentUser,
    rol: Rol,
    client_id: int | None,
    data: NewStaff | NewWorker,
) -> CreatedUser:
    user, password = await run_hashing(
        lambda: service.register_user(
            session, current, rol, client_id, **data.model_dump()
        )
    )
    return CreatedUser(
        usuario=UserSummary.model_validate(user),
        contrasena_temporal=password.get_secret_value(),
    )


def _list_client_users(
    session: DatabaseSession,
    current: CurrentUser,
    rol: Rol,
    client_id: int,
    page: CurrentPage,
    activo: bool | None,
) -> Page[UserSummary]:
    rows, total = service.list_client_users(
        session,
        current.access.usuario_id,
        client_id,
        rol,
        activo=activo,
        limit=page.por_pagina,
        offset=page.offset,
    )
    return page_of([UserSummary.model_validate(row) for row in rows], total, page)


@router.get("/technicians", tags=["Técnicos"])
def list_technicians(
    current: CurrentUser,
    session: DatabaseSession,
    page: CurrentPage,
    activo: OnlyActive = None,
) -> Page[UserSummary]:
    """Técnicos de la proveedora. Solo para el administrador."""
    rows, total = service.list_technicians(
        session,
        current.access.usuario_id,
        activo=activo,
        limit=page.por_pagina,
        offset=page.offset,
    )
    return page_of([UserSummary.model_validate(row) for row in rows], total, page)


@router.post("/technicians", status_code=201, tags=["Técnicos"], responses=CONFLICT)
async def register_technician(
    data: NewStaff, current: CurrentUser, session: DatabaseSession
) -> CreatedUser:
    """Registra un técnico. Solo para el administrador."""
    return await _register(session, current, Rol.TECNICO, None, data)


@router.get("/clients/{id}/managers", tags=["Jefes"])
def list_managers(
    id: RecordId,
    current: CurrentUser,
    session: DatabaseSession,
    page: CurrentPage,
    activo: OnlyActive = None,
) -> Page[UserSummary]:
    return _list_client_users(session, current, Rol.JEFE_MYPE, id, page, activo)


@router.post(
    "/clients/{id}/managers", status_code=201, tags=["Jefes"], responses=CONFLICT
)
async def register_manager(
    id: RecordId, data: NewStaff, current: CurrentUser, session: DatabaseSession
) -> CreatedUser:
    return await _register(session, current, Rol.JEFE_MYPE, id, data)


@router.get("/clients/{id}/workers", tags=["Trabajadores"])
def list_workers(
    id: RecordId,
    current: CurrentUser,
    session: DatabaseSession,
    page: CurrentPage,
    activo: OnlyActive = None,
) -> Page[UserSummary]:
    return _list_client_users(session, current, Rol.TRABAJADOR, id, page, activo)


@router.post(
    "/clients/{id}/workers",
    status_code=201,
    tags=["Trabajadores"],
    responses=CONFLICT,
)
async def register_worker(
    id: RecordId, data: NewWorker, current: CurrentUser, session: DatabaseSession
) -> CreatedUser:
    """Registra un trabajador con su dirección principal."""
    return await _register(session, current, Rol.TRABAJADOR, id, data)


# --- Una cuenta ---


@router.get("/users/{id}", tags=["Cuentas"])
def get_user(
    id: RecordId, current: CurrentUser, session: DatabaseSession
) -> UserSummary:
    user = service.get_user(session, current.access.usuario_id, id)
    return UserSummary.model_validate(user)


@router.patch("/users/{id}", tags=["Cuentas"], responses=CONFLICT)
def change_user(
    id: RecordId, data: UserChanges, current: CurrentUser, session: DatabaseSession
) -> UserSummary:
    """Cambia nombres, apellidos o teléfono: solo los datos enviados."""
    user = service.change_user(
        session, current, id, data.model_dump(exclude_unset=True)
    )
    return UserSummary.model_validate(user)


@router.post(
    "/users/{id}/email-correction",
    tags=["Cuentas"],
    responses=CONFLICT | {400: {"model": ErrorResponse}},
)
def correct_email(
    id: RecordId, data: EmailCorrection, current: CurrentUser, session: DatabaseSession
) -> UserSummary:
    """Corrige un correo mal escrito y cierra las sesiones de esa cuenta.

    Si la cuenta ya se ha usado, solo puede hacerlo el administrador.
    """
    user = service.correct_email(
        session,
        current,
        id,
        data.correo,
        confirma_identidad=data.confirma_identidad,
    )
    return UserSummary.model_validate(user)


@router.post("/users/{id}/deactivate", tags=["Cuentas"], responses=CONFLICT)
def deactivate_user(
    id: RecordId, current: CurrentUser, session: DatabaseSession
) -> UserSummary:
    """Suspende una cuenta y cierra todas sus sesiones.

    Las incidencias que atendía un técnico vuelven a la bandeja.
    """
    user = service.deactivate_user(session, current, id)
    return UserSummary.model_validate(user)


@router.post("/users/{id}/reactivate", tags=["Cuentas"], responses=CONFLICT)
def reactivate_user(
    id: RecordId,
    current: CurrentUser,
    session: DatabaseSession,
    data: Reactivation | None = None,
) -> UserSummary:
    """Reactiva una cuenta. Un trabajador necesita una dirección principal activa."""
    user = service.reactivate_user(
        session,
        current,
        id,
        direccion_principal_id=data.direccion_principal_id if data else None,
    )
    return UserSummary.model_validate(user)


# --- Recuperación de la contraseña ---


@router.post(
    "/users/{id}/recovery-link",
    status_code=201,
    tags=["Recuperación"],
    responses=CONFLICT | {429: {"model": ErrorResponse}},
)
def generate_link(
    id: RecordId, current: CurrentUser, session: DatabaseSession
) -> RecoveryLinkResponse:
    """Genera un enlace y revoca el anterior. Solo para el administrador.

    Antes hay que verificar la identidad de la persona: quien reciba el enlace podrá
    fijar su contraseña.
    """
    link = service.generate_link(session, current, id)
    return RecoveryLinkResponse(
        token=link.token.get_secret_value(), fecha_expiracion=link.fecha_expiracion
    )


@router.post(
    "/users/{id}/recovery-link/revoke",
    status_code=204,
    tags=["Recuperación"],
    responses=CONFLICT,
)
def revoke_link(id: RecordId, current: CurrentUser, session: DatabaseSession) -> None:
    """Revoca el enlace pendiente, si lo hay. Solo para el administrador."""
    service.revoke_link(session, current, id)


# --- Direcciones asignadas ---


@router.get("/users/{id}/addresses", tags=["Asignaciones"])
def list_assignments(
    id: RecordId, current: CurrentUser, session: DatabaseSession
) -> list[AssignmentResponse]:
    """Direcciones asignadas a una persona. Primero, la principal."""
    rows = service.list_assignments(session, current.access.usuario_id, id)
    return [_assignment(row) for row in rows]


@router.put("/users/{id}/addresses", tags=["Asignaciones"], responses=CONFLICT)
def set_assignments(
    id: RecordId, data: Assignments, current: CurrentUser, session: DatabaseSession
) -> list[AssignmentResponse]:
    """Sustituye todas sus direcciones por las enviadas. El historial se conserva."""
    rows = service.set_assignments(
        session,
        current,
        id,
        principal_id=data.principal_id,
        adicionales=data.adicionales,
    )
    return [_assignment(row) for row in rows]
