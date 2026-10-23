"""Both checks the hub's calls must pass. Kept byte-for-byte compatible with
``vendor-hub/apps/core/vendor_auth.py`` and ``vendor-hub/apps/licensing/signing.py``.

Request signature: HMAC-SHA256 with ``VENDOR_SECRET`` over
``"{ts}\\n{METHOD}\\n{path}\\n{sha256(body) hex}"``, where ``path`` is the part after
``/api/v1/vendor`` so a proxy that rewrites the prefix cannot break it. The
timestamp bounds replay to five minutes.

Licence token: ``base64url(payload) "." base64url(Ed25519 signature of the first
segment)``. Only the hub has the private key, so a row edited in this database
cannot pass as a licence.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from django.conf import settings

MAX_SKEW_SECONDS = 300


def request_is_signed(
    headers, method: str, path: str, body: bytes, now: float | None = None
) -> bool:
    secret = settings.VENDOR_SECRET
    timestamp = headers.get("X-Vendor-Timestamp", "")
    given = headers.get("X-Vendor-Signature", "")
    # No secret configured means the hub was never set up for this deployment:
    # refuse everything rather than accept an empty-key HMAC anyone can forge.
    if not secret or not timestamp.isdigit():
        return False
    if abs((now or time.time()) - int(timestamp)) > MAX_SKEW_SECONDS:
        return False
    message = "\n".join([timestamp, method.upper(), path, hashlib.sha256(body).hexdigest()])
    expected = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(given, expected)


def _b64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def verify_licence(token: str) -> dict | None:
    """The payload if the hub signed ``token``, else None."""
    if not settings.VENDOR_PUBLIC_KEY:
        return None
    try:
        body, signature = token.split(".")
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(settings.VENDOR_PUBLIC_KEY))
        key.verify(_b64url(signature), body.encode())
        payload = json.loads(_b64url(body))
    except (ValueError, InvalidSignature):
        return None
    return payload if isinstance(payload, dict) and isinstance(payload.get("serial"), int) else None
