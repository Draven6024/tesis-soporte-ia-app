"""Historial de una incidencia: qué pasó, quién lo hizo y cuándo."""

from collections.abc import Collection
from enum import StrEnum
from typing import Any

from sqlalchemy import SQLColumnExpression
from sqlalchemy.orm import Session

from app.models import EventoIncidencia, Incidencia
from app.services.batches import add_for_each


class Evento(StrEnum):
    """Lo que se anota en el historial de una incidencia."""

    REPORTADA = "REPORTADA"
    ATENCION_SOLICITADA = "ATENCION_SOLICITADA"
    TITULO_CORREGIDO = "TITULO_CORREGIDO"
    ATENCION_ACEPTADA = "ATENCION_ACEPTADA"
    ASIGNACION_RESERVADA = "ASIGNACION_RESERVADA"
    ASIGNACION_RECHAZADA = "ASIGNACION_RECHAZADA"
    ASIGNACION_CANCELADA = "ASIGNACION_CANCELADA"
    DERIVACION_SOLICITADA = "DERIVACION_SOLICITADA"
    DERIVACION_ACEPTADA = "DERIVACION_ACEPTADA"
    DERIVACION_RECHAZADA = "DERIVACION_RECHAZADA"
    DERIVACION_CANCELADA = "DERIVACION_CANCELADA"
    INTERVENCION = "INTERVENCION"
    PRIORIDAD_CAMBIADA = "PRIORIDAD_CAMBIADA"
    RESUELTA = "RESUELTA"
    CONFIRMADA = "CONFIRMADA"
    PROBLEMA_CONTINUA = "PROBLEMA_CONTINUA"
    CERRADA_SIN_CONFIRMAR = "CERRADA_SIN_CONFIRMAR"
    REABIERTA = "REABIERTA"
    DEVUELTA_A_BANDEJA = "DEVUELTA_A_BANDEJA"
    SUSPENDIDA = "SUSPENDIDA"
    RECUPERADA = "RECUPERADA"


def note(
    session: Session,
    incidencia_id: int,
    tipo: Evento,
    usuario_id: int | None = None,
    **detalle,
) -> None:
    """Lo anota, sin textos de los mensajes. Sin usuario_id, lo hizo el sistema."""
    session.add(
        EventoIncidencia(
            incidencia_id=incidencia_id,
            usuario_id=usuario_id,
            tipo=tipo,
            detalle=detalle,
        )
    )


def note_all(
    session: Session,
    incidents: Collection[Incidencia],
    tipo: Evento,
    usuario_id: int | None,
    detalle: dict[str, Any] | SQLColumnExpression,
) -> None:
    """Lo anota en todas, con una sola consulta."""
    add_for_each(
        session,
        incidents,
        EventoIncidencia,
        incidencia_id=Incidencia.id,
        usuario_id=usuario_id,
        tipo=tipo,
        detalle=detalle,
    )
