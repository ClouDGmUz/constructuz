"""The contract every SMS provider implements.

A provider does one thing: hand a message to a gateway and tell us what the
gateway called it. Everything else — rendering the body, deciding who to
message, retrying a failure, recording delivery — is provider-independent and
lives in :mod:`apps.sms.services`. That split is the point: adding a second
gateway is one class here plus one line of settings.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable


class SmsError(Exception):
    """A gateway could not do what was asked. Retryable by default."""

    code = "sms_error"


class SmsAuthError(SmsError):
    """The provider refused our credentials. Retry after a fresh login."""

    code = "sms_unauthenticated"


class SmsRejected(SmsError):
    """The provider understood the request and refused the message.

    Retrying an identical request will fail identically, so this is terminal —
    a malformed number or a sender name that was never approved.
    """

    code = "sms_rejected"


@dataclass(frozen=True, slots=True)
class ProviderField:
    """One input a team must fill in to install this provider.

    The settings screen renders its install form from these, so adding a gateway
    needs no frontend change — only the fields it declares here.
    """

    key: str
    label: str
    secret: bool = False
    required: bool = True
    placeholder: str = ""
    help: str = ""


@dataclass(frozen=True, slots=True)
class OutgoingSms:
    """One message to hand to a provider.

    ``reference`` is our own id for the message, passed through so a delivery
    report can be matched back even when the provider echoes it.
    """

    phone: str
    text: str
    reference: str = ""


@dataclass(frozen=True, slots=True)
class SendResult:
    """What the provider said about one accepted message."""

    provider_message_id: str
    status: str = "waiting"
    parts: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class StatusResult:
    """What the provider's status report says about a message already sent.

    ``cost`` is minor units of ``currency``, matching how the rest of the
    project stores money; ``None`` where the gateway does not report it.
    """

    status: str = ""
    parts: int | None = None
    cost: int | None = None
    currency: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class SmsProvider(Protocol):
    """What :func:`apps.sms.providers.get_provider` returns."""

    #: Matches the key in ``settings.SMS_PROVIDERS`` and the URL segment of the
    #: delivery-callback endpoint.
    code: str
    label: str

    def send(
        self,
        phone: str,
        text: str,
        *,
        reference: str = "",
        callback_url: str = "",
    ) -> SendResult: ...

    def send_batch(
        self,
        messages: Sequence[OutgoingSms],
        *,
        callback_url: str = "",
    ) -> list[SendResult]: ...

    def status(self, provider_message_id: str) -> str:
        """The provider's current word on a message we already sent."""
        ...

    def status_detail(self, provider_message_id: str) -> StatusResult:
        """Status, parts and cost in one call, where the gateway offers them."""
        ...

    def balance(self) -> Decimal | None:
        """Remaining credit, when the provider exposes it."""
        ...


class BaseSmsProvider:
    """Defaults for a provider whose batch API is just a loop of sends."""

    code = "base"
    label = "Base"

    #: Shown on the settings card.
    name = "Base"
    description = ""
    docs_url = ""
    #: Whether a team may connect its own account. False for dev-only providers
    #: such as the console one, which are configured in the environment.
    installable = False
    #: Credentials a team must supply to install. Drives the install form.
    fields: tuple[ProviderField, ...] = ()

    def send(
        self,
        phone: str,
        text: str,
        *,
        reference: str = "",
        callback_url: str = "",
    ) -> SendResult:
        raise NotImplementedError

    def send_batch(
        self,
        messages: Sequence[OutgoingSms],
        *,
        callback_url: str = "",
    ) -> list[SendResult]:
        return [
            self.send(
                message.phone,
                message.text,
                reference=message.reference,
                callback_url=callback_url,
            )
            for message in messages
        ]

    def status(self, provider_message_id: str) -> str:
        raise NotImplementedError

    def status_detail(self, provider_message_id: str) -> StatusResult:
        return StatusResult(status=self.status(provider_message_id))

    def balance(self) -> Decimal | None:
        return None
