"""Aplica los plazos vencidos: cierres sin confirmar y vueltas a la bandeja.

Se ejecuta cada poco tiempo, desde la carpeta backend/:

    python -m scripts.procesar_plazos

Usa la base indicada en .env. Se puede repetir las veces que haga falta: lo ya aplicado
no cambia. Los plazos se cumplen a su hora aunque se retrase, porque la API también los
aplica; este programa sirve para que los avisos lleguen aunque nadie la esté usando.
"""

import sys

from pydantic import ValidationError
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.session import create_database_engine
from app.services.deadlines import process_deadlines


def process(engine: Engine) -> int:
    """Devuelve 0 si no quedó ninguno por aplicar."""
    try:
        with Session(engine) as session:
            applied, busy = process_deadlines(session)
    except SQLAlchemyError as error:
        # El mensaje original puede incluir datos: solo se da el código.
        code = getattr(getattr(error, "orig", None), "sqlstate", None)
        print(f"Error de la base de datos (código {code or 'desconocido'}).")
        return 1
    print(f"Plazos aplicados: {applied}. En uso, para la próxima vez: {busy}.")
    return 1 if busy else 0


def main() -> int:
    if len(sys.argv) > 1:
        print("Este programa no admite argumentos.")
        return 2
    try:
        settings = Settings()
    except ValidationError:
        print("Falta configurar la base de datos en .env.")
        return 1
    engine = create_database_engine(settings)
    try:
        return process(engine)
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
