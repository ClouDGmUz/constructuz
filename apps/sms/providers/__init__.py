"""Provider registry.

``settings.SMS_PROVIDERS`` maps a code to a dotted path::

    SMS_PROVIDERS = {
        "console": "apps.sms.providers.console.ConsoleProvider",
        "eskiz":   "apps.sms.providers.eskiz.EskizProvider",
    }

The code is also the URL segment of that provider's delivery callback, so
adding a gateway is one class plus one line — no routing change, no migration.

Instances are cached per code, which is what lets the Eskiz provider hold its
token in memory between calls. A provider therefore holds no per-request state.
"""

from __future__ import annotations

from dataclasses import asdict
from functools import cache

from django.conf import settings
from django.utils.module_loading import import_string

from .base import (
    BaseSmsProvider,
    OutgoingSms,
    ProviderField,
    SendResult,
    SmsAuthError,
    SmsError,
    SmsProvider,
    SmsRejected,
    StatusResult,
)


class UnknownProvider(SmsError):
    code = "unknown_sms_provider"


@cache
def get_provider(code: str) -> SmsProvider:
    """The configured provider for ``code``.

    Raises :class:`UnknownProvider` rather than falling back to a default: a
    typo must not quietly send a customer's message through the wrong gateway.
    """
    try:
        path = settings.SMS_PROVIDERS[code]
    except KeyError as exc:
        raise UnknownProvider(f"No SMS provider named '{code}' is configured.") from exc
    return import_string(path)()


def available_providers() -> list[str]:
    return sorted(settings.SMS_PROVIDERS)


def default_provider() -> SmsProvider:
    return get_provider(settings.SMS_DEFAULT_PROVIDER)


def build_provider(code: str, config: dict | None = None) -> SmsProvider:
    """A provider, optionally built from a team's own credentials.

    With no ``config`` this is the environment-configured singleton; with one it
    is a fresh instance whose credentials come from the given dict, which is how
    one Eskiz account per team is supported without caching the wrong secrets.
    """
    if not config:
        return get_provider(code)
    try:
        path = settings.SMS_PROVIDERS[code]
    except KeyError as exc:
        raise UnknownProvider(f"No SMS provider named '{code}' is configured.") from exc
    cls = import_string(path)
    if hasattr(cls, "from_config"):
        return cls.from_config(config)
    return get_provider(code)


def catalog() -> list[dict]:
    """The installable providers, with the fields each one needs."""
    entries = []
    for code in available_providers():
        provider = get_provider(code)
        if not getattr(provider, "installable", False):
            continue
        entries.append(
            {
                "code": code,
                "name": getattr(provider, "name", code),
                "description": getattr(provider, "description", ""),
                "docs_url": getattr(provider, "docs_url", ""),
                "fields": [asdict(field) for field in getattr(provider, "fields", ())],
            }
        )
    return entries


__all__ = [
    "BaseSmsProvider",
    "OutgoingSms",
    "ProviderField",
    "SendResult",
    "SmsAuthError",
    "SmsError",
    "SmsProvider",
    "SmsRejected",
    "StatusResult",
    "UnknownProvider",
    "available_providers",
    "build_provider",
    "catalog",
    "default_provider",
    "get_provider",
]
