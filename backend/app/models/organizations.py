"""Modelos de organizaciones: proveedoras, clientes, RUC y direcciones.

    EmpresaProveedora -> ClienteEmpresarial -> Ruc -> DireccionRuc

Aquí solo están las reglas que PostgreSQL puede comprobar. Quedan para el backend,
entre otras: que todo cliente tenga un RUC y todo RUC una dirección, los efectos de
desactivar un registro y los permisos de acceso.
"""

from datetime import datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


def _not_blank(column: str) -> CheckConstraint:
    """Rechaza textos vacíos o formados solo por espacios."""
    return CheckConstraint(f"btrim({column}) <> ''", name=f"{column}_no_vacio")


def _ruc_format(column: str) -> CheckConstraint:
    """Exige 11 dígitos. No comprueba que el RUC exista."""
    return CheckConstraint(f"{column} ~ '^[0-9]{{11}}$'", name=f"{column}_formato")


class _CommonColumns:
    """Columnas que se repiten en todas las tablas de este archivo.

    PostgreSQL asigna sus valores, también si el registro no se crea desde la API.
    sort_order coloca estado y fecha_registro al final de cada tabla.
    """

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=True), primary_key=True, sort_order=-1
    )
    estado: Mapped[bool] = mapped_column(server_default=true(), sort_order=1)
    fecha_registro: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), sort_order=1
    )


# En todas las relaciones se impide borrar un registro del que dependen otros:
# - ondelete="RESTRICT": PostgreSQL rechaza el borrado.
# - passive_deletes="all": SQLAlchemy no intenta desvincular antes los dependientes.


class EmpresaProveedora(_CommonColumns, Base):
    """Empresa que presta el servicio de soporte."""

    __tablename__ = "empresa_proveedora"
    __table_args__ = (
        UniqueConstraint("ruc"),
        _ruc_format("ruc"),
        _not_blank("razon_social"),
        _not_blank("correo"),
        _not_blank("telefono"),
        _not_blank("direccion"),
    )

    razon_social: Mapped[str] = mapped_column(String(255))
    ruc: Mapped[str] = mapped_column(CHAR(11))
    correo: Mapped[str] = mapped_column(String(254))
    telefono: Mapped[str | None] = mapped_column(String(20))
    direccion: Mapped[str] = mapped_column(String(255))

    clientes: Mapped[list["ClienteEmpresarial"]] = relationship(
        back_populates="empresa_proveedora", passive_deletes="all"
    )


class ClienteEmpresarial(_CommonColumns, Base):
    """MYPE atendida por una proveedora. Agrupa uno o varios RUC."""

    __tablename__ = "cliente_empresarial"
    __table_args__ = (
        # El id ya es único por sí solo. PostgreSQL exige declarar también la pareja
        # para que la clave foránea compuesta de Ruc pueda apuntar a ella.
        UniqueConstraint("empresa_proveedora_id", "id"),
        # Nombre único por proveedora: "Bodega Sol" y "BODEGA SOL" son el mismo. Es
        # un índice porque UNIQUE no admite expresiones como lower(nombre). La colación
        # pg_c_utf8 viene con PostgreSQL: convierte Ñ y Á igual en cualquier servidor,
        # sin depender de la configuración regional de la base.
        Index(
            "uq_cliente_empresarial_empresa_proveedora_id_nombre",
            "empresa_proveedora_id",
            text('lower(nombre COLLATE "pg_c_utf8")'),
            unique=True,
        ),
        _not_blank("nombre"),
        _not_blank("correo"),
        _not_blank("telefono"),
    )

    # Sin índice propio: los dos anteriores ya empiezan por esta columna.
    empresa_proveedora_id: Mapped[int] = mapped_column(
        ForeignKey("empresa_proveedora.id", ondelete="RESTRICT")
    )
    nombre: Mapped[str] = mapped_column(String(255))
    correo: Mapped[str] = mapped_column(String(254))
    telefono: Mapped[str | None] = mapped_column(String(20))

    empresa_proveedora: Mapped[EmpresaProveedora] = relationship(
        back_populates="clientes"
    )
    rucs: Mapped[list["Ruc"]] = relationship(
        back_populates="cliente_empresarial", passive_deletes="all"
    )


class Ruc(_CommonColumns, Base):
    """RUC de un cliente, con su propia razón social.

    El número es único por proveedora. Una restricción UNIQUE solo ve columnas de su
    tabla, y por eso se repite aquí empresa_proveedora_id. La clave foránea compuesta
    impide que sea distinta de la proveedora del cliente.

    No hace falta asignarla: al guardar, SQLAlchemy la copia de cliente_empresarial.
    """

    __tablename__ = "ruc"
    __table_args__ = (
        ForeignKeyConstraint(
            ["empresa_proveedora_id", "cliente_empresarial_id"],
            ["cliente_empresarial.empresa_proveedora_id", "cliente_empresarial.id"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("empresa_proveedora_id", "numero_ruc"),
        _ruc_format("numero_ruc"),
        _not_blank("razon_social"),
    )

    empresa_proveedora_id: Mapped[int] = mapped_column(BigInteger)
    cliente_empresarial_id: Mapped[int] = mapped_column(BigInteger, index=True)
    numero_ruc: Mapped[str] = mapped_column(CHAR(11))
    razon_social: Mapped[str] = mapped_column(String(255))

    cliente_empresarial: Mapped[ClienteEmpresarial] = relationship(
        back_populates="rucs"
    )
    direcciones: Mapped[list["DireccionRuc"]] = relationship(
        back_populates="ruc", passive_deletes="all"
    )


class DireccionRuc(_CommonColumns, Base):
    """Dirección de un RUC."""

    __tablename__ = "direccion_ruc"
    __table_args__ = (_not_blank("direccion"),)

    ruc_id: Mapped[int] = mapped_column(
        ForeignKey("ruc.id", ondelete="RESTRICT"), index=True
    )
    direccion: Mapped[str] = mapped_column(String(255))

    ruc: Mapped[Ruc] = relationship(back_populates="direcciones")
