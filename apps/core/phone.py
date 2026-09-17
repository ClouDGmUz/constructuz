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

    ``region`` defaults to ``settings.DEFAULT_PHONE_REGION`` and is used for
    numbers written without an international prefix.

    A number with no leading ``+`` is genuinely ambiguous, and both readings
    have to be tried:

    ``901234567``
        Typed by hand. National, and only meaningful against ``region``.

    ``998901234567``
        Telegram, which strips the plus. Already international.

    National is attempted first. Where both readings parse, they agree —
    libphonenumber recognises a leading country code and resolves the national
    form to the same E.164 — and where only one parses, it is the right one.
    """
    if not raw or not str(raw).strip():
        raise InvalidPhoneNumber("Phone number is required.")

    candidate = str(raw).strip().replace(" ", "").replace("-", "")
    region = region or getattr(settings, "DEFAULT_PHONE_REGION", None)

    if candidate.startswith("+"):
        attempts = [(candidate, None)]
    else:
        attempts = [(candidate, region), ("+" + candidate, None)]

    for text, parse_region in attempts:
        try:
            parsed = phonenumbers.parse(text, parse_region)
        except phonenumbers.NumberParseException:
            continue
        if phonenumbers.is_valid_number(parsed):
            return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)

    raise InvalidPhoneNumber("Enter a valid phone number.")


def phones_match(left: str, right: str) -> bool:
    """Compare two phone numbers after normalisation, never raising."""
    try:
        return normalize_phone(left) == normalize_phone(right)
    except ValidationError:
        return False
