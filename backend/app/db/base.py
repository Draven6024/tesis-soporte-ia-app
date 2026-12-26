"""Clase base de los modelos de la base de datos."""

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

# Nombres previsibles: el error "uq_ruc_..." indica qué regla se incumplió, y las
# migraciones pueden modificar cada restricción por su nombre. PostgreSQL admite 63
# caracteres. "column_0_N_name" une los nombres de todas las columnas.
NAMING_CONVENTION = {
    "pk": "pk_%(table_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
}


class Base(DeclarativeBase):
    """Los modelos heredan de esta clase.

    Base.metadata reúne la estructura de todas las tablas; Alembic la usa para
    saber qué debe existir en la base de datos.
    """

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
