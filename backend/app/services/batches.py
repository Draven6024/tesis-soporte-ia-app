"""Lo mismo en muchas incidencias, con una sola consulta para todas.

Al suspender un RUC o al irse un técnico pueden ser miles. Guardarlas de una en una
tardaría varios segundos y, mientras tanto, los demás tendrían que esperar.
"""

from collections.abc import Collection, Iterable

from sqlalchemy import (
    ARRAY,
    BigInteger,
    ColumnElement,
    SQLColumnExpression,
    any_,
    insert,
    literal,
    select,
    update,
)
from sqlalchemy.orm import Session

from app.db.base import Base
from app.models import Incidencia

# Al guardar así, PostgreSQL dice qué filas cambió y se ponen al día sus objetos. Buscar
# cada objeto en la lista entera sería mucho más lento: con miles, segundos.
SYNCHRONIZED = {"synchronize_session": "fetch"}


def one_of(
    column: SQLColumnExpression[int], numbers: Iterable[int]
) -> ColumnElement[bool]:
    """La columna tiene uno de esos números.

    La lista es un solo dato. Con uno por número, PostgreSQL no admite más de 65 535.
    """
    return column == any_(literal([*numbers], ARRAY(BigInteger)))


def these(
    incidents: Collection[Incidencia], column: SQLColumnExpression[int] = Incidencia.id
) -> ColumnElement[bool]:
    """Las de esa lista: column es donde está su número."""
    return one_of(column, (incident.id for incident in incidents))


def update_all(session: Session, incidents: Collection[Incidencia], **values) -> None:
    """Guarda esos valores en todas.

    Al cambiar los objetos, SQLAlchemy solo envía juntas las seguidas que cambian las
    mismas columnas: con estados intercalados, sería casi una consulta por cada una.
    """
    session.execute(
        update(Incidencia).where(these(incidents)).values(**values),
        execution_options=SYNCHRONIZED,
    )


def add_for_each(
    session: Session, incidents: Collection[Incidencia], model: type[Base], **values
) -> None:
    """Crea una fila de ese modelo para cada una.

    Un valor es el mismo para todas o una columna de Incidencia, con el de cada una.
    """
    columns = model.__table__.c
    row = (
        value
        if isinstance(value, SQLColumnExpression)
        else literal(value, columns[name].type)
        for name, value in values.items()
    )
    query = select(*row).where(these(incidents)).order_by(Incidencia.id)
    session.execute(insert(model).from_select(list(values), query))
