"""Modelos de acceso: contraseñas anteriores, recuperación y sesiones.

Aquí solo se guardan hashes. Los plazos y límites (3 contraseñas anteriores, 24 horas
del enlace, 30 días de la sesión) los aplica el backend.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, false, func
from sqlalchemy.dialects.postgresql import INET
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.common import IdColumn, argon2id_hash, sha256_hash
from app.models.users import Usuario


class HistorialContrasena(IdColumn, Base):
    """Contraseña actual y anteriores de un usuario, para impedir que las repita."""

    __tablename__ = "historial_contrasena"
    __table_args__ = (
        Index(None, "usuario_id", "fecha_creacion"),
        argon2id_hash("contrasena_hash"),
    )

    usuario_id: Mapped[int] = mapped_column(
        ForeignKey("usuario.id", ondelete="RESTRICT")
    )
    contrasena_hash: Mapped[str] = mapped_column(String(255))
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    usuario: Mapped[Usuario] = relationship()


class TokenRecuperacion(IdColumn, Base):
    """Enlace de un solo uso para recuperar la contraseña."""

    __tablename__ = "token_recuperacion"
    __table_args__ = (
        Index(None, "usuario_id", "fecha_creacion"),
        sha256_hash("token_hash"),
        CheckConstraint("fecha_expiracion > fecha_creacion", name="fechas"),
    )

    usuario_id: Mapped[int] = mapped_column(
        ForeignKey("usuario.id", ondelete="RESTRICT")
    )
    token_hash: Mapped[str] = mapped_column(String(255), unique=True)
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    fecha_expiracion: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fecha_uso: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fecha_revocacion: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    usuario: Mapped[Usuario] = relationship()


class SesionUsuario(IdColumn, Base):
    """Sesión abierta en un dispositivo. Cada una ocupa una sola fila.

    El token de renovación llevará el identificador, que no cambia, y un secreto, que
    cambia en cada uso. Si llega un identificador conocido con un secreto que no es el
    vigente, alguien ha reutilizado un token y la sesión se revoca.
    """

    __tablename__ = "sesion_usuario"
    __table_args__ = (
        sha256_hash("refresh_token_hash"),
        CheckConstraint("tipo_dispositivo IN ('MOVIL', 'PC')", name="tipo_dispositivo"),
        CheckConstraint(
            "tipo_dispositivo = 'PC' OR NOT mantener_sesion",
            name="mantener_sesion_solo_pc",
        ),
        CheckConstraint("fecha_expiracion > fecha_creacion", name="fechas"),
        CheckConstraint(
            "(fecha_revocacion IS NULL) = (motivo_revocacion IS NULL)",
            name="revocacion_completa",
        ),
        CheckConstraint(
            "motivo_revocacion IN ('LOGOUT', 'CAMBIO_CONTRASENA',"
            " 'RECUPERACION_CONTRASENA', 'ADMINISTRATIVA', 'EXPIRADA',"
            " 'TOKEN_REUTILIZADO', 'CUENTA_DESACTIVADA')",
            name="motivo_revocacion",
        ),
    )

    usuario_id: Mapped[int] = mapped_column(
        ForeignKey("usuario.id", ondelete="RESTRICT"), index=True
    )
    identificador: Mapped[UUID] = mapped_column(
        server_default=func.gen_random_uuid(), unique=True
    )
    refresh_token_hash: Mapped[str] = mapped_column(String(255), unique=True)
    tipo_dispositivo: Mapped[str] = mapped_column(String(10))
    dispositivo_info: Mapped[str | None] = mapped_column(String(255))
    ip_creacion: Mapped[str | None] = mapped_column(INET)
    mantener_sesion: Mapped[bool] = mapped_column(server_default=false())
    fecha_creacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    fecha_expiracion: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fecha_ultima_actividad: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    fecha_revocacion: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    motivo_revocacion: Mapped[str | None] = mapped_column(String(30))

    usuario: Mapped[Usuario] = relationship()
