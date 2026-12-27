"""Pruebas de contraseñas. Todas las claves de este archivo son ficticias."""

import logging
import secrets
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

import pytest
from argon2 import PasswordHasher, Type, extract_parameters
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from pydantic import SecretStr

from app.core import passwords
from app.core.passwords import (
    PasswordPolicyError,
    generate_temporary_password,
    hash_password,
    policy_problems,
    verify_password,
)

VALID = SecretStr("Ficticia-2026")


@pytest.mark.parametrize(
    "text",
    [
        "Abcdefg1",  # Exactamente 8 caracteres.
        "Sinespeciales9",
        "AAAAaaaa1111",  # Se permite repetir caracteres.
        "Con espacios 1",
        "Ñandú¡#@%$'\\{}7",
        "A1" + "b" * 126,  # Exactamente 128 caracteres.
        "A1" + "n\u0303" * 126,  # También 128: cada ñ llega como dos.
    ],
)
def test_valid_passwords(text):
    password = SecretStr(text)

    assert policy_problems(password) == []
    assert verify_password(password, hash_password(password))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Abcdef1", ["al menos 8 caracteres"]),
        ("A1" + "b" * 127, ["como máximo 128 caracteres"]),
        ("ABCDEFG1", ["al menos una letra minúscula"]),
        ("abcdefg1", ["al menos una letra mayúscula"]),
        ("Abcdefgh", ["al menos un número"]),
        ("Abcdefg٣", ["al menos un número"]),  # Un 3 en escritura árabe.
        ("Abcdefg1\ud800", ["solo caracteres válidos"]),
        # 7 caracteres, aunque la ñ llegue como dos.
        ("Abcdn\u03031", ["al menos 8 caracteres"]),
        (
            "",
            [
                "al menos 8 caracteres",
                "al menos una letra minúscula",
                "al menos una letra mayúscula",
                "al menos un número",
            ],
        ),
    ],
)
def test_invalid_passwords_are_never_hashed(text, expected):
    password = SecretStr(text)

    assert policy_problems(password) == expected
    with pytest.raises(PasswordPolicyError) as error:
        hash_password(password)
    assert error.value.problems == expected


def test_hash_uses_argon2id_and_the_chosen_cost():
    password_hash = hash_password(VALID)
    parameters = extract_parameters(password_hash)

    assert password_hash.startswith("$argon2id$")
    assert parameters.type is Type.ID
    assert (parameters.memory_cost, parameters.time_cost) == (64 * 1024, 3)
    assert (parameters.parallelism, parameters.salt_len) == (4, 16)
    # Cabe en usuario.contrasena_hash, VARCHAR(255).
    assert len(password_hash) <= 255


def test_same_password_gives_different_hashes():
    first, second = hash_password(VALID), hash_password(VALID)

    assert first != second
    assert verify_password(VALID, first) and verify_password(VALID, second)


@pytest.mark.parametrize(
    "text",
    [
        "ficticia-2026",
        "Ficticia-2026 ",
        "Ficticia-202",
        "",
        "Ficticia-2026\ud800",
        "Ficticia-2026" * 10,
    ],
)
def test_wrong_password_is_rejected(text):
    assert verify_password(SecretStr(text), hash_password(VALID)) is False


@pytest.mark.parametrize(
    ("text", "different"),
    [
        ("Contraseña1", "Contrasena1"),  # ñ y n
        ("Canción-01", "Cancion-01"),  # Con tilde y sin ella
        ("Pingüino-1", "Pinguino-1"),
        ("Ñandú-2026", "ñandú-2026"),  # Mayúsculas y minúsculas
        ("ÁRBOL-verde1", "árbol-verde1"),
        ("Fichero-1ﬁ", "Fichero-1fi"),  # NFKC sí uniría la ligadura; NFC, no.
        ("Clave-Ａ1b2", "Clave-A1b2"),  # Ni la letra de ancho completo.
        ("Clave 2026", "Clave2026"),
    ],
)
def test_normalization_only_unifies_how_a_character_is_written(text, different):
    assert passwords._normalized(SecretStr(text)) == text
    password_hash = hash_password(SecretStr(text))

    assert verify_password(SecretStr(text), password_hash)
    assert not verify_password(SecretStr(different), password_hash)


def test_accents_match_however_they_are_written():
    one_character = SecretStr("Contrase\u00f1a1")
    two_characters = SecretStr("Contrasen\u0303a1")

    assert verify_password(two_characters, hash_password(one_character))
    # La tilde sigue contando: no equivale a la letra sin ella.
    assert not verify_password(SecretStr("Contrasena1"), hash_password(one_character))


@pytest.mark.parametrize(
    "stored",
    [
        "",
        "Ficticia-2026",  # Una contraseña guardada sin cifrar.
        "$argon2id$dañado",
        "$argon2id$incompleto",
        PasswordHasher(type=Type.I).hash("Ficticia-2026"),  # Otra variante de Argon2.
    ],
)
def test_damaged_hash_is_not_a_wrong_password(stored):
    with pytest.raises((InvalidHashError, VerificationError)) as error:
        verify_password(VALID, stored)

    assert not isinstance(error.value, VerifyMismatchError)
    assert "Ficticia" not in "".join(traceback.format_exception(error.value))


def test_hashes_with_a_previous_cost_still_work():
    older = PasswordHasher(time_cost=1, memory_cost=8 * 1024, parallelism=1)

    assert verify_password(VALID, older.hash(VALID.get_secret_value()))


def test_temporary_passwords_meet_the_policy():
    generated = [generate_temporary_password() for _ in range(500)]
    texts = {password.get_secret_value() for password in generated}

    assert len(texts) == 500
    assert all(policy_problems(password) == [] for password in generated)
    assert all(len(text) == 16 for text in texts)
    assert not set("".join(texts)) & set("0O1lI")


def test_temporary_password_can_be_hashed_and_verified():
    password = generate_temporary_password()

    assert verify_password(password, hash_password(password))


def test_temporary_password_discards_candidates_that_break_the_policy(monkeypatch):
    # Primero 16 minúsculas, que no valen; después, un candidato correcto.
    characters = iter("a" * 16 + "Ab2" + "c" * 13)
    monkeypatch.setattr(secrets, "choice", lambda alphabet: next(characters))

    assert generate_temporary_password().get_secret_value() == "Ab2" + "c" * 13


def test_passwords_do_not_leak(caplog, capsys):
    caplog.set_level(logging.DEBUG)
    invalid = SecretStr("secretoficticio")
    temporary = generate_temporary_password()

    with pytest.raises(PasswordPolicyError) as error:
        hash_password(invalid)
    password_hash = hash_password(temporary)
    verify_password(invalid, password_hash)

    shown = "".join(traceback.format_exception(error.value))
    shown += f"{error.value!r} {invalid} {invalid!r} {temporary} {temporary!r}"
    shown += caplog.text + "".join(capsys.readouterr())
    for password in (invalid, temporary):
        assert password.get_secret_value() not in shown
        assert password.get_secret_value() not in password_hash


def test_only_a_few_hashes_are_calculated_at_once(monkeypatch):
    """Cada uno ocupa 64 MiB: sin límite, muchos a la vez agotarían la memoria."""
    lock, running, highest = threading.Lock(), 0, 0

    class SlowHasher:
        def hash(self, *_):
            nonlocal running, highest
            with lock:
                running += 1
                highest = max(highest, running)
            time.sleep(0.05)
            with lock:
                running -= 1

        verify = hash

    monkeypatch.setattr(passwords, "_hasher", SlowHasher())
    with ThreadPoolExecutor(12) as executor:
        for _ in range(12):
            executor.submit(hash_password, VALID)
            executor.submit(verify_password, VALID, passwords.ARGON2ID_PREFIX)

    assert highest == passwords.MAX_SIMULTANEOUS_HASHES == 4
