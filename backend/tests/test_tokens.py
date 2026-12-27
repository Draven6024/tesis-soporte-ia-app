"""Pruebas de los tokens de sesión. Todas las claves de este archivo son ficticias."""

import base64
import json
import logging
import re
import secrets
import traceback
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import jwt
import pytest
from pydantic import SecretStr

from app.core.tokens import (
    AccessToken,
    InvalidToken,
    create_access_token,
    create_refresh_token,
    read_access_token,
    read_refresh_token,
)
from app.models.common import sha256_hash

KEY = SecretStr(secrets.token_urlsafe(48))
OTHER_KEY = SecretStr(secrets.token_urlsafe(48))
SESSION = UUID("11111111-2222-4333-8444-555555555555")


def in_days(days):
    return datetime.now(UTC) + timedelta(days=days)


def access():
    return create_access_token(KEY, 7, SESSION)


def refresh(expires=None):
    return create_refresh_token(KEY, SESSION, expires or in_days(30))


READERS = {
    "acceso": (read_access_token, access),
    "renovacion": (read_refresh_token, lambda: refresh().token),
}
both = pytest.mark.parametrize("kind", READERS)


def content(token):
    """Lee un token sin comprobar la firma, como podría hacer cualquiera."""
    return jwt.decode(token.get_secret_value(), options={"verify_signature": False})


def signed(claims, key=KEY, algorithm="HS256"):
    return SecretStr(jwt.encode(claims, key.get_secret_value(), algorithm=algorithm))


def encoded(data):
    text = json.dumps(data).encode()
    return base64.urlsafe_b64encode(text).rstrip(b"=").decode()


# --- Contenido ---


def test_access_token_round_trip():
    read = read_access_token(KEY, access())

    assert read == AccessToken(read.expires, 7, SESSION)
    assert not read.has_expired()


def test_access_token_lasts_fifteen_minutes():
    claims = content(access())

    assert claims["exp"] - claims["iat"] == 15 * 60


def test_tokens_only_contain_what_was_approved():
    # Ni rol, ni permisos, ni datos personales: se consultan en PostgreSQL.
    assert set(content(access())) == {"aud", "iat", "exp", "sub", "sid"}
    assert set(content(refresh().token)) == {"aud", "iat", "exp", "sid", "jti"}


def test_refresh_token_round_trip():
    created = refresh()

    read = read_refresh_token(KEY, created.token)

    assert read.sesion == SESSION
    assert read.secret_hash == created.secret_hash


def test_refresh_token_keeps_the_end_of_the_session():
    expires = in_days(3)

    assert content(refresh(expires).token)["exp"] == int(expires.timestamp())


def test_saved_hash_has_the_format_required_by_the_database():
    pattern = re.search(r"'(.+)'", str(sha256_hash("x").sqltext)).group(1)

    assert re.fullmatch(pattern, refresh().secret_hash)


def test_the_token_is_not_saved():
    created = refresh()

    token = created.token.get_secret_value()
    assert created.secret_hash not in token
    assert content(created.token)["jti"] != created.secret_hash


def test_every_refresh_token_is_different():
    # Todos se crean en el mismo segundo y para la misma sesión.
    expires = in_days(30)

    assert len({refresh(expires).secret_hash for _ in range(100)}) == 100


# --- Un tipo de token no sirve como el otro ---


def test_access_token_is_rejected_as_refresh_token():
    with pytest.raises(InvalidToken):
        read_refresh_token(KEY, access())


def test_refresh_token_is_rejected_as_access_token():
    with pytest.raises(InvalidToken):
        read_access_token(KEY, refresh().token)


@pytest.mark.parametrize("purpose", ["acceso", "renovacion"])
def test_only_the_purpose_separates_both_tokens(purpose):
    # Con todos los datos de ambos tipos, decide "aud" y no la falta de otro dato.
    claims = content(access()) | content(refresh().token) | {"aud": purpose}
    accepted = {name for name, (read, _) in READERS.items() if accepts(read, claims)}

    assert accepted == {purpose}


def accepts(read, claims):
    try:
        read(KEY, signed(claims))
    except InvalidToken:
        return False
    return True


# --- Tokens que no emitió esta API ---


@both
def test_rejects_another_key(kind):
    read, create = READERS[kind]

    with pytest.raises(InvalidToken):
        read(OTHER_KEY, create())


@both
def test_rejects_changed_content(kind):
    read, create = READERS[kind]
    token = create()
    header, _, signature = token.get_secret_value().split(".")
    payload = encoded(content(token) | {"sid": str(uuid4())})

    with pytest.raises(InvalidToken):
        read(KEY, SecretStr(f"{header}.{payload}.{signature}"))


@both
@pytest.mark.parametrize("algorithm", ["none", "None", "NONE"])
def test_rejects_unsigned_tokens(kind, algorithm):
    read, create = READERS[kind]
    header = encoded({"alg": algorithm, "typ": "JWT"})
    payload = encoded(content(create()))

    with pytest.raises(InvalidToken):
        read(KEY, SecretStr(f"{header}.{payload}."))


@both
@pytest.mark.parametrize("algorithm", ["HS384", "HS512"])
def test_rejects_other_algorithms_even_with_the_right_key(kind, algorithm):
    read, create = READERS[kind]

    with pytest.raises(InvalidToken):
        read(KEY, signed(content(create()), algorithm=algorithm))


@both
def test_rejects_expired_tokens(kind):
    read, create = READERS[kind]
    now = int(datetime.now(UTC).timestamp())

    with pytest.raises(InvalidToken):
        read(KEY, signed(content(create()) | {"exp": now}))


@both
def test_accepts_tokens_from_a_server_with_a_faster_clock(kind):
    read, create = READERS[kind]
    issued = int(datetime.now(UTC).timestamp()) + 60

    assert read(KEY, signed(content(create()) | {"iat": issued}))


@pytest.mark.parametrize(
    ("kind", "claim"),
    [("acceso", c) for c in ("aud", "exp", "sub", "sid")]
    + [("renovacion", c) for c in ("aud", "exp", "sid", "jti")],
)
def test_rejects_missing_data(kind, claim):
    read, create = READERS[kind]
    claims = content(create())
    del claims[claim]

    with pytest.raises(InvalidToken):
        read(KEY, signed(claims))


@pytest.mark.parametrize(
    ("kind", "changes"),
    [
        ("acceso", {"sub": "ana"}),
        ("acceso", {"sid": "otra-cosa"}),
        ("acceso", {"sid": 5}),
        ("acceso", {"aud": ["acceso", "renovacion"]}),
        ("renovacion", {"sid": []}),
        ("renovacion", {"aud": ["acceso", "renovacion"]}),
    ],
)
def test_rejects_malformed_data(kind, changes):
    read, create = READERS[kind]

    with pytest.raises(InvalidToken):
        read(KEY, signed(content(create()) | changes))


@both
@pytest.mark.parametrize(
    "text",
    ["", ".", "..", "a.b.c", "texto", "ñ.ñ.ñ", "\x00", "\ud800", "a" * 10_000]
    + [encoded(value) + ".e30.x" for value in ([], None, {"alg": 1}, {})],
)
def test_rejects_any_other_text(kind, text):
    read, _ = READERS[kind]

    with pytest.raises(InvalidToken):
        read(KEY, SecretStr(text))


# --- Reutilizado o inventado ---


def test_a_replaced_token_is_authentic_but_not_current():
    old, new = refresh(), refresh()

    # La sesión guarda el hash del nuevo.
    assert read_refresh_token(KEY, new.token).is_current(new.secret_hash)
    reused = read_refresh_token(KEY, old.token)
    assert reused.sesion == SESSION
    assert not reused.is_current(new.secret_hash)


def test_an_invented_token_is_not_taken_as_reused():
    # Conocer la sesión no basta para que alguien la cierre: hace falta la clave.
    claims = content(refresh().token) | {"jti": secrets.token_urlsafe(32)}

    with pytest.raises(InvalidToken):
        read_refresh_token(KEY, signed(claims, key=OTHER_KEY))


def test_the_same_token_written_differently_is_still_current():
    # PyJWT acepta el relleno "=" al final, que algunos programas añaden.
    created = refresh()
    variant = SecretStr(created.token.get_secret_value() + "=")

    assert read_refresh_token(KEY, variant).is_current(created.secret_hash)


# --- Los tokens no se muestran ---


def test_tokens_are_hidden_when_printed(caplog):
    created = refresh()
    read = read_refresh_token(KEY, created.token)
    with caplog.at_level(logging.DEBUG):
        logging.getLogger("prueba").info("%s %r %s", created, created, access())

    for text in (str(created), repr(created), repr(read), caplog.text):
        assert created.token.get_secret_value() not in text
        assert created.secret_hash not in text
        assert "eyJ" not in text


@both
def test_errors_do_not_include_the_token_or_the_key(kind):
    read, create = READERS[kind]
    token = create()

    with pytest.raises(InvalidToken) as caught:
        read(OTHER_KEY, token)

    # Sin la causa original, que podría describir el contenido.
    assert caught.value.__cause__ is None
    text = "".join(traceback.format_exception(caught.value))
    assert token.get_secret_value() not in text
    assert OTHER_KEY.get_secret_value() not in text
    assert str(caught.value) == "El token no es válido."
