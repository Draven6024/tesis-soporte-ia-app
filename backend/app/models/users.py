"""Modelos de usuarios y de las direcciones que tienen asignadas.

Quedan para el backend, entre otras reglas: que todo trabajador activo tenga una
dirección principal activa y que solo se asignen direcciones activas.
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.common import CommonColumns, IdColumn, argon2id_hash, not_blank
from app.models.organizations import ClienteEmpresarial, DireccionRuc, EmpresaProveedora


class Rol(StrEnum):
    """Los cuatro roles del sistema. No se crean ni se eliminan."""

    ADMINISTRADOR_SOPORTE = "ADMINISTRADOR_SOPORTE"
    TECNICO = "TECNICO"
    JEFE_MYPE = "JEFE_MYPE"
    TRABAJADOR = "TRABAJADOR"


class Usuario(CommonColumns, Base):
    """Persona que usa el sistema: de una proveedora o de un cliente, según su rol."""

    __tablename__ = "usuario"
    __table_args__ = (
        # Destino de una clave compuesta de UsuarioDireccion.
        UniqueConstraint("id", "cliente_empresarial_id"),
        # Destino de las claves del personal de soporte en las incidencias.
        UniqueConstraint("id", "empresa_proveedora_id"),
        # Únicos sin distinguir mayúsculas. Misma técnica que el nombre del cliente.
        Index(
            "uq_usuario_correo",
            text('lower(correo COLLATE "pg_c_utf8")'),
            unique=True,
        ),
        Index(
            "uq_usuario_nombre_usuario",
            text('lower(nombre_usuario COLLATE "pg_c_utf8")'),
            unique=True,
        ),
        CheckConstraint(
            "rol IN ('ADMINISTRADOR_SOPORTE', 'TECNICO', 'JEFE_MYPE', 'TRABAJADOR')",
            name="rol_valido",
        ),
        # El personal de soporte pertenece a una proveedora; los demás, a un cliente.
        CheckConstraint(
            "CASE WHEN rol IN ('ADMINISTRADOR_SOPORTE', 'TECNICO')"
            " THEN empresa_proveedora_id IS NOT NULL"
            " AND cliente_empresarial_id IS NULL"
            " ELSE empresa_proveedora_id IS NULL"
            " AND cliente_empresarial_id IS NOT NULL END",
            name="rol_organizacion",
        ),
        # Con qué puede iniciar sesión cada rol.
        CheckConstraint(
            "CASE rol WHEN 'TECNICO' THEN correo IS NOT NULL"
            " WHEN 'TRABAJADOR' THEN correo IS NOT NULL OR nombre_usuario IS NOT NULL"
            " ELSE correo IS NOT NULL AND nombre_usuario IS NULL END",
            name="identificadores",
        ),
        # Los correos llevan @ y los nombres de usuario no pueden: nunca coinciden.
        CheckConstraint(r"correo ~ '^[^@\s]+@[^@\s]+$'", name="correo_formato"),
        # COLLATE "C": A-Z y a-z son solo las letras sin tilde, en cualquier servidor.
        CheckConstraint(
            """nombre_usuario COLLATE "C" ~ '^[A-Za-z0-9._-]{3,50}$'""",
            name="nombre_usuario_formato",
        ),
        CheckConstraint("intentos_fallidos >= 0", name="intentos_fallidos_positivo"),
        argon2id_hash("contrasena_hash"),
        not_blank("nombres"),
        not_blank("apellidos"),
        not_blank("telefono"),
    )

    empresa_proveedora_id: Mapped[int | None] = mapped_column(
        ForeignKey("empresa_proveedora.id", ondelete="RESTRICT"), index=True
    )
    cliente_empresarial_id: Mapped[int | None] = mapped_column(
        ForeignKey("cliente_empresarial.id", ondelete="RESTRICT"), index=True
    )
    rol: Mapped[str] = mapped_column(String(30))
    nombres: Mapped[str] = mapped_column(String(100))
    apellidos: Mapped[str] = mapped_column(String(100))
    correo: Mapped[str | None] = mapped_column(String(254))
    nombre_usuario: Mapped[str | None] = mapped_column(String(50))
    telefono: Mapped[str | None] = mapped_column(String(20))
    contrasena_hash: Mapped[str] = mapped_column(String(255))
    debe_cambiar_contrasena: Mapped[bool] = mapped_column(server_default=false())
    intentos_fallidos: Mapped[int] = mapped_column(server_default=text("0"))
    bloqueado_hasta: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ultimo_acceso: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    empresa_proveedora: Mapped[EmpresaProveedora | None] = relationship()
    cliente_empresarial: Mapped[ClienteEmpresarial | None] = relationship()
    direcciones: Mapped[list["UsuarioDireccion"]] = relationship(
        back_populates="usuario", passive_deletes="all"
    )


class UsuarioDireccion(IdColumn, Base):
    """Dirección asignada a un usuario de un cliente.

    Tres claves compuestas encadenadas garantizan que el usuario y la dirección sean
    del mismo cliente:

        usuario ── cliente_empresarial_id ── ruc ── direccion_ruc

    Al guardar, SQLAlchemy copia cliente_empresarial_id del usuario y ruc_id de la
    dirección: basta con indicar ambos objetos.

    Es también el historial: una asignación no se edita ni se borra. Para cambiarla se
    rellena fecha_fin y se crea otra.
    """

    __tablename__ = "usuario_direccion"
    __table_args__ = (
        ForeignKeyConstraint(
            ["usuario_id", "cliente_empresarial_id"],
            ["usuario.id", "usuario.cliente_empresarial_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["ruc_id", "cliente_empresarial_id"],
            ["ruc.id", "ruc.cliente_empresarial_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["direccion_ruc_id", "ruc_id"],
            ["direccion_ruc.id", "direccion_ruc.ruc_id"],
            ondelete="RESTRICT",
        ),
        # Índices parciales: solo cuentan las asignaciones vigentes.
        Index(
            "uq_usuario_direccion_principal",
            "usuario_id",
            unique=True,
            postgresql_where=text("es_principal AND fecha_fin IS NULL"),
        ),
        Index(
            "uq_usuario_direccion_vigente",
            "usuario_id",
            "direccion_ruc_id",
            unique=True,
            postgresql_where=text("fecha_fin IS NULL"),
        ),
        CheckConstraint("fecha_fin >= fecha_asignacion", name="fechas"),
    )

    usuario_id: Mapped[int] = mapped_column(BigInteger)
    cliente_empresarial_id: Mapped[int] = mapped_column(BigInteger)
    ruc_id: Mapped[int] = mapped_column(BigInteger, index=True)
    direccion_ruc_id: Mapped[int] = mapped_column(BigInteger, index=True)
    es_principal: Mapped[bool] = mapped_column(server_default=false())
    # clock_timestamp() es la hora real; now(), la del inicio de la transacción. Si una
    # operación espera a otra, now() podría dar una fecha anterior a la ya guardada.
    fecha_asignacion: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    fecha_fin: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    usuario: Mapped[Usuario] = relationship(back_populates="direcciones")
    direccion_ruc: Mapped[DireccionRuc] = relationship()
