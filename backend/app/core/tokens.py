"""Tokens de acceso y de renovación, firmados con JWT_SECRET.

El token de acceso acompaña a cada petición y dura poco. El de renovación solo sirve
para obtener otros nuevos. Son JWT: cualquiera que tenga uno puede leer su contenido,
pero no cambiarlo sin que la firma deje de coincidir. Por eso no llevan datos personales,
ni el rol, ni los permisos.

Los tokens viajan como SecretStr, que se muestra como ********** si llega por error a un
mensaje o a un registro.
"""

import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import jwt
from pydantic import SecretStr

ACCESS_LIFETIME = timedelta(minutes=15)

# Se fija aquí y nunca se toma del token: quien lo envía podría elegir "none".
ALGORITHM = "HS256"

# Para qué sirve cada token. Va dentro de la firma (dato "aud") y se comprueba al leerlo:
# impide usar uno en lugar del otro.
ACCESS = "acceso"
REFRESH = "renovacion"


class InvalidToken(Exception):
    """Token vencido, alterado, de otro tipo o no emitido por esta API.

    El mensaje es siempre el mismo y no incluye el token.
    """

    def __init__(self):
        super().__init__("El token no es válido.")


@dataclass(frozen=True)
class SignedToken:
    """Lo común a los tokens que se reciben."""

    expires: datetime

    def has_expired(self) -> bool:
        """Se comprueba al leerlo y otra vez tras esperar un bloqueo."""
        return datetime.now(UTC) >= self.expires


@dataclass(frozen=True)
class AccessToken(SignedToken):
    """Contenido de un token de acceso válido."""

    usuario_id: int
    sesion: UUID


@dataclass(frozen=True)
class RefreshToken(SignedToken):
    """Contenido de un token de renovación que emitió esta API.

    Ser auténtico no significa estar vigente: pudo usarse antes. Solo lo está si su hash
    es el guardado en la sesión; se comprueba con is_current().
    """

    sesion: UUID
    secret_hash: str = field(repr=False)

    def is_current(self, saved_hash: str) -> bool:
        """Falso si la sesión ya tiene otro token: este se ha reutilizado."""
        return hmac.compare_digest(self.secret_hash, saved_hash)


@dataclass(frozen=True)
class NewRefreshToken:
    """Token para entregar al usuario y hash para guardar en la sesión."""

    token: SecretStr
    secret_hash: str = field(repr=False)


def _hash(token_secret: str) -> str:
    # SHA-256 basta porque el secreto es aleatorio y largo. Argon2id, más lento, protege
    # las contraseñas, que una persona elige y se pueden adivinar.
    return hashlib.sha256(token_secret.encode()).hexdigest()


def _sign(key: SecretStr, purpose: str, expires: datetime, **claims: str) -> SecretStr:
    payload = {"aud": purpose, "iat": datetime.now(UTC), "exp": expires} | claims
    return SecretStr(jwt.encode(payload, key.get_secret_value(), algorithm=ALGORITHM))


def _read(
    key: SecretStr, purpose: str, token: SecretStr, *required: str
) -> dict[str, Any]:
    claims = jwt.decode(
        token.get_secret_value(),
        key.get_secret_value(),
        algorithms=[ALGORITHM],
        audience=purpose,
        options={
            "require": ["aud", "exp", *required],
            "strict_aud": True,
            # La fecha de emisión es informativa. Si se comprobara, un token recién
            # creado fallaría en otro servidor con el reloj algo atrasado.
            "verify_iat": False,
        },
    )
    return claims | {"exp": datetime.fromtimestamp(claims["exp"], UTC)}


def create_access_token(key: SecretStr, usuario_id: int, sesion: UUID) -> SecretStr:
    """Crea un token de acceso, válido durante 15 minutos."""
    expires = datetime.now(UTC) + ACCESS_LIFETIME
    return _sign(key, ACCESS, expires, sub=str(usuario_id), sid=str(sesion))


def read_access_token(key: SecretStr, token: SecretStr) -> AccessToken:
    """Comprueba un token de acceso; si no es válido, InvalidToken.

    No basta para autorizar: hay que consultar si la sesión y la cuenta siguen activas.
    """
    try:
        claims = _read(key, ACCESS, token, "sub", "sid")
        return AccessToken(claims["exp"], int(claims["sub"]), UUID(claims["sid"]))
    except (jwt.InvalidTokenError, ValueError, TypeError, AttributeError):
        raise InvalidToken from None


def create_refresh_token(
    key: SecretStr, sesion: UUID, expires: datetime
) -> NewRefreshToken:
    """Crea un token de renovación con un secreto nuevo.

    expires es el final de la sesión, y no cambia al renovar: así se respeta su duración
    máxima.
    """
    token_secret = secrets.token_urlsafe(32)
    token = _sign(key, REFRESH, expires, sid=str(sesion), jti=token_secret)
    return NewRefreshToken(token, _hash(token_secret))


def read_refresh_token(key: SecretStr, token: SecretStr) -> RefreshToken:
    """Comprueba que esta API emitió el token; si no, InvalidToken.

    La firma separa los dos casos que no se deben confundir:

    - Un token inventado o alterado no la supera. No se consulta ni se cierra nada.
    - Un token auténtico que no está vigente se emitió y se sustituyó por otro: alguien
      lo ha reutilizado.

    El hash es el del secreto y no el del token completo, porque PyJWT también acepta el
    token con "=" al final. Con el hash completo, uno vigente escrito así parecería
    reutilizado.
    """
    try:
        claims = _read(key, REFRESH, token, "sid", "jti")
        return RefreshToken(claims["exp"], UUID(claims["sid"]), _hash(claims["jti"]))
    except (jwt.InvalidTokenError, ValueError, TypeError, AttributeError):
        raise InvalidToken from None
