"""Crea la primera proveedora y su administrador.

Se ejecuta una sola vez en cada base de datos, desde la carpeta backend/:

    python -m scripts.inicializar

Usa la base indicada en .env. La contraseña temporal solo se muestra en la pantalla:
no se acepta como argumento ni se escribe en ningún archivo.
"""

import sys
import time
from collections.abc import Callable
from contextlib import suppress
from threading import Thread

from pydantic import ValidationError
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.passwords import generate_temporary_password
from app.db.session import create_database_engine
from app.models import EmpresaProveedora, Usuario
from app.services.setup import (
    ADMIN_FIELDS,
    PROVIDER_FIELDS,
    CreatedAdmin,
    SetupStopped,
    clean_value,
    create_first_provider,
    ensure_can_initialize,
    was_saved,
)

LABELS = {
    "razon_social": "Razón social",
    "ruc": "RUC",
    "correo": "Correo",
    "telefono": "Teléfono (opcional)",
    "direccion": "Dirección",
    "nombres": "Nombres",
    "apellidos": "Apellidos",
}

NOTHING_CREATED = "No se ha creado nada."
DISCARD = "La contraseña mostrada en esta ejecución no sirve: descártala."
CREATED = (
    "Proveedora y administrador creados. Deberá cambiar la contraseña en su primer"
    " inicio de sesión.\nCierra esta ventana para que no quede a la vista."
)
UNCERTAIN = (
    "Resultado incierto: no se pudo comprobar si los datos se guardaron.\n"
    "Base del intento: {name}, en el servidor {host}:{port}. Anótala.\n"
    "Conserva la contraseña, sin darla por válida, hasta comprobar el resultado en esa"
    " misma base. Cuando funcione, vuelve a ejecutar el script y confirma que muestra"
    " la misma base y el mismo servidor:\n"
    "- Si termina de crear la proveedora allí, esta contraseña no sirve: usa la"
    " nueva.\n"
    "- Si dice que ya existe una proveedora, pudo guardarse este intento o crearla otra"
    " persona. Consérvala hasta comprobarla al iniciar sesión.\n"
    "Que vuelva a pedir los datos no demuestra nada: este intento aún podría guardarse."
    " Lo que ocurra en otra base tampoco."
)
# Segundos que puede durar la comprobación, con sus conexiones y consultas.
CHECK_LIMIT = 20
# Fijo: no repite lo recibido, que podría ser una contraseña.
NO_ARGUMENTS = (
    "Este script no admite argumentos: pide los datos al ejecutarlo.\n"
    "Uso: python -m scripts.inicializar"
)


class Cancelled(Exception):
    """La persona decidió no continuar."""


def identity(session: Session) -> tuple:
    """A qué base se está conectado, según el propio servidor."""
    query = text(
        "SELECT current_database(), current_user,"
        " host(inet_server_addr()), inet_server_port()"
    )
    return tuple(session.execute(query).one())


def confirm(question: str) -> None:
    if input(f"{question} Escribe SI para continuar: ").strip().upper() not in (
        "SI",
        "SÍ",
    ):
        raise Cancelled


def confirm_database(engine: Engine) -> tuple:
    with Session(engine) as session:
        target = identity(session)
    name, user, host, port = target
    print(f"Base de datos: {name}\nUsuario: {user}\nServidor: {host}:{port}\n")
    if input("Para confirmar, escribe el nombre de la base: ").strip() != name:
        raise Cancelled
    return target


def ask(title: str, model: type, columns: tuple[str, ...]) -> dict[str, str | None]:
    """Pide cada dato y lo repite mientras no sea válido."""
    print(f"\n{title}")
    values = {}
    for column in columns:
        while True:
            try:
                values[column] = clean_value(
                    model, column, input(f"  {LABELS[column]}: ")
                )
                break
            except ValueError as error:
                print(f"    {error}")
    return values


def check_result(engine: Engine, target: tuple, created: CreatedAdmin) -> int:
    """Averigua qué pasó cuando falla la confirmación. Solo consulta: no reintenta.

    La consulta se hace en un hilo aparte porque una conexión que deja de responder
    podría esperar sin límite. Si se agota el tiempo o se pulsa Ctrl + C, el hilo se
    abandona y el resultado es incierto.
    """
    results = []
    deadline = time.monotonic() + CHECK_LIMIT

    def check():
        # Un error deja la lista vacía: no se sabe qué pasó.
        with suppress(Exception), Session(engine) as session:
            if identity(session) == target:
                saved = was_saved(session, created)
                if time.monotonic() < deadline:
                    results.append(saved)

    try:
        print(f"Comprobando si los datos se guardaron (máximo {CHECK_LIMIT} s)...")
        # daemon: no impide que el programa termine.
        thread = Thread(target=check, daemon=True)
        thread.start()
        # Esperas cortas: en Windows, Ctrl + C no interrumpe una larga.
        while thread.is_alive() and (left := deadline - time.monotonic()) > 0:
            thread.join(min(left, 0.1))
        saved = results[0] if results else None
    except KeyboardInterrupt:
        saved = None

    if saved is None:
        name, _, host, port = target
        print(UNCERTAIN.format(name=name, host=host, port=port))
        return 1
    if not saved:
        print(f"{NOTHING_CREATED}\n{DISCARD}")
        return 1
    print(f"Sí se guardaron, y la contraseña mostrada es la correcta.\n{CREATED}")
    return 0


def initialize(engine: Engine) -> int:
    """Conversación completa. Devuelve 0 solo si se creó la proveedora."""
    shown = False
    created = None
    try:
        target = confirm_database(engine)
        with Session(engine) as session:
            ensure_can_initialize(session)

        provider = ask("Empresa proveedora", EmpresaProveedora, PROVIDER_FIELDS)
        admin = ask("Primer administrador", Usuario, ADMIN_FIELDS)
        confirm("\n¿Son correctos los datos?")

        password = generate_temporary_password()
        shown = True
        print(
            "\nContraseña temporal del administrador. Solo se muestra esta vez:\n\n"
            f"    {password.get_secret_value()}\n"
        )
        confirm("¿La guardaste en un lugar seguro?")

        with Session(engine) as session:
            if identity(session) != target:
                raise SetupStopped("La conexión ya no es a la base confirmada.")
            # Desde aquí, un error ya no garantiza que no se haya guardado nada.
            created = create_first_provider(session, provider, admin, password)
            session.commit()
    except (Cancelled, KeyboardInterrupt, EOFError):
        reason = "Cancelado."
    except SetupStopped as error:
        reason = str(error)
    except SQLAlchemyError as error:
        # El mensaje original puede incluir los datos escritos: solo se da el código.
        code = getattr(getattr(error, "orig", None), "sqlstate", None)
        reason = f"Error de la base de datos (código {code or 'desconocido'})."
    except Exception as error:
        reason = f"Error inesperado ({type(error).__name__})."
    else:
        print(f"\n{CREATED}")
        return 0

    print(f"\n{reason}")
    if created:
        return check_result(engine, target, created)
    print(NOTHING_CREATED)
    if shown:
        print(DISCARD)
    return 1


def run(conversation: Callable[[Engine], int], no_arguments: str) -> int:
    """Comprueba que se pueda conversar, conecta y ejecuta. También en otros scripts."""
    if len(sys.argv) > 1:
        print(no_arguments)
        return 2

    # Si la salida fuera a un archivo o a otro programa, el secreto acabaría allí.
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("Ejecuta este script directamente en una terminal, sin redirigirlo.")
        return 1
    try:
        settings = Settings()
    except ValidationError as error:
        # Solo los nombres de las variables, nunca sus valores.
        names = ", ".join(str(e["loc"][0]).upper() for e in error.errors())
        print(f"La configuración de .env no es válida. Revisa: {names}.")
        return 1

    engine = create_database_engine(settings)
    try:
        return conversation(engine)
    finally:
        engine.dispose()


def main() -> int:
    return run(initialize, NO_ARGUMENTS)


if __name__ == "__main__":
    sys.exit(main())
