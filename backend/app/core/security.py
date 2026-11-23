"""Password hashing (argon2id), opaque tokens, CSRF and API-key encryption (Fernet).

* Passwords: argon2id via argon2-cffi; `verify_password` also rehashes-on-demand info.
* Session / API tokens: 256-bit URL-safe random strings; only their SHA-256 is persisted.
* CSRF: the token is derived from the session token (`sha256("csrf:" + token)`), so it needs no
  storage and an attacker who cannot read the HttpOnly cookie cannot compute it.
* API keys at rest: Fernet with `OSINT_ENCRYPTION_KEY`. Nothing here logs or returns plaintext.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr

_HASHER = PasswordHasher()  # argon2id with the library's recommended parameters
TOKEN_BYTES = 32  # 256 bits
LAST_DIGITS = 4


class EncryptionNotConfiguredError(RuntimeError):
    """OSINT_ENCRYPTION_KEY is missing or not a valid Fernet key."""


# ------------------------------------------------------------------------------- passwords
def hash_password(password: str) -> str:
    return _HASHER.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _HASHER.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


#: Hash of a throwaway password: verified against when the user does not exist, so that the
#: response time does not reveal which emails are registered.
DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(16))


# ---------------------------------------------------------------------------------- tokens
def generate_token(prefix: str = "") -> str:
    return prefix + secrets.token_urlsafe(TOKEN_BYTES)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def csrf_token_for(session_token: str) -> str:
    return hashlib.sha256(b"csrf:" + session_token.encode("utf-8")).hexdigest()


def csrf_matches(session_token: str, presented: str) -> bool:
    return hmac.compare_digest(csrf_token_for(session_token), presented)


# ---------------------------------------------------------------------------------- secrets
def _fernet(key: SecretStr | None) -> Fernet:
    if key is None or not key.get_secret_value():
        raise EncryptionNotConfiguredError("OSINT_ENCRYPTION_KEY is not set")
    try:
        return Fernet(key.get_secret_value().encode("utf-8"))
    except ValueError as exc:
        raise EncryptionNotConfiguredError(
            "OSINT_ENCRYPTION_KEY is not a valid Fernet key"
        ) from exc


def encrypt_secret(plaintext: str, key: SecretStr | None) -> str:
    return _fernet(key).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str, key: SecretStr | None) -> SecretStr | None:
    """None when the ciphertext cannot be decrypted (rotated key): the key is then 'missing'."""
    try:
        return SecretStr(_fernet(key).decrypt(ciphertext.encode("ascii")).decode("utf-8"))
    except InvalidToken:
        return None


def last_chars(secret: str) -> str:
    """Only for secrets long enough that 4 characters reveal little; shorter ones show none."""
    return secret[-LAST_DIGITS:] if len(secret) >= LAST_DIGITS * 3 else ""
