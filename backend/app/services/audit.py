"""Auditoría: anotar quién hizo qué. No hay funciones para modificar ni borrar."""

from collections.abc import Collection
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Incidencia, RegistroActividad
from app.services.batches import add_for_each


class Accion(StrEnum):
    """Acciones que se anotan. Cada módulo añadirá las suyas."""

    PERMISO_MODIFICADO = "PERMISO_MODIFICADO"
    RUC_CORREGIDO = "RUC_CORREGIDO"
    CORREO_CORREGIDO = "CORREO_CORREGIDO"
    ENLACE_GENERADO = "ENLACE_GENERADO"
    ENLACE_REVOCADO = "ENLACE_REVOCADO"
    CLIENTE_DESACTIVADO = "CLIENTE_DESACTIVADO"
    CLIENTE_REACTIVADO = "CLIENTE_REACTIVADO"
    RUC_DESACTIVADO = "RUC_DESACTIVADO"
    RUC_REACTIVADO = "RUC_REACTIVADO"
    DIRECCION_DESACTIVADA = "DIRECCION_DESACTIVADA"
    DIRECCION_REACTIVADA = "DIRECCION_REACTIVADA"
    CUENTA_DESACTIVADA = "CUENTA_DESACTIVADA"
    CUENTA_REACTIVADA = "CUENTA_REACTIVADA"
    INCIDENCIA_SUSPENDIDA = "INCIDENCIA_SUSPENDIDA"
    INCIDENCIA_RECUPERADA = "INCIDENCIA_RECUPERADA"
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


def record_incidents(
    session: Session,
    incidents: Collection[Incidencia],
    *,
    usuario_id: int,
    accion: Accion,
    detalle: dict[str, Any],
    when: datetime,
) -> None:
    """Lo mismo para muchas incidencias, con una sola consulta y la misma hora."""
    add_for_each(
        session,
        incidents,
        RegistroActividad,
        empresa_proveedora_id=Incidencia.empresa_proveedora_id,
        usuario_id=usuario_id,
        accion=accion,
        entidad=Incidencia.__tablename__,
        entidad_id=Incidencia.id,
        detalle=detalle,
        fecha_hora=when,
    )
