"""Endpoints de clientes, RUC y direcciones."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.api.errors import (
    COMMON_ERRORS,
    CONFLICT,
    AffectedUsersResponse,
    ErrorResponse,
)
from app.api.pages import (
    CurrentPage,
    OnlyActive,
    Page,
    RecordId,
    clean,
    page_of,
)
from app.api.security import CurrentUser, DatabaseSession
from app.models import ClienteEmpresarial, DireccionRuc, Ruc
from app.services import organizations as service

router = APIRouter(responses=COMMON_ERRORS)

# Puede impedirlo que sea la dirección principal de alguien: se indica de quién.
AFFECTED = {409: {"model": AffectedUsersResponse | ErrorResponse}}

# --- Lo que se recibe ---


Nombre = Annotated[str, clean(ClienteEmpresarial, "nombre")]
Correo = Annotated[str, clean(ClienteEmpresarial, "correo")]
Telefono = Annotated[str | None, clean(ClienteEmpresarial, "telefono")]
NumeroRuc = Annotated[str, clean(Ruc, "numero_ruc")]
RazonSocial = Annotated[str, clean(Ruc, "razon_social")]
Direccion = Annotated[str, clean(DireccionRuc, "direccion")]


class NewRuc(BaseModel):
    numero_ruc: NumeroRuc
    razon_social: RazonSocial
    direccion: Direccion

    def to_service(self) -> service.NewRuc:
        return service.NewRuc(**self.model_dump())


class NewClient(BaseModel):
    nombre: Nombre
    correo: Correo
    telefono: Telefono = None
    ruc: NewRuc


# En los cambios, lo que no se envía no cambia. Los valores por defecto solo indican que
# el campo es opcional: enviar null se rechaza, salvo en el teléfono, que así se borra.
class ClientChanges(BaseModel):
    nombre: Nombre = Field(default=None)
    correo: Correo = Field(default=None)
    telefono: Telefono = None


class RucChanges(BaseModel):
    razon_social: RazonSocial = Field(default=None)
    numero_ruc: NumeroRuc = Field(default=None)
    confirma_correccion: StrictBool = Field(
        default=False,
        description="Obligatorio para cambiar el número. Quien lo envía declara: "
        f"«{service.CORRECTION_STATEMENT}» Queda en la auditoría.",
    )


class RucDeactivation(BaseModel):
    confirma_ultimo_ruc: StrictBool = Field(
        default=False,
        description="Obligatorio si es el último RUC activo del cliente",
    )


class AddressText(BaseModel):
    direccion: Direccion


# --- Lo que se devuelve ---


class _Record(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    fecha_registro: datetime


class ClientResponse(_Record):
    nombre: str
    correo: str
    telefono: str | None
    activo: bool = Field(validation_alias="estado")


class RucResponse(_Record):
    cliente_empresarial_id: int
    numero_ruc: str
    razon_social: str
    activo: bool = Field(validation_alias="estado")


class AddressResponse(BaseModel):
    id: int
    ruc_id: int
    direccion: str
    activo: bool = Field(description="Falso también si su RUC está inactivo")
    fecha_registro: datetime


class CreatedRuc(BaseModel):
    ruc: RucResponse
    direccion: AddressResponse


class CreatedClient(CreatedRuc):
    cliente: ClientResponse


def address_response(row: DireccionRuc, ruc_is_active: bool = True) -> AddressResponse:
    return AddressResponse(
        id=row.id,
        ruc_id=row.ruc_id,
        direccion=row.direccion,
        activo=row.estado and ruc_is_active,
        fecha_registro=row.fecha_registro,
    )


# --- Clientes ---


@router.get("/clients", tags=["Clientes"])
def list_clients(
    current: CurrentUser,
    session: DatabaseSession,
    page: CurrentPage,
    activo: OnlyActive = None,
) -> Page[ClientResponse]:
    """Clientes de la proveedora, por nombre. El jefe solo ve su empresa."""
    rows, total = service.list_clients(
        session,
        current.access.usuario_id,
        activo=activo,
        limit=page.por_pagina,
        offset=page.offset,
    )
    return page_of([ClientResponse.model_validate(row) for row in rows], total, page)


@router.post("/clients", status_code=201, tags=["Clientes"], responses=CONFLICT)
def register_client(
    data: NewClient, current: CurrentUser, session: DatabaseSession
) -> CreatedClient:
    """Registra un cliente con su primer RUC y su dirección: todo o nada."""
    client, ruc, address = service.register_client(
        session,
        current,
        nombre=data.nombre,
        correo=data.correo,
        telefono=data.telefono,
        ruc=data.ruc.to_service(),
    )
    return CreatedClient(
        cliente=ClientResponse.model_validate(client),
        ruc=RucResponse.model_validate(ruc),
        direccion=address_response(address),
    )


@router.get("/clients/{id}", tags=["Clientes"])
def get_client(
    id: RecordId, current: CurrentUser, session: DatabaseSession
) -> ClientResponse:
    client = service.get_client(session, current.access.usuario_id, id)
    return ClientResponse.model_validate(client)


@router.patch("/clients/{id}", tags=["Clientes"], responses=CONFLICT)
def change_client(
    id: RecordId, data: ClientChanges, current: CurrentUser, session: DatabaseSession
) -> ClientResponse:
    """Cambia solo los datos enviados."""
    client = service.change_client(
        session, current, id, data.model_dump(exclude_unset=True)
    )
    return ClientResponse.model_validate(client)


@router.post("/clients/{id}/deactivate", tags=["Clientes"])
def deactivate_client(
    id: RecordId, current: CurrentUser, session: DatabaseSession
) -> ClientResponse:
    """Suspende a un cliente y cierra las sesiones de todos sus usuarios.

    Sus incidencias no cerradas quedan suspendidas: se pueden consultar, sin plazos.
    """
    client = service.change_client_state(
        session, current, id, activo=False
    )
    return ClientResponse.model_validate(client)


@router.post("/clients/{id}/reactivate", tags=["Clientes"])
def reactivate_client(
    id: RecordId, current: CurrentUser, session: DatabaseSession
) -> ClientResponse:
    """Reactiva a un cliente. Sus usuarios deben iniciar sesión de nuevo.

    Sus incidencias se recuperan con sus plazos completos, salvo las de un RUC
    inactivo. Si su técnico ya no está activo, vuelven a la bandeja.
    """
    client = service.change_client_state(
        session, current, id, activo=True
    )
    return ClientResponse.model_validate(client)


# --- RUC ---


@router.get("/clients/{id}/rucs", tags=["RUC"])
def list_rucs(
    id: RecordId,
    current: CurrentUser,
    session: DatabaseSession,
    page: CurrentPage,
    activo: OnlyActive = None,
) -> Page[RucResponse]:
    """RUC de un cliente."""
    rows, total = service.list_rucs(
        session,
        current.access.usuario_id,
        id,
        activo=activo,
        limit=page.por_pagina,
        offset=page.offset,
    )
    return page_of([RucResponse.model_validate(row) for row in rows], total, page)


@router.post("/clients/{id}/rucs", status_code=201, tags=["RUC"], responses=CONFLICT)
def register_ruc(
    id: RecordId, data: NewRuc, current: CurrentUser, session: DatabaseSession
) -> CreatedRuc:
    """Añade un RUC con su primera dirección: todo o nada."""
    ruc, address = service.register_ruc(
        session, current, id, data.to_service()
    )
    return CreatedRuc(
        ruc=RucResponse.model_validate(ruc), direccion=address_response(address)
    )


@router.patch(
    "/rucs/{id}",
    tags=["RUC"],
    responses=CONFLICT | {400: {"model": ErrorResponse}},
)
def change_ruc(
    id: RecordId, data: RucChanges, current: CurrentUser, session: DatabaseSession
) -> RucResponse:
    """Cambia la razón social o corrige un número mal escrito.

    No sirve para sustituir una entidad por otra: para eso se registra otro RUC.
    """
    ruc = service.change_ruc(
        session,
        current,
        id,
        **data.model_dump(exclude_unset=True),
    )
    return RucResponse.model_validate(ruc)


@router.post("/rucs/{id}/deactivate", tags=["RUC"], responses=AFFECTED)
def deactivate_ruc(
    id: RecordId,
    current: CurrentUser,
    session: DatabaseSession,
    data: RucDeactivation | None = None,
) -> RucResponse:
    """Desactiva un RUC y, con él, sus direcciones.

    Sus incidencias no cerradas quedan suspendidas: se pueden consultar, sin plazos.
    """
    ruc = service.change_ruc_state(
        session,
        current,
        id,
        activo=False,
        confirma_ultimo_ruc=data is not None and data.confirma_ultimo_ruc,
    )
    return RucResponse.model_validate(ruc)


@router.post("/rucs/{id}/reactivate", tags=["RUC"], responses=CONFLICT)
def reactivate_ruc(
    id: RecordId, current: CurrentUser, session: DatabaseSession
) -> RucResponse:
    """Reactiva un RUC. Vuelven a estar activas las direcciones que lo estaban.

    Sus incidencias se recuperan con sus plazos completos. Si su técnico ya no está
    activo, vuelven a la bandeja.
    """
    ruc = service.change_ruc_state(
        session, current, id, activo=True
    )
    return RucResponse.model_validate(ruc)


# --- Direcciones ---


@router.get("/rucs/{id}/addresses", tags=["Direcciones"])
def list_addresses(
    id: RecordId,
    current: CurrentUser,
    session: DatabaseSession,
    page: CurrentPage,
    activo: OnlyActive = None,
) -> Page[AddressResponse]:
    """Direcciones de un RUC."""
    rows, ruc_is_active, total = service.list_addresses(
        session,
        current.access.usuario_id,
        id,
        activo=activo,
        limit=page.por_pagina,
        offset=page.offset,
    )
    return page_of([address_response(row, ruc_is_active) for row in rows], total, page)


@router.post(
    "/rucs/{id}/addresses",
    status_code=201,
    tags=["Direcciones"],
    responses=CONFLICT,
)
def register_address(
    id: RecordId, data: AddressText, current: CurrentUser, session: DatabaseSession
) -> AddressResponse:
    return address_response(
        service.register_address(
            session, current, id, data.direccion
        )
    )


@router.patch("/addresses/{id}", tags=["Direcciones"], responses=CONFLICT)
def change_address(
    id: RecordId, data: AddressText, current: CurrentUser, session: DatabaseSession
) -> AddressResponse:
    """Corrige el texto de una dirección. Un local nuevo se registra aparte."""
    return address_response(
        service.change_address(session, current, id, data.direccion)
    )


@router.post("/addresses/{id}/deactivate", tags=["Direcciones"], responses=AFFECTED)
def deactivate_address(
    id: RecordId, current: CurrentUser, session: DatabaseSession
) -> AddressResponse:
    """Desactiva una dirección, salvo la última activa de su RUC."""
    return address_response(
        service.change_address_state(
            session, current, id, activo=False
        )
    )


@router.post("/addresses/{id}/reactivate", tags=["Direcciones"], responses=CONFLICT)
def reactivate_address(
    id: RecordId, current: CurrentUser, session: DatabaseSession
) -> AddressResponse:
    return address_response(
        service.change_address_state(
            session, current, id, activo=True
        )
    )
