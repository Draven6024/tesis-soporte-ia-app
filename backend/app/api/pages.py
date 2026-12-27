"""Piezas comunes de los endpoints: identificadores, textos y listas por páginas."""

from functools import partial
from typing import Annotated

from fastapi import Depends, Path, Query
from pydantic import AfterValidator, BaseModel

from app.db.base import Base
from app.services.fields import clean_value

# El mayor identificador que admite PostgreSQL.
MAX_ID = 2**63 - 1


# Identificador en la dirección del endpoint.
RecordId = Annotated[int, Path(ge=1, le=MAX_ID)]

OnlyActive = Annotated[
    bool | None,
    Query(description="true: solo activos; false: solo inactivos; vacío: todos"),
]


def clean(
    model: type[Base], column: str, *, required: bool = False
) -> AfterValidator:
    """Limpia y valida el texto recibido como lo exige esa columna."""
    return AfterValidator(partial(clean_value, model, column, required=required))


class PageRequest(BaseModel):
    """Qué página se pide."""

    # Con un máximo, para que PostgreSQL nunca reciba un número que no admita.
    pagina: int = Query(default=1, ge=1, le=100_000)
    por_pagina: int = Query(default=20, ge=1, le=100)

    @property
    def offset(self) -> int:
        return (self.pagina - 1) * self.por_pagina


CurrentPage = Annotated[PageRequest, Depends()]


class Page[T](BaseModel):
    elementos: list[T]
    total: int
    pagina: int
    por_pagina: int


def page_of[T](elements: list[T], total: int, page: PageRequest) -> Page[T]:
    return Page(
        elementos=elements,
        total=total,
        pagina=page.pagina,
        por_pagina=page.por_pagina,
    )
