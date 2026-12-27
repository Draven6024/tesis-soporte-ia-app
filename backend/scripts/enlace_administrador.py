"""Genera un enlace de recuperación para un administrador que olvidó su contraseña.

Lo ejecuta el equipo de desarrollo, desde la carpeta backend/:

    python -m scripts.enlace_administrador

Nadie dentro del sistema puede hacerlo por él. Usa la base indicada en .env. El enlace
solo se muestra en la pantalla, y queda anotado en la auditoría sin su contenido.
"""

import sys

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models import Usuario
from app.services.fields import clean_value
from app.services.recovery import AdminNotFound, TooManyLinks, create_admin_link
from scripts.inicializar import Cancelled, confirm, confirm_database, identity, run

NO_ARGUMENTS = (
    "Este script no admite argumentos: pide los datos al ejecutarlo.\n"
    "Uso: python -m scripts.enlace_administrador"
)
# Si falla al guardar no se sabe si el enlace existe, pero nadie lo ha visto.
NOT_SHOWN = (
    "No se muestra ningún enlace. Vuelve a ejecutar el script: el nuevo sustituye a"
    " cualquier otro que hubiera pendiente. Si se llegó a crear, cuenta para el máximo"
    " de 3 cada 15 minutos."
)


def generate(engine: Engine) -> int:
    """Conversación completa. Devuelve 0 solo si se creó el enlace."""
    saving = False
    try:
        target = confirm_database(engine)
        correo = clean_value(
            Usuario, "correo", input("Correo del administrador: "), required=True
        )
        print("\nQuien reciba el enlace podrá fijar la contraseña de esa cuenta.")
        confirm("¿Verificaste la identidad del administrador?")
        with Session(engine) as session:
            if identity(session) != target:
                print("\nLa conexión ya no es a la base confirmada.")
                return 1
            link = create_admin_link(session, correo)
            saving = True
            session.commit()
    except (Cancelled, KeyboardInterrupt, EOFError):
        if saving:
            print(f"\nInterrumpido al guardar.\n{NOT_SHOWN}")
        else:
            print("\nCancelado. No se ha creado ningún enlace.")
    except (AdminNotFound, TooManyLinks, ValueError) as error:
        print(f"\n{error}\nNo se ha creado ningún enlace.")
    except SQLAlchemyError as error:
        # El mensaje original puede incluir los datos: solo se da el código.
        code = getattr(getattr(error, "orig", None), "sqlstate", None)
        print(f"\nError de la base de datos (código {code or 'desconocido'}).")
        print(NOT_SHOWN)
    except Exception as error:
        print(f"\nError inesperado ({type(error).__name__}).\n{NOT_SHOWN}")
    else:
        print(
            "\nToken del enlace. Solo se muestra esta vez:\n\n"
            f"    {link.token.get_secret_value()}\n\n"
            f"Sirve una vez, hasta el {link.fecha_expiracion:%d/%m/%Y a las %H:%M} UTC,"
            " en POST /auth/recovery.\n"
            "Cierra esta ventana para que no quede a la vista."
        )
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(run(generate, NO_ARGUMENTS))
