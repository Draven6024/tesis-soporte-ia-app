"""Limpieza y validación de los textos que se guardan."""

import re
import unicodedata

from app.db.base import Base

_RUC = (r"[0-9]{11}", "Debe tener exactamente 11 dígitos.")
FORMATS = {
    "ruc": _RUC,
    "numero_ruc": _RUC,
    # Letras sin tilde ni ñ.
    "nombre_usuario": (
        r"[A-Za-z0-9._-]{3,50}",
        "Debe tener de 3 a 50 letras sin tilde, números, puntos o guiones.",
    ),
    "correo": (r"[^@\s]+@[^@\s]+", "Debe tener la forma nombre@dominio."),
}


class InvalidText(ValueError):
    """El texto no sirve. El mensaje es fijo: nunca repite lo recibido."""


def unify(text: str) -> str:
    """Quita los espacios de los extremos y unifica las tildes.

    «ñ» puede escribirse como un carácter o como «n» más una tilde. Se ven igual, pero
    PostgreSQL los trataría como textos distintos.
    """
    return unicodedata.normalize("NFC", text).strip()


def clean_value(
    model: type[Base], column: str, value: str | None, *, required: bool = False
) -> str | None:
    """Unifica el texto y lo valida; si no sirve, InvalidText. Vacío equivale a None.

    La longitud y si es obligatorio se toman del modelo. required lo exige aunque el
    modelo admita que falte.
    """
    details = model.__table__.c[column]
    value = unify(value or "")
    if not value:
        if required or not details.nullable:
            raise InvalidText("Es obligatorio.")
        return None
    # Tabuladores, saltos de línea y otros caracteres invisibles.
    if not value.isprintable():
        raise InvalidText("Contiene caracteres no válidos.")
    pattern, message = FORMATS.get(column, (None, None))
    if pattern and not re.fullmatch(pattern, value):
        raise InvalidText(message)
    if len(value) > details.type.length:
        raise InvalidText(f"Admite como máximo {details.type.length} caracteres.")
    return value
