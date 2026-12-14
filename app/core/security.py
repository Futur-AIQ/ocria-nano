"""API keys, and encryption of document passwords."""

import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass

from cryptography.fernet import Fernet
from pydantic import SecretStr

_KEY_FORMAT = re.compile(r"ocr_([0-9a-f]{12})_[0-9a-f]{64}")


@dataclass(frozen=True)
class NewApiKey:
    value: str  # shown to the operator once, never stored
    prefix: str
    key_hash: str


def generate_api_key(pepper: SecretStr) -> NewApiKey:
    prefix = secrets.token_hex(6)
    value = f"ocr_{prefix}_{secrets.token_hex(32)}"
    return NewApiKey(value=value, prefix=prefix, key_hash=hash_api_key(value, pepper))


def api_key_prefix(value: str) -> str | None:
    """The public part used to look a key up, or None when the value is not shaped like a key."""
    match = _KEY_FORMAT.fullmatch(value)
    return match[1] if match else None


def hash_api_key(value: str, pepper: SecretStr) -> str:
    # A fast keyed hash is enough: the key is 256 random bits, so it cannot be guessed.
    return hmac.new(pepper.get_secret_value().encode(), value.encode(), hashlib.sha256).hexdigest()


def api_key_matches(value: str, key_hash: str, pepper: SecretStr) -> bool:
    return hmac.compare_digest(hash_api_key(value, pepper), key_hash)


class PasswordCipher:
    def __init__(self, key: SecretStr) -> None:
        digest = hashlib.sha256(key.get_secret_value().encode()).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(digest))

    def encrypt(self, password: str) -> str:
        return self._fernet.encrypt(password.encode()).decode()

    def decrypt(self, token: str) -> str:
        return self._fernet.decrypt(token.encode()).decode()
