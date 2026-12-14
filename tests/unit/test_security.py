import pytest
from cryptography.fernet import InvalidToken
from pydantic import SecretStr

from app.core.security import (
    PasswordCipher,
    api_key_matches,
    api_key_prefix,
    generate_api_key,
)

PEPPER = SecretStr("p" * 32)


def test_api_key_round_trip() -> None:
    key = generate_api_key(PEPPER)
    assert api_key_prefix(key.value) == key.prefix
    assert api_key_matches(key.value, key.key_hash, PEPPER)
    assert not api_key_matches(key.value, key.key_hash, SecretStr("q" * 32))
    assert not api_key_matches(generate_api_key(PEPPER).value, key.key_hash, PEPPER)
    assert key.value not in key.key_hash


@pytest.mark.parametrize("value", ["", "ocr_", "ocr_abc_def", "x" * 500, "ocr_" + "g" * 12])
def test_malformed_key_has_no_prefix(value: str) -> None:
    assert api_key_prefix(value) is None


def test_password_cipher() -> None:
    token = PasswordCipher(PEPPER).encrypt("pässword")
    assert "pässword" not in token
    assert PasswordCipher(PEPPER).decrypt(token) == "pässword"
    with pytest.raises(InvalidToken):
        PasswordCipher(SecretStr("q" * 32)).decrypt(token)
