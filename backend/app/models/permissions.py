"""Modelos de los permisos por rol y de la auditoría."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.common import IdColumn, not_blank
from app.models.organizations import EmpresaProveedora
from app.models.users import Usuario


class PermisoRol(IdColumn, Base):
    """Permiso de un rol dentro de una proveedora, habilitado o no.

    El administrador no figura entre los roles: sus permisos no se pueden modificar.
    """

    __tablename__ = "permiso_rol"
    __table_args__ = (
        UniqueConstraint("empresa_proveedora_id", "rol", "permiso"),
        CheckConstraint(
            "rol IN ('TECNICO', 'JEFE_MYPE', 'TRABAJADOR')", name="rol_configurable"
        ),
        not_blank("permiso"),
    )

    empresa_proveedora_id: Mapped[int] = mapped_column(
        ForeignKey("empresa_proveedora.id", ondelete="RESTRICT")
    )
    rol: Mapped[str] = mapped_column(String(30))
    permiso: Mapped[str] = mapped_column(String(50))
    # Sin valor inicial: quien crea la fila debe decidirlo.
    habilitado: Mapped[bool]

    empresa_proveedora: Mapped[EmpresaProveedora] = relationship()


class RegistroActividad(IdColumn, Base):
    """Anotación de auditoría. Solo se puede insertar y consultar.

    La migración retira a la aplicación los permisos para modificar, borrar o vaciar
    esta tabla. Efecto añadido: PostgreSQL tampoco permite borrar proveedoras ni
    usuarios, porque para hacerlo tendría que bloquear filas de esta tabla.
    """

    __tablename__ = "registro_actividad"
    __table_args__ = (
        Index(None, "empresa_proveedora_id", "fecha_hora"),
        not_blank("accion"),
        not_blank("entidad"),
        CheckConstraint("jsonb_typeof(detalle) = 'object'", name="detalle_objeto"),
        # Un cambio de permisos debe decir quién lo hizo y qué cambió.
        CheckConstraint(
            "accion <> 'PERMISO_MODIFICADO' OR (usuario_id IS NOT NULL AND detalle"
            " ?& ARRAY['rol', 'permiso', 'valor_anterior', 'valor_nuevo'])",
            name="cambio_permiso_completo",
        ),
    )

    empresa_proveedora_id: Mapped[int] = mapped_column(
        ForeignKey("empresa_proveedora.id", ondelete="RESTRICT")
    )
    # Vacío si actúa el sistema o no se sabe quién fue.
    usuario_id: Mapped[int | None] = mapped_column(
        ForeignKey("usuario.id", ondelete="RESTRICT")
    )
    accion: Mapped[str] = mapped_column(String(50))
    entidad: Mapped[str] = mapped_column(String(50))
    entidad_id: Mapped[int | None] = mapped_column(BigInteger)
    # Nunca debe contener contraseñas, tokens ni sus hashes.
    detalle: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    fecha_hora: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    empresa_proveedora: Mapped[EmpresaProveedora] = relationship()
    usuario: Mapped[Usuario | None] = relationship()
