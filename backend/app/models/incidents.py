"""Modelos de conversaciones, incidencias y su atención.

    Usuario (de un cliente) -> Conversacion -> Incidencia -> Mensaje, Solicitud...

Varias tablas repiten empresa_proveedora_id o cliente_empresarial_id. Una clave foránea
solo compara columnas de su tabla: con ellas, PostgreSQL garantiza que las personas, el
RUC y la incidencia sean de la misma organización.

La migración retira permisos para que la aplicación no pueda modificar ni borrar los
mensajes, el historial ni las evaluaciones, ni borrar lo demás.

Quedan para el backend, entre otras reglas: que el responsable coincida con la asignación
vigente, que el RUC esté activo al reportar y quién puede hacer cada cosa.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    SmallInteger,
    String,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.common import IdColumn, not_blank
from app.models.users import Usuario


class EstadoIncidencia(StrEnum):
    # Sin responsable, a la espera de atención. El cliente ve «Pendiente».
    ABIERTA = "ABIERTA"
    EN_ATENCION = "EN_ATENCION"
    # A la espera de que el cliente confirme.
    RESUELTA = "RESUELTA"
    CERRADA = "CERRADA"


class MotivoCierre(StrEnum):
    CONFIRMADA = "CONFIRMADA"
    FALTA_DE_CONFIRMACION = "FALTA_DE_CONFIRMACION"


class Prioridad(StrEnum):
    BAJA = "BAJA"
    MEDIA = "MEDIA"
    ALTA = "ALTA"
    CRITICA = "CRITICA"


class TipoMensaje(StrEnum):
    USUARIO = "USUARIO"
    # Lo escribe la aplicación, como el saludo al aceptar.
    SISTEMA = "SISTEMA"


class EstadoSolicitud(StrEnum):
    PENDIENTE = "PENDIENTE"
    ATENDIDA = "ATENDIDA"


class OrigenSolicitud(StrEnum):
    # Se creó al reportar el problema.
    REPORTE = "REPORTE"
    # «Hablar con un técnico».
    CLIENTE = "CLIENTE"
    REAPERTURA = "REAPERTURA"
    # La incidencia perdió a su técnico y volvió a la bandeja.
    DEVOLUCION = "DEVOLUCION"


class EstadoAsignacion(StrEnum):
    # Reservada por el administrador: el técnico todavía no ha aceptado.
    PENDIENTE = "PENDIENTE"
    VIGENTE = "VIGENTE"
    FINALIZADA = "FINALIZADA"
    RECHAZADA = "RECHAZADA"
    CANCELADA = "CANCELADA"


class OrigenAsignacion(StrEnum):
    BANDEJA = "BANDEJA"
    ADMINISTRADOR = "ADMINISTRADOR"
    DERIVACION = "DERIVACION"
    REAPERTURA = "REAPERTURA"


class MotivoFin(StrEnum):
    """Por qué dejó de ser responsable un técnico."""

    DERIVACION = "DERIVACION"
    SIN_RESPUESTA = "SIN_RESPUESTA"
    TECNICO_DESACTIVADO = "TECNICO_DESACTIVADO"
    CIERRE = "CIERRE"


class EstadoDerivacion(StrEnum):
    PENDIENTE = "PENDIENTE"
    ACEPTADA = "ACEPTADA"
    RECHAZADA = "RECHAZADA"
    CANCELADA = "CANCELADA"


def _one_of(column: str, values: type[StrEnum], name: str | None = None):
    options = ", ".join(f"'{value}'" for value in values)
    return CheckConstraint(f"{column} IN ({options})", name=name or f"{column}_valido")


def _incident_of_provider(table: str) -> ForeignKeyConstraint:
    """La incidencia es de la proveedora indicada en la fila."""
    return ForeignKeyConstraint(
        ["incidencia_id", "empresa_proveedora_id"],
        ["incidencia.id", "incidencia.empresa_proveedora_id"],
        name=f"fk_{table}_incidencia",
        ondelete="RESTRICT",
    )


def _staff_of_provider(table: str, column: str, name: str) -> ForeignKeyConstraint:
    """La persona es personal de soporte de la proveedora indicada en la fila.

    Los jefes y los trabajadores no tienen proveedora propia: nunca coinciden.
    """
    return ForeignKeyConstraint(
        [column, "empresa_proveedora_id"],
        ["usuario.id", "usuario.empresa_proveedora_id"],
        name=f"fk_{table}_{name}",
        ondelete="RESTRICT",
    )


def _now() -> Mapped[datetime]:
    """La hora real, y no la del inicio de la transacción, que pudo tener que esperar."""
    return mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


class Conversacion(IdColumn, Base):
    """Conversación permanente de un jefe o de un trabajador. Solo una por persona.

    Un técnico o un administrador no puede tenerla: no pertenece a ningún cliente.
    Al guardar, SQLAlchemy copia usuario_id y cliente_empresarial_id del usuario.
    """

    __tablename__ = "conversacion"
    __table_args__ = (
        UniqueConstraint("usuario_id"),
        # Destino de una clave compuesta de Incidencia.
        UniqueConstraint("id", "usuario_id", "cliente_empresarial_id"),
        ForeignKeyConstraint(
            ["usuario_id", "cliente_empresarial_id"],
            ["usuario.id", "usuario.cliente_empresarial_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint("fecha_actualizacion >= fecha_creacion", name="fechas"),
    )

    usuario_id: Mapped[int] = mapped_column(BigInteger)
    cliente_empresarial_id: Mapped[int] = mapped_column(BigInteger, index=True)
    # now() en las dos: así son iguales al crearla.
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # Hora del último mensaje.
    fecha_actualizacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    usuario: Mapped[Usuario] = relationship()


class Incidencia(IdColumn, Base):
    """Problema reportado. Su descripción es el primer mensaje: aquí no se repite.

    La suspensión es una fecha y no un estado: así conserva el que tenía. Mientras dura
    no hay fechas límite; al terminar empiezan plazos nuevos.
    """

    __tablename__ = "incidencia"
    __table_args__ = (
        # Destinos de claves compuestas de otras tablas.
        UniqueConstraint("id", "conversacion_id"),
        UniqueConstraint("id", "empresa_proveedora_id"),
        ForeignKeyConstraint(
            ["empresa_proveedora_id", "cliente_empresarial_id"],
            ["cliente_empresarial.empresa_proveedora_id", "cliente_empresarial.id"],
            name="fk_incidencia_cliente",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["conversacion_id", "usuario_afectado_id", "cliente_empresarial_id"],
            [
                "conversacion.id",
                "conversacion.usuario_id",
                "conversacion.cliente_empresarial_id",
            ],
            name="fk_incidencia_conversacion",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["ruc_id", "cliente_empresarial_id"],
            ["ruc.id", "ruc.cliente_empresarial_id"],
            name="fk_incidencia_ruc",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["creado_por_usuario_id", "cliente_empresarial_id"],
            ["usuario.id", "usuario.cliente_empresarial_id"],
            name="fk_incidencia_creado_por",
            ondelete="RESTRICT",
        ),
        _staff_of_provider(
            "incidencia", "tecnico_responsable_id", "tecnico_responsable"
        ),
        Index(None, "empresa_proveedora_id", "estado"),
        # Para encontrar los plazos vencidos sin leer toda la tabla.
        Index(
            "ix_incidencia_por_confirmar",
            "fecha_limite_confirmacion",
            postgresql_where=text("fecha_limite_confirmacion IS NOT NULL"),
        ),
        Index(
            "ix_incidencia_por_responder",
            "fecha_limite_respuesta",
            postgresql_where=text("fecha_limite_respuesta IS NOT NULL"),
        ),
        not_blank("titulo"),
        _one_of("estado", EstadoIncidencia),
        _one_of("prioridad_actual", Prioridad),
        _one_of("prioridad_sugerida_ia", Prioridad),
        _one_of("motivo_cierre", MotivoCierre),
        CheckConstraint(
            "(prioridad_actual IS NULL) = (motivo_prioridad IS NULL)",
            name="prioridad_justificada",
        ),
        not_blank("motivo_prioridad"),
        # Al cerrarse conserva a su último responsable, que podrá seguir leyéndola.
        CheckConstraint(
            "(estado = 'ABIERTA') = (tecnico_responsable_id IS NULL)",
            name="responsable",
        ),
        CheckConstraint(
            "(estado IN ('RESUELTA', 'CERRADA')) = (fecha_resolucion IS NOT NULL)",
            name="resolucion",
        ),
        CheckConstraint(
            "(estado = 'CERRADA') = (fecha_cierre IS NOT NULL)"
            " AND (fecha_cierre IS NULL) = (motivo_cierre IS NULL)",
            name="cierre",
        ),
        CheckConstraint(
            "fecha_suspension IS NULL OR estado <> 'CERRADA'", name="suspension"
        ),
        CheckConstraint(
            "(estado = 'RESUELTA' AND fecha_suspension IS NULL)"
            " = (fecha_limite_confirmacion IS NOT NULL)",
            name="plazo_confirmacion",
        ),
        CheckConstraint(
            "NOT espera_respuesta OR estado = 'EN_ATENCION'", name="espera_respuesta"
        ),
        CheckConstraint(
            "(espera_respuesta AND fecha_suspension IS NULL)"
            " = (fecha_limite_respuesta IS NOT NULL)",
            name="plazo_respuesta",
        ),
        # Más de 48 horas, si se suspendió y empezó un plazo nuevo.
        CheckConstraint(
            "fecha_limite_confirmacion >= fecha_resolucion + interval '48 hours'"
            " AND (motivo_cierre <> 'FALTA_DE_CONFIRMACION'"
            " OR fecha_cierre >= fecha_resolucion + interval '48 hours')",
            name="plazo_minimo",
        ),
        CheckConstraint(
            "fecha_resolucion >= fecha_creacion AND fecha_cierre >= fecha_resolucion"
            " AND fecha_limite_respuesta > fecha_creacion"
            " AND fecha_suspension >= fecha_creacion",
            name="fechas",
        ),
    )

    empresa_proveedora_id: Mapped[int] = mapped_column(BigInteger)
    cliente_empresarial_id: Mapped[int] = mapped_column(BigInteger, index=True)
    conversacion_id: Mapped[int] = mapped_column(BigInteger, index=True)
    ruc_id: Mapped[int] = mapped_column(BigInteger, index=True)
    usuario_afectado_id: Mapped[int] = mapped_column(BigInteger)
    # Quien la reportó: la misma persona o su jefe.
    creado_por_usuario_id: Mapped[int] = mapped_column(BigInteger)
    tecnico_responsable_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    titulo: Mapped[str] = mapped_column(String(200))
    estado: Mapped[str] = mapped_column(String(20), server_default=text("'ABIERTA'"))
    # Vacía hasta que alguien la establece. El cliente no la ve.
    prioridad_actual: Mapped[str | None] = mapped_column(String(10))
    prioridad_sugerida_ia: Mapped[str | None] = mapped_column(String(10))
    motivo_prioridad: Mapped[str | None] = mapped_column(String(500))
    # Reabierta: el técnico todavía no ha respondido. Se conserva al suspender, para
    # saber si después le corresponde un plazo nuevo.
    espera_respuesta: Mapped[bool] = mapped_column(server_default=false())
    fecha_creacion: Mapped[datetime] = _now()
    fecha_resolucion: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fecha_limite_confirmacion: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    fecha_limite_respuesta: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    fecha_suspension: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fecha_cierre: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    motivo_cierre: Mapped[str | None] = mapped_column(String(30))


class Mensaje(IdColumn, Base):
    """Mensaje de texto. No se puede modificar ni borrar.

    Sin incidencia, pertenece solo a la conversación permanente.
    """

    __tablename__ = "mensaje"
    __table_args__ = (
        # La incidencia es de esta conversación.
        ForeignKeyConstraint(
            ["incidencia_id", "conversacion_id"],
            ["incidencia.id", "incidencia.conversacion_id"],
            name="fk_mensaje_incidencia",
            ondelete="RESTRICT",
        ),
        # Si la aplicación reenvía un mensaje por un corte de red, no se duplica.
        UniqueConstraint("remitente_usuario_id", "identificador_envio"),
        Index(None, "conversacion_id", "id"),
        Index(None, "incidencia_id", "id"),
        _one_of("tipo", TipoMensaje),
        CheckConstraint(
            "(tipo = 'USUARIO') = (remitente_usuario_id IS NOT NULL)"
            " AND (tipo = 'USUARIO') = (identificador_envio IS NOT NULL)",
            name="remitente",
        ),
        not_blank("contenido"),
    )

    conversacion_id: Mapped[int] = mapped_column(
        ForeignKey("conversacion.id", ondelete="RESTRICT")
    )
    incidencia_id: Mapped[int | None] = mapped_column(BigInteger)
    # Quien lo escribió de verdad.
    remitente_usuario_id: Mapped[int | None] = mapped_column(
        ForeignKey("usuario.id", ondelete="RESTRICT")
    )
    tipo: Mapped[str] = mapped_column(String(10))
    contenido: Mapped[str] = mapped_column(String(5000))
    identificador_envio: Mapped[UUID | None]
    fecha_creacion: Mapped[datetime] = _now()


class SolicitudAtencion(IdColumn, Base):
    """Petición de atención humana. Mientras está pendiente, el cliente ve «Pendiente»."""

    __tablename__ = "solicitud_atencion"
    __table_args__ = (
        _incident_of_provider("solicitud_atencion"),
        _staff_of_provider(
            "solicitud_atencion", "atendida_por_usuario_id", "atendida_por"
        ),
        Index(
            "uq_solicitud_atencion_pendiente",
            "incidencia_id",
            unique=True,
            postgresql_where=text("estado = 'PENDIENTE'"),
        ),
        _one_of("estado", EstadoSolicitud),
        _one_of("origen", OrigenSolicitud),
        CheckConstraint(
            "(origen = 'DEVOLUCION') = (solicitada_por_usuario_id IS NULL)",
            name="solicitante",
        ),
        CheckConstraint(
            "(estado = 'ATENDIDA') = (fecha_atencion IS NOT NULL)"
            " AND (fecha_atencion IS NULL) = (atendida_por_usuario_id IS NULL)",
            name="atencion",
        ),
        CheckConstraint("fecha_atencion >= fecha_creacion", name="fechas"),
    )

    incidencia_id: Mapped[int] = mapped_column(BigInteger, index=True)
    empresa_proveedora_id: Mapped[int] = mapped_column(BigInteger)
    # Vacío si la creó el sistema al devolver la incidencia a la bandeja.
    solicitada_por_usuario_id: Mapped[int | None] = mapped_column(
        ForeignKey("usuario.id", ondelete="RESTRICT")
    )
    origen: Mapped[str] = mapped_column(String(20))
    estado: Mapped[str] = mapped_column(String(20), server_default=text("'PENDIENTE'"))
    atendida_por_usuario_id: Mapped[int | None] = mapped_column(BigInteger)
    fecha_creacion: Mapped[datetime] = _now()
    fecha_atencion: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AsignacionIncidencia(IdColumn, Base):
    """Quién es o fue responsable, y las reservas hechas por el administrador.

    Es también el historial: para cambiar de responsable se termina una y se crea otra.
    """

    __tablename__ = "asignacion_incidencia"
    __table_args__ = (
        _incident_of_provider("asignacion_incidencia"),
        _staff_of_provider("asignacion_incidencia", "tecnico_usuario_id", "tecnico"),
        # Un responsable o una reserva, nunca dos cosas a la vez.
        Index(
            "uq_asignacion_incidencia_abierta",
            "incidencia_id",
            unique=True,
            postgresql_where=text("estado IN ('PENDIENTE', 'VIGENTE')"),
        ),
        _one_of("estado", EstadoAsignacion),
        _one_of("origen", OrigenAsignacion),
        _one_of("motivo_fin", MotivoFin),
        _staff_of_provider(
            "asignacion_incidencia", "asignada_por_usuario_id", "asignada_por"
        ),
        # Solo una reserva puede esperar, rechazarse o cancelarse, y consta quién la hizo.
        CheckConstraint(
            "origen = 'ADMINISTRADOR'"
            " OR estado NOT IN ('PENDIENTE', 'RECHAZADA', 'CANCELADA')",
            name="reserva",
        ),
        CheckConstraint(
            "origen <> 'ADMINISTRADOR' OR asignada_por_usuario_id IS NOT NULL",
            name="autor",
        ),
        CheckConstraint(
            "(estado IN ('VIGENTE', 'FINALIZADA')) = (fecha_inicio IS NOT NULL)",
            name="inicio",
        ),
        CheckConstraint(
            "(estado IN ('PENDIENTE', 'VIGENTE')) = (fecha_fin IS NULL)"
            " AND (estado = 'FINALIZADA') = (motivo_fin IS NOT NULL)",
            name="fin",
        ),
        CheckConstraint(
            "fecha_inicio >= fecha_creacion AND fecha_fin >= fecha_creacion"
            " AND fecha_fin >= fecha_inicio",
            name="fechas",
        ),
    )

    incidencia_id: Mapped[int] = mapped_column(BigInteger, index=True)
    empresa_proveedora_id: Mapped[int] = mapped_column(BigInteger)
    tecnico_usuario_id: Mapped[int] = mapped_column(BigInteger, index=True)
    # Quien la aceptó o la reservó. Vacío si la causó el cliente al reabrir.
    asignada_por_usuario_id: Mapped[int | None] = mapped_column(BigInteger)
    origen: Mapped[str] = mapped_column(String(20))
    estado: Mapped[str] = mapped_column(String(20))
    fecha_creacion: Mapped[datetime] = _now()
    fecha_inicio: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fecha_fin: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    motivo_fin: Mapped[str | None] = mapped_column(String(30))


class DerivacionIncidencia(IdColumn, Base):
    """Propuesta de pasar una incidencia a otro técnico, que la acepta o la rechaza."""

    __tablename__ = "derivacion_incidencia"
    __table_args__ = (
        _incident_of_provider("derivacion_incidencia"),
        _staff_of_provider("derivacion_incidencia", "origen_usuario_id", "origen"),
        _staff_of_provider("derivacion_incidencia", "destino_usuario_id", "destino"),
        _staff_of_provider(
            "derivacion_incidencia", "solicitada_por_usuario_id", "solicitada_por"
        ),
        Index(
            "uq_derivacion_incidencia_pendiente",
            "incidencia_id",
            unique=True,
            postgresql_where=text("estado = 'PENDIENTE'"),
        ),
        _one_of("estado", EstadoDerivacion),
        CheckConstraint("origen_usuario_id <> destino_usuario_id", name="personas"),
        CheckConstraint(
            "(estado = 'PENDIENTE') = (fecha_respuesta IS NULL)", name="respuesta"
        ),
        CheckConstraint("fecha_respuesta >= fecha_creacion", name="fechas"),
        not_blank("motivo"),
    )

    incidencia_id: Mapped[int] = mapped_column(BigInteger, index=True)
    empresa_proveedora_id: Mapped[int] = mapped_column(BigInteger)
    # El responsable en ese momento.
    origen_usuario_id: Mapped[int] = mapped_column(BigInteger, index=True)
    destino_usuario_id: Mapped[int] = mapped_column(BigInteger, index=True)
    # El responsable o el administrador.
    solicitada_por_usuario_id: Mapped[int] = mapped_column(BigInteger)
    motivo: Mapped[str] = mapped_column(String(500))
    estado: Mapped[str] = mapped_column(String(20), server_default=text("'PENDIENTE'"))
    fecha_creacion: Mapped[datetime] = _now()
    # Cuándo se aceptó, se rechazó o se canceló.
    fecha_respuesta: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EventoIncidencia(IdColumn, Base):
    """Historial de una incidencia. No se puede modificar ni borrar.

    El detalle nunca debe repetir el contenido de los mensajes ni datos personales.
    """

    __tablename__ = "evento_incidencia"
    __table_args__ = (
        Index(None, "incidencia_id", "id"),
        not_blank("tipo"),
        CheckConstraint("jsonb_typeof(detalle) = 'object'", name="detalle_objeto"),
    )

    incidencia_id: Mapped[int] = mapped_column(
        ForeignKey("incidencia.id", ondelete="RESTRICT")
    )
    # Vacío si actúa el sistema.
    usuario_id: Mapped[int | None] = mapped_column(
        ForeignKey("usuario.id", ondelete="RESTRICT")
    )
    tipo: Mapped[str] = mapped_column(String(50))
    detalle: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    fecha_hora: Mapped[datetime] = _now()


class Notificacion(IdColumn, Base):
    """Aviso para una persona. No guarda textos: se muestran según el tipo."""

    __tablename__ = "notificacion"
    __table_args__ = (
        Index(None, "usuario_id", "id"),
        Index(
            "ix_notificacion_no_leida",
            "usuario_id",
            postgresql_where=text("fecha_lectura IS NULL"),
        ),
        not_blank("tipo"),
        CheckConstraint("fecha_lectura >= fecha_creacion", name="fechas"),
    )

    usuario_id: Mapped[int] = mapped_column(
        ForeignKey("usuario.id", ondelete="RESTRICT")
    )
    tipo: Mapped[str] = mapped_column(String(50))
    incidencia_id: Mapped[int | None] = mapped_column(
        ForeignKey("incidencia.id", ondelete="RESTRICT")
    )
    ruc_id: Mapped[int | None] = mapped_column(ForeignKey("ruc.id", ondelete="RESTRICT"))
    fecha_creacion: Mapped[datetime] = _now()
    fecha_lectura: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EvaluacionIncidencia(IdColumn, Base):
    """Estrellas que da el cliente al confirmar. Una por incidencia y definitiva."""

    __tablename__ = "evaluacion_incidencia"
    __table_args__ = (
        UniqueConstraint("incidencia_id"),
        # Destino de una clave compuesta de EvaluacionTecnico.
        UniqueConstraint("id", "empresa_proveedora_id"),
        _incident_of_provider("evaluacion_incidencia"),
        CheckConstraint("calificacion BETWEEN 1 AND 5", name="calificacion"),
    )

    incidencia_id: Mapped[int] = mapped_column(BigInteger)
    empresa_proveedora_id: Mapped[int] = mapped_column(BigInteger)
    # Quien confirmó: el trabajador afectado o su jefe.
    usuario_id: Mapped[int] = mapped_column(ForeignKey("usuario.id", ondelete="RESTRICT"))
    calificacion: Mapped[int] = mapped_column(SmallInteger)
    fecha_creacion: Mapped[datetime] = _now()


class EvaluacionTecnico(IdColumn, Base):
    """Técnico que participó en una incidencia evaluada."""

    __tablename__ = "evaluacion_tecnico"
    __table_args__ = (
        UniqueConstraint(
            "evaluacion_incidencia_id",
            "tecnico_usuario_id",
            name="uq_evaluacion_tecnico_participante",
        ),
        ForeignKeyConstraint(
            ["evaluacion_incidencia_id", "empresa_proveedora_id"],
            ["evaluacion_incidencia.id", "evaluacion_incidencia.empresa_proveedora_id"],
            name="fk_evaluacion_tecnico_evaluacion",
            ondelete="RESTRICT",
        ),
        _staff_of_provider("evaluacion_tecnico", "tecnico_usuario_id", "tecnico"),
    )

    evaluacion_incidencia_id: Mapped[int] = mapped_column(BigInteger)
    empresa_proveedora_id: Mapped[int] = mapped_column(BigInteger)
    tecnico_usuario_id: Mapped[int] = mapped_column(BigInteger, index=True)
