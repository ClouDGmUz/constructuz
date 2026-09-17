"""The contract every payment gateway implements.

A gateway does three things and nothing else:

1. turn an :class:`~apps.billing.models.Invoice` into something the customer
   can pay (:meth:`PaymentGateway.create_checkout`);
2. prove that an inbound callback really came from the provider
   (:meth:`PaymentGateway.parse_event`, which raises on a bad signature);
3. shape the acknowledgement that particular provider expects
   (:meth:`PaymentGateway.ack` / :meth:`PaymentGateway.error_response`).

Everything downstream of step 2 — matching the invoice, recording the payment,
granting seats — is provider-independent and lives in
:mod:`apps.billing.services`. That split is the point: adding Payme, Click or
Stripe is one new class here plus one line of settings, with no change to the
domain.

Providers disagree about what a callback even looks like — Stripe posts signed
JSON once per event, Payme speaks JSON-RPC with Basic auth and expects a result
envelope, Click posts form fields in a two-phase prepare/complete handshake. So
``parse_event`` is handed the raw Django request rather than a parsed body, and
``ack`` owns the response shape.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


class GatewayError(Exception):
    """A gateway could not do what was asked."""

    code = "gateway_error"


class WebhookAuthError(GatewayError):
    """The callback did not authenticate. Answer 401 and record nothing."""

    code = "webhook_unauthenticated"


class WebhookPayloadError(GatewayError):
    """The callback authenticated but could not be understood."""

    code = "webhook_malformed"


class EventKind:
    """The provider-independent vocabulary ``parse_event`` maps onto.

    Anything else is stored and ignored, which is deliberate: a provider that
    invents a new event type must not be able to fail our endpoint.
    """

    PAYMENT_SUCCEEDED = "payment.succeeded"
    PAYMENT_FAILED = "payment.failed"
    PAYMENT_PENDING = "payment.pending"
    PAYMENT_REFUNDED = "payment.refunded"
    PAYMENT_CANCELED = "payment.canceled"

    ACTIONABLE = frozenset(
        {
            PAYMENT_SUCCEEDED,
            PAYMENT_FAILED,
            PAYMENT_PENDING,
            PAYMENT_REFUNDED,
            PAYMENT_CANCELED,
        }
    )


@dataclass(frozen=True, slots=True)
class GatewayEvent:
    """One normalised callback.

    ``event_id`` is the provider's identifier for this delivery and is what the
    ``(gateway, event_id)`` uniqueness is built on. A provider that does not
    supply one must synthesise something stable — a transaction id plus the
    state it moved to — never a timestamp or a random value, or a retry would
    be processed twice.

    ``invoice_ref`` is our invoice number or its UUID; ``external_id`` is the
    provider's transaction id.
    """

    event_id: str
    kind: str
    invoice_ref: str
    external_id: str = ""
    amount: int | None = None
    currency: str = ""
    reason: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Checkout:
    """How the customer is meant to pay a particular invoice.

    ``url`` is a hosted payment page where the provider has one. A gateway that
    settles out of band (a bank transfer, a cash office) leaves it empty and
    puts what the customer needs into ``instructions`` and ``details``.
    """

    gateway: str
    invoice_number: str
    amount: int
    currency: str
    url: str = ""
    method: str = "GET"
    external_id: str = ""
    instructions: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class PaymentGateway(Protocol):
    """What :func:`apps.billing.gateways.get_gateway` returns."""

    #: Matches the key in ``settings.BILLING_GATEWAYS`` and the URL segment of
    #: the webhook endpoint.
    code: str
    label: str

    def create_checkout(self, invoice, *, return_url: str = "") -> Checkout: ...

    def parse_event(self, request) -> GatewayEvent:
        """Authenticate and normalise one callback.

        Raises :class:`WebhookAuthError` or :class:`WebhookPayloadError`.
        """
        ...

    def ack(self, event: GatewayEvent, outcome: str) -> tuple[int, dict[str, Any]]:
        """The success response this provider expects."""
        ...

    def error_response(self, exc: Exception) -> tuple[int, dict[str, Any]]:
        """The failure response this provider expects."""
        ...


class BaseGateway:
    """Defaults for a gateway that answers plain JSON.

    Subclasses override ``create_checkout`` and ``parse_event``; the two
    response helpers only need overriding for a provider with an opinionated
    envelope, such as Payme's JSON-RPC.
    """

    code = "base"
    label = "Base"

    def create_checkout(self, invoice, *, return_url: str = "") -> Checkout:
        raise NotImplementedError

    def parse_event(self, request) -> GatewayEvent:
        raise NotImplementedError

    def ack(self, event: GatewayEvent, outcome: str) -> tuple[int, dict[str, Any]]:
        return 200, {"ok": True, "event_id": event.event_id, "result": outcome}

    def error_response(self, exc: Exception) -> tuple[int, dict[str, Any]]:
        status = 401 if isinstance(exc, WebhookAuthError) else 400
        code = getattr(exc, "code", "gateway_error")
        return status, {"error": {"code": code, "message": str(exc), "details": {}}}
