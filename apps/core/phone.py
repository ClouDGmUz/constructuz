"""E.164 phone parsing shared by the API and the Telegram bot.

Telegram delivers ``contact.phone_number`` without a leading ``+`` for some
clients, so every phone entering the system goes through :func:`normalize_phone`
before it is compared or stored.
"""

from __future__ import annotations

import phonenumbers
from django.conf import settings
from django.core.exceptions import ValidationError


class InvalidPhoneNumber(ValidationError):
    """Raised when a string cannot be parsed as a dialable phone number."""


def normalize_phone(raw: str, region: str | None = None) -> str:
    """Return ``raw`` as an E.164 string (``+998901234567``).

    Three ways of writing the same number all have to arrive here and come out
    identical, because they all do in practice:

    ``+998 90 123-45-67``
        Typed by somebody who knows the country code.
    ``998901234567``
        What Telegram sends: the full international number, no plus.
    ``90 123 45 67``
        What an operator types when everybody they deal with is local.

    The first two are tried as international numbers; a string that is not a
    valid one is then tried again as a national number in ``region``, which
    defaults to ``settings.DEFAULT_PHONE_REGION``. Trying international first
    matters: a plus-less ``998901234567`` is a whole number, not a Uzbek
    national one, and parsing it the other way round would mangle it.
    """
    if not raw or not str(raw).strip():
        raise InvalidPhoneNumber("Phone number is required.")

    candidate = str(raw).strip().replace(" ", "").replace("-", "")
    region = region or getattr(settings, "DEFAULT_PHONE_REGION", None)

    international = candidate if candidate.startswith("+") else "+" + candidate
    parsed = _parse(international, None)

    if parsed is None and not candidate.startswith("+") and region:
        parsed = _parse(candidate, region)

    if parsed is None:
        raise InvalidPhoneNumber("Enter a valid phone number.")

    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def _parse(candidate: str, region: str | None):
    """Parse and validate, or None. Never raises, so the caller can try again."""
    try:
        parsed = phonenumbers.parse(candidate, region)
    except phonenumbers.NumberParseException:
        return None
    return parsed if phonenumbers.is_valid_number(parsed) else None


def phones_match(left: str, right: str) -> bool:
    """Compare two phone numbers after normalisation, never raising."""
    try:
        return normalize_phone(left) == normalize_phone(right)
    except ValidationError:
        return False
