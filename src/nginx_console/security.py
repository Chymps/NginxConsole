"""Password hashing, TOTP with replay protection, Fernet, session tokens, step-up."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken

_hasher = PasswordHasher()
# Verified against when the username does not exist, so a missing user costs the same
# argon2 work as a wrong password (no timing oracle for account enumeration).
_DUMMY_HASH = "$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHR2YWx1ZQ$" + base64.b64encode(
    b"\x00" * 32).decode()

STEPUP_SECONDS = 20 * 60


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    if not password_hash:
        verify_dummy()
        return False
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def verify_dummy() -> None:
    try:
        _hasher.verify(_DUMMY_HASH, "not-the-password")
    except (VerificationError, InvalidHashError):
        pass


def password_needs_rehash(password_hash: str) -> bool:
    return _hasher.check_needs_rehash(password_hash)


class Totp:
    """RFC 6238, with the step returned so the caller can claim it in the database."""

    def __init__(self, secret_key: str) -> None:
        self.fernet = Fernet(secret_key.encode())

    def new_secret(self) -> str:
        return pyotp.random_base32()

    def encrypt(self, secret: str) -> bytes:
        return self.fernet.encrypt(secret.encode())

    def decrypt(self, blob: bytes) -> str:
        return self.fernet.decrypt(blob).decode()

    def provisioning_uri(self, secret: str, username: str, issuer: str) -> str:
        return pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name=issuer)

    def verify(self, secret: str, code: str, last_step: int) -> int | None:
        """Return the step this code belongs to, or None.

        Codes at or below `last_step` are refused: one code, one use, across both hosts
        because `last_step` lives in the shared database.
        """
        code = (code or "").strip().replace(" ", "")
        if not (len(code) == 6 and code.isdigit()):
            return None
        totp = pyotp.TOTP(secret)
        now = time.time()
        for offset in (0, -30, 30):
            moment = now + offset
            if hmac.compare_digest(totp.at(moment), code):
                step = int(moment // 30)
                if step > last_step:
                    return step
                return None
        return None


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def random_invite() -> str:
    return secrets.token_urlsafe(24)


def invite_hash(token: str) -> str:
    return hashlib.sha256(("invite:" + token).encode()).hexdigest()


def stepup_deadline(now: float | None = None, seconds: int = STEPUP_SECONDS) -> float:
    return (now if now is not None else time.time()) + seconds


def constant_time_eq(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode(), right.encode())


def seal(secret_key: str, text: str) -> bytes:
    """Encrypt a value at rest with the same key the TOTP secrets use.

    One key for everything encrypted in this database keeps the deployment story simple: lose it
    and both the TOTP enrolments and the acme-dns registrations are gone, which is the same
    recovery — re-enrol, re-register.
    """
    return Fernet(secret_key.encode()).encrypt(text.encode())


def open_sealed(secret_key: str, blob: bytes | memoryview) -> str:
    return Fernet(secret_key.encode()).decrypt(bytes(blob)).decode()


__all__ = [
    "Totp", "Fernet", "InvalidToken", "hash_password", "verify_password", "verify_dummy",
    "password_needs_rehash", "new_token", "token_hash", "random_invite", "invite_hash",
    "stepup_deadline", "constant_time_eq", "seal", "open_sealed", "STEPUP_SECONDS", "os",
]
