"""Contraseñas: política, hash con Argon2id y contraseñas temporales.

Un hash permite comprobar una contraseña, pero no recuperarla. La base de datos solo
guarda el hash. Las contraseñas viajan como SecretStr, que se muestra como **********
si llega por error a un mensaje o a un registro.
"""

import secrets
import string
import unicodedata
from threading import BoundedSemaphore

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from pydantic import SecretStr

MIN_LENGTH = 8
MAX_LENGTH = 128

TEMPORARY_LENGTH = 16
# Letras y números, sin los que se confunden al copiarlos a mano: 0, O, 1, l e I.
TEMPORARY_ALPHABET = "".join(
    c for c in string.ascii_letters + string.digits if c not in "0O1lI"
)

ARGON2ID_PREFIX = "$argon2id$"

# Costo de cada hash: 64 MiB de memoria y 3 pasadas (RFC 9106, sección 4, segunda
# opción). Se escribe aquí para que no cambie al actualizar la librería. Cada hash
# guarda los valores con que se creó: si se ajustan, los anteriores siguen sirviendo.
_hasher = PasswordHasher(
    time_cost=3,
    memory_cost=64 * 1024,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)


# Hashes que se calculan a la vez en cada proceso: como máximo, 256 MiB de memoria. Los
# demás esperan su turno.
MAX_SIMULTANEOUS_HASHES = 4
_turns = BoundedSemaphore(MAX_SIMULTANEOUS_HASHES)


class PasswordPolicyError(ValueError):
    """La contraseña no cumple la política. No incluye la contraseña."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("La contraseña debe tener " + "; ".join(problems) + ".")


def _normalized(password: SecretStr) -> str:
    """Unifica la forma de escribir cada carácter.

    Según el dispositivo, "ñ" llega como un carácter o como "n" más una tilde. Sin
    esto, la misma contraseña podría funcionar en un teléfono y fallar en otro.

    NFC solo une o separa esas piezas: conserva tildes, eñes, mayúsculas y espacios.
    """
    return unicodedata.normalize("NFC", password.get_secret_value())


def _is_encodable(text: str) -> bool:
    """Falso si contiene fragmentos Unicode sueltos, que no son caracteres."""
    return not any(unicodedata.category(c) == "Cs" for c in text)


def policy_problems(password: SecretStr) -> list[str]:
    """Requisitos que no cumple la contraseña. Vacía si es válida."""
    text = _normalized(password)
    checks = {
        f"al menos {MIN_LENGTH} caracteres": len(text) >= MIN_LENGTH,
        f"como máximo {MAX_LENGTH} caracteres": len(text) <= MAX_LENGTH,
        "al menos una letra minúscula": any(c.islower() for c in text),
        "al menos una letra mayúscula": any(c.isupper() for c in text),
        "al menos un número": any(c in string.digits for c in text),
        "solo caracteres válidos": _is_encodable(text),
    }
    return [requirement for requirement, met in checks.items() if not met]


def hash_password(password: SecretStr) -> str:
    """Devuelve el hash que se guarda. Rechaza lo que no cumpla la política.

    Cada hash incluye una parte aleatoria (sal): dos usuarios con la misma contraseña
    tienen hashes distintos.
    """
    if problems := policy_problems(password):
        raise PasswordPolicyError(problems)
    with _turns:
        return _hasher.hash(_normalized(password))


def verify_password(password: SecretStr, password_hash: str) -> bool:
    """Indica si la contraseña corresponde al hash.

    Un hash dañado o de otro algoritmo no equivale a una contraseña incorrecta: es un
    problema de los datos y produce un error de argon2 (InvalidHashError o
    VerificationError).
    """
    if not password_hash.isascii() or not password_hash.startswith(ARGON2ID_PREFIX):
        raise InvalidHashError("El hash guardado no es de Argon2id.")

    text = _normalized(password)
    # Ninguna contraseña guardada es así; se evita calcular un hash en vano.
    if len(text) > MAX_LENGTH or not _is_encodable(text):
        return False
    try:
        with _turns:
            return _hasher.verify(password_hash, text)
    except VerifyMismatchError:
        return False


def generate_temporary_password() -> SecretStr:
    """Contraseña aleatoria que cumple la política, para entregarla una sola vez.

    Usa secrets, el generador de Python para seguridad; random es predecible. Si falta
    algún tipo de carácter se genera otra completa, en vez de forzar una posición.
    """
    while True:
        password = SecretStr(
            "".join(secrets.choice(TEMPORARY_ALPHABET) for _ in range(TEMPORARY_LENGTH))
        )
        if not policy_problems(password):
            return password
