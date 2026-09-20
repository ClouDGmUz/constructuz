"""At-rest encryption for provider credentials.

An Eskiz account's email and password let anyone send SMS billed to that team,
so they are not stored as text. A Fernet key is derived from
``settings.SMS_SECRET_KEY`` (falling back to ``SECRET_KEY``) with SHA-256, which
is stable across processes, so a value written by a worker is readable by a web
request and vice versa.

Rotating ``SMS_SECRET_KEY`` makes existing credentials unreadable — they must be
re-entered. That is the honest behaviour for a key rotation, not a bug.
"""

from __future__ import annotations

import base64
import hashlib
import json
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


class CredentialError(Exception):
    """Stored credentials could not be decrypted — usually a rotated key."""


@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    secret = getattr(settings, "SMS_SECRET_KEY", "") or settings.SECRET_KEY
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
    return Fernet(key)


def encrypt_credentials(values: dict) -> str:
    """A dict of secrets to an opaque, authenticated token."""
    payload = json.dumps(values, sort_keys=True, separators=(",", ":")).encode()
    return _fernet().encrypt(payload).decode()


def decrypt_credentials(token: str) -> dict:
    if not token:
        return {}
    try:
        raw = _fernet().decrypt(token.encode())
    except (InvalidToken, ValueError) as exc:
        raise CredentialError("Stored credentials could not be decrypted.") from exc
    return json.loads(raw)
