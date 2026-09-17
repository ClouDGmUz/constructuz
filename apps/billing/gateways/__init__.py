"""Gateway registry.

``settings.BILLING_GATEWAYS`` maps a code to a dotted path::

    BILLING_GATEWAYS = {
        "manual": "apps.billing.gateways.manual.ManualGateway",
        "payme":  "apps.billing.gateways.payme.PaymeGateway",
    }

The code is also the URL segment of that gateway's webhook, so adding a
provider is one class plus one line — no routing change, no migration.

Instances are cached per code. A gateway therefore holds no per-request state;
credentials are read from settings at construction.
"""

from __future__ import annotations

from functools import cache

from django.conf import settings
from django.utils.module_loading import import_string

from .base import (
    BaseGateway,
    Checkout,
    EventKind,
    GatewayError,
    GatewayEvent,
    PaymentGateway,
    WebhookAuthError,
    WebhookPayloadError,
)


class UnknownGateway(GatewayError):
    code = "unknown_gateway"


@cache
def get_gateway(code: str) -> PaymentGateway:
    """The configured gateway for ``code``.

    Raises :class:`UnknownGateway` rather than falling back to a default: a
    typo in a webhook URL must not quietly settle money through the wrong
    provider.
    """
    try:
        path = settings.BILLING_GATEWAYS[code]
    except KeyError as exc:
        raise UnknownGateway(f"No payment gateway named '{code}' is configured.") from exc
    return import_string(path)()


def available_gateways() -> list[str]:
    return sorted(settings.BILLING_GATEWAYS)


def default_gateway() -> PaymentGateway:
    return get_gateway(settings.BILLING_DEFAULT_GATEWAY)


__all__ = [
    "BaseGateway",
    "Checkout",
    "EventKind",
    "GatewayError",
    "GatewayEvent",
    "PaymentGateway",
    "UnknownGateway",
    "WebhookAuthError",
    "WebhookPayloadError",
    "available_gateways",
    "default_gateway",
    "get_gateway",
]
