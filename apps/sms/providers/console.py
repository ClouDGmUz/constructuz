"""A provider that logs instead of sending.

The default in development and tests, for the same reason "manual" is the
default payment gateway: the whole pipeline — enqueue, the cron worker, retries,
the delivery callback — can be exercised end to end without a credential, a
network call, or a per-message cost.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from decimal import Decimal

from .base import BaseSmsProvider, OutgoingSms, SendResult, StatusResult

logger = logging.getLogger(__name__)


class ConsoleProvider(BaseSmsProvider):
    code = "console"
    label = "Console (logs only)"
    name = "Console"
    description = "Writes messages to the log instead of sending them."
    installable = False

    def send(
        self,
        phone: str,
        text: str,
        *,
        reference: str = "",
        callback_url: str = "",
    ) -> SendResult:
        logger.info("SMS to %s: %s", phone, text)
        return SendResult(provider_message_id=f"console-{uuid.uuid4().hex}", status="waiting")

    def send_batch(
        self,
        messages: Sequence[OutgoingSms],
        *,
        callback_url: str = "",
    ) -> list[SendResult]:
        return [self.send(m.phone, m.text, reference=m.reference) for m in messages]

    def status(self, provider_message_id: str) -> str:
        return "DELIVRD"

    def status_detail(self, provider_message_id: str) -> StatusResult:
        return StatusResult(status="DELIVRD", parts=1)

    def balance(self) -> Decimal | None:
        # Unbounded: nothing is billed.
        return None
