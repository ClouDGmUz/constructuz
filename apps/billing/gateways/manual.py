"""The gateway for money this deployment settles itself.

Use it when payment happens somewhere this API does not control — a bank
transfer, a cash office, an accountant's spreadsheet, an acquirer whose adapter
has not been written yet. The customer is told what to pay and what reference
to quote; whoever confirms the money arrived posts a signed callback (or marks
the invoice paid in the admin, which does the same thing).

That callback is a real, authenticated webhook rather than an open endpoint, so
the plumbing that a Payme or Stripe adapter will use — signature check, event
storage, idempotency, seat grant — is exercised from day one and does not have
to be invented later.

Signing follows the scheme every major provider converged on::

    signed = f"{timestamp}.{raw_body}"
    header = "sha256=" + hmac_sha256(BILLING_WEBHOOK_SECRET, signed).hexdigest()

sent as ``X-Billing-Timestamp`` and ``X-Billing-Signature``. The timestamp is
inside the signed string, so it cannot be edited to refresh a captured request,
and callbacks older than ``BILLING_WEBHOOK_TOLERANCE`` are refused.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

from django.conf import settings

from .base import (
    BaseGateway,
    Checkout,
    EventKind,
    GatewayEvent,
    WebhookAuthError,
    WebhookPayloadError,
)

SIGNATURE_HEADER = "HTTP_X_BILLING_SIGNATURE"
TIMESTAMP_HEADER = "HTTP_X_BILLING_TIMESTAMP"
SIGNATURE_PREFIX = "sha256="


def sign(body: bytes, timestamp: int, secret: str) -> str:
    """Build the header value for ``body``. Also used by the tests and the
    ``billing_sign`` helper command, so there is one implementation to be wrong."""
    signed = b"%d." % timestamp + body
    digest = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return SIGNATURE_PREFIX + digest


class ManualGateway(BaseGateway):
    code = "manual"
    label = "Manual / bank transfer"

    #: Provider event names mapped onto our vocabulary. The manual gateway
    #: speaks our vocabulary already; a real adapter does the translating here.
    EVENT_MAP = {kind: kind for kind in EventKind.ACTIONABLE}

    def create_checkout(self, invoice, *, return_url: str = "") -> Checkout:
        return Checkout(
            gateway=self.code,
            invoice_number=invoice.number,
            amount=invoice.total,
            currency=invoice.currency,
            url="",
            instructions=settings.BILLING_MANUAL_INSTRUCTIONS,
            details={
                "reference": invoice.number,
                "payee": settings.BILLING_MANUAL_PAYEE,
                "due_at": invoice.due_at.isoformat() if invoice.due_at else None,
            },
        )

    # --- webhook -----------------------------------------------------------

    def parse_event(self, request) -> GatewayEvent:
        self._authenticate(request)
        payload = self._decode(request.body)

        event_id = str(payload.get("event_id") or "").strip()
        if not event_id:
            raise WebhookPayloadError("event_id is required and must be stable across retries.")

        raw_kind = str(payload.get("type") or "").strip()
        kind = self.EVENT_MAP.get(raw_kind, raw_kind)

        invoice_ref = str(payload.get("invoice") or "").strip()
        if not invoice_ref:
            raise WebhookPayloadError("invoice is required.")

        amount = payload.get("amount")
        if amount is not None:
            try:
                amount = int(amount)
            except (TypeError, ValueError) as exc:
                raise WebhookPayloadError("amount must be an integer of minor units.") from exc

        return GatewayEvent(
            event_id=event_id,
            kind=kind,
            invoice_ref=invoice_ref,
            external_id=str(payload.get("external_id") or "")[:128],
            amount=amount,
            currency=str(payload.get("currency") or "")[:3].upper(),
            reason=str(payload.get("reason") or "")[:255],
            raw=payload,
        )

    def _authenticate(self, request) -> None:
        secret = settings.BILLING_WEBHOOK_SECRET
        if not secret:
            # Fail closed. An unsigned money endpoint is worse than a broken one.
            raise WebhookAuthError("BILLING_WEBHOOK_SECRET is not configured.")

        provided = request.META.get(SIGNATURE_HEADER, "")
        raw_timestamp = request.META.get(TIMESTAMP_HEADER, "")
        if not provided or not raw_timestamp:
            raise WebhookAuthError("Missing signature headers.")

        try:
            timestamp = int(raw_timestamp)
        except ValueError as exc:
            raise WebhookAuthError("Malformed timestamp.") from exc

        drift = abs(time.time() - timestamp)
        if drift > settings.BILLING_WEBHOOK_TOLERANCE:
            raise WebhookAuthError("Callback timestamp is outside the accepted window.")

        expected = sign(request.body, timestamp, secret)
        if not hmac.compare_digest(expected, provided):
            raise WebhookAuthError("Signature mismatch.")

    @staticmethod
    def _decode(body: bytes) -> dict[str, Any]:
        try:
            payload = json.loads(body or b"{}")
        except ValueError as exc:
            raise WebhookPayloadError("Body is not valid JSON.") from exc
        if not isinstance(payload, dict):
            raise WebhookPayloadError("Body must be a JSON object.")
        return payload
