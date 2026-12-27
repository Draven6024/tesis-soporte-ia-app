"""Endpoints para que el administrador gestione los permisos de cada rol."""

from fastapi import APIRouter
from pydantic import BaseModel, StrictBool

from app.api.errors import COMMON_ERRORS, ErrorResponse
from app.api.security import CurrentUser, DatabaseSession
from app.models import Rol
from app.services.changes import change
from app.services.permissions import (
    Permiso,
    change_role_permission,
    list_role_permissions,
)

router = APIRouter(prefix="/permissions", tags=["Permisos"], responses=COMMON_ERRORS)


class RolePermission(BaseModel):
    rol: Rol
    permiso: Permiso
    # Solo true o false: con el tipo normal, textos como "off" también se aceptarían.
    habilitado: StrictBool


@router.get("")
def list_permissions(
    current: CurrentUser, session: DatabaseSession
) -> list[RolePermission]:
    """Permisos que se pueden configurar en la proveedora del administrador."""
    return [
        RolePermission(rol=rol, permiso=permiso, habilitado=habilitado)
        for rol, permiso, habilitado in list_role_permissions(
            session, current.access.usuario_id
        )
    ]


@router.patch("", responses={400: {"model": ErrorResponse}})
def change_permission(
    data: RolePermission, current: CurrentUser, session: DatabaseSession
) -> RolePermission:
    """Habilita o deshabilita un permiso. Afecta a la petición siguiente."""
    with change(session, current, Permiso.PERMISOS_GESTIONAR) as in_progress:
        change_role_permission(
            session,
            current.access.usuario_id,
            rol=data.rol,
            permiso=data.permiso,
            habilitado=data.habilitado,
            limit_wait=in_progress.limit_wait,
        )
    return data
