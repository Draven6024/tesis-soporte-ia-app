"""Clase base de los modelos de la base de datos."""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Los modelos heredarán de esta clase.

    Base.metadata reúne la estructura de todas las tablas; Alembic la usa para
    saber qué debe existir en la base de datos.
    """
