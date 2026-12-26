"""Piezas que comparten los modelos."""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Identity,
    func,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

# Forma de un hash Argon2id: algoritmo, versión, costo, sal y resultado. No comprueba
# que sea correcto, pero impide guardar por error una contraseña sin cifrar.
ARGON2ID_FORMAT = (
    r"^\$argon2id\$v=[0-9]+\$m=[0-9]+,t=[0-9]+,p=[0-9]+"
    r"\$[A-Za-z0-9+/]+\$[A-Za-z0-9+/]+$"
)


def not_blank(column: str) -> CheckConstraint:
    """Rechaza textos vacíos o formados solo por espacios."""
    return CheckConstraint(f"btrim({column}) <> ''", name=f"{column}_no_vacio")


def argon2id_hash(column: str) -> CheckConstraint:
    """Exige un hash Argon2id."""
    return CheckConstraint(f"{column} ~ '{ARGON2ID_FORMAT}'", name=f"{column}_argon2id")


def sha256_hash(column: str) -> CheckConstraint:
    """Exige un hash SHA-256: 64 cifras hexadecimales. Rechaza un token sin cifrar."""
    return CheckConstraint(f"{column} ~ '^[0-9a-f]{{64}}$'", name=f"{column}_sha256")


class IdColumn:
    """Clave primaria. PostgreSQL asigna su valor."""

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=True), primary_key=True, sort_order=-1
    )


class CommonColumns(IdColumn):
    """Columnas de las tablas cuyos registros se desactivan en vez de borrarse.

    PostgreSQL asigna sus valores, también si el registro no se crea desde la API.
    sort_order coloca estado y fecha_registro al final de cada tabla.
    """

    estado: Mapped[bool] = mapped_column(server_default=true(), sort_order=1)
    fecha_registro: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), sort_order=1
    )
