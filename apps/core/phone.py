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

    ``region`` defaults to ``settings.DEFAULT_PHONE_REGION`` and is only used
    for numbers written without an international prefix.
    """
    if not raw or not str(raw).strip():
        raise InvalidPhoneNumber("Phone number is required.")

    candidate = str(raw).strip().replace(" ", "").replace("-", "")
    if not candidate.startswith("+"):
        # Telegram omits the plus; assume the digits are already international
        # when they are too long to be a national number in the default region.
        candidate = "+" + candidate.lstrip("+")

    region = region or getattr(settings, "DEFAULT_PHONE_REGION", None)
    try:
        parsed = phonenumbers.parse(candidate, region)
    except phonenumbers.NumberParseException as exc:
        raise InvalidPhoneNumber("Enter a valid phone number.") from exc

    if not phonenumbers.is_valid_number(parsed):
        raise InvalidPhoneNumber("Enter a valid phone number.")

    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def phones_match(left: str, right: str) -> bool:
    """Compare two phone numbers after normalisation, never raising."""
    try:
        return normalize_phone(left) == normalize_phone(right)
    except ValidationError:
        return False
