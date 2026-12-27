"""Auditoría: anotar quién hizo qué. No hay funciones para modificar ni borrar."""

from enum import StrEnum
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import RegistroActividad


class Accion(StrEnum):
    """Acciones que se anotan. Cada módulo añadirá las suyas."""

    PERMISO_MODIFICADO = "PERMISO_MODIFICADO"
    TOKEN_REUTILIZADO = "TOKEN_REUTILIZADO"


def record_activity(
    session: Session,
    *,
    empresa_proveedora_id: int,
    usuario_id: int | None,
    accion: Accion,
    entidad: str,
    entidad_id: int | None,
    detalle: dict[str, Any],
) -> None:
    """Añade una anotación a la transacción en curso.

    Se guarda o se descarta junto con el cambio que describe. El detalle nunca debe
    contener contraseñas, tokens ni sus hashes.
    """
    session.add(
        RegistroActividad(
            empresa_proveedora_id=empresa_proveedora_id,
            usuario_id=usuario_id,
            accion=accion,
            entidad=entidad,
            entidad_id=entidad_id,
            detalle=detalle,
            # La hora real. Por defecto sería la del inicio de la transacción, que
            # desordena la auditoría si una operación tuvo que esperar a otra.
            fecha_hora=func.clock_timestamp(),
        )
    )
    session.flush()
