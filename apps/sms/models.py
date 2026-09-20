"""SMS: what to send, what was sent, and what the gateway said about it.

``SmsTemplate``
    A reusable body with ``{{ placeholders }}``. Written once, in the admin, and
    rendered every time a message is queued.

``SmsMessage``
    The outbox. One row per message, queued by :func:`apps.sms.services.enqueue`
    and drained by the ``sms_send`` command. The rendered body is stored on the
    row, so editing a template later never restates a message already sent.

``SmsEvent``
    Every delivery callback from the gateway, stored before it is acted on.
    ``(provider, event_id)`` is unique, which is what makes redelivery a no-op.
"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.core.models import BaseModel

from .crypto import CredentialError, decrypt_credentials, encrypt_credentials
from .templating import extract_variables


class SmsTemplate(BaseModel):
    """A reusable body. Configured in the admin, not in code."""

    code = models.SlugField(
        _("code"),
        max_length=60,
        unique=True,
        help_text=_("How code refers to this template, e.g. `payment_due`."),
    )
    name = models.CharField(_("name"), max_length=120)
    body = models.TextField(
        _("body"),
        help_text=_("Plain text. Use {{ placeholders }} for values filled at send time."),
    )
    variables = models.JSONField(
        _("variables"),
        default=list,
        blank=True,
        help_text=_('Placeholder names this template expects, e.g. ["first_name"].'),
    )
    provider_template_id = models.CharField(
        _("provider template id"),
        max_length=64,
        blank=True,
        help_text=_("Set once the gateway has approved and registered this text."),
    )
    is_active = models.BooleanField(_("active"), default=True)
    description = models.TextField(_("description"), blank=True)

    class Meta:
        verbose_name = _("SMS template")
        verbose_name_plural = _("SMS templates")
        ordering = ["code"]

    def __str__(self) -> str:
        return self.code

    def clean(self) -> None:
        """The declared variables must match the placeholders in the body.

        Both directions matter: an undeclared placeholder would render with no
        value and fail at send time, and a declared name that never appears is
        a typo waiting to be copied into a caller.
        """
        super().clean()
        found = set(extract_variables(self.body))
        declared = set(self.variables or [])
        if found != declared:
            missing = sorted(found - declared)
            extra = sorted(declared - found)
            details = []
            if missing:
                details.append(f"used but not declared: {', '.join(missing)}")
            if extra:
                details.append(f"declared but not used: {', '.join(extra)}")
            raise ValidationError(
                {"variables": _("Variables do not match the body (%s).") % "; ".join(details)}
            )


class SmsProviderConfig(BaseModel):
    """One team's connection to one gateway.

    Credentials are encrypted at rest (see :mod:`.crypto`) and never returned by
    the API: a read exposes only whether it is connected, the sender, and its
    health. One row per ``(team, provider)``, and at most one default per team.
    """

    class Status(models.TextChoices):
        UNKNOWN = "unknown", _("Not checked")
        CONNECTED = "connected", _("Connected")
        ERROR = "error", _("Needs attention")

    team = models.ForeignKey("teams.Team", related_name="sms_providers", on_delete=models.CASCADE)
    provider = models.CharField(max_length=32, db_index=True)
    #: Fernet token; never rendered. Empty means nothing has been entered yet.
    credentials = models.TextField(blank=True)
    is_enabled = models.BooleanField(_("enabled"), default=True)
    is_default = models.BooleanField(_("default"), default=False)

    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.UNKNOWN, db_index=True
    )
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="sms_provider_configs",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        verbose_name = _("SMS provider")
        verbose_name_plural = _("SMS providers")
        ordering = ["provider"]
        constraints = [
            models.UniqueConstraint(
                fields=["team", "provider"], name="one_sms_config_per_team_provider"
            ),
            models.UniqueConstraint(
                fields=["team"],
                condition=models.Q(is_default=True),
                name="one_default_sms_provider_per_team",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.team} · {self.provider}"

    def set_credentials(self, values: dict) -> None:
        self.credentials = encrypt_credentials(values)

    def get_credentials(self) -> dict:
        return decrypt_credentials(self.credentials)

    @property
    def sender(self) -> str:
        """The FROM nickname, read out of the encrypted blob for display."""
        try:
            return str(self.get_credentials().get("sender") or "")
        except CredentialError:
            return ""

    @property
    def is_configured(self) -> bool:
        return bool(self.credentials)


class SmsMessage(BaseModel):
    """One message in the outbox, and its history through the gateway."""

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        SENDING = "sending", _("Sending")
        SENT = "sent", _("Sent")
        FAILED = "failed", _("Failed")
        CANCELLED = "cancelled", _("Cancelled")

    #: States a message does not leave on its own.
    TERMINAL = frozenset({Status.SENT, Status.FAILED, Status.CANCELLED})

    to_phone = models.CharField(_("to"), max_length=20, db_index=True)
    body = models.TextField(_("body"), help_text=_("Rendered at enqueue time; a snapshot."))
    template = models.ForeignKey(
        SmsTemplate,
        related_name="messages",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    context = models.JSONField(_("context"), default=dict, blank=True)

    #: The team this belongs to, when it was queued for one. Null for messages
    #: sent through the deployment-wide provider (the console, ops, tests).
    team = models.ForeignKey(
        "teams.Team",
        related_name="sms_messages",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    #: The team's provider connection used to send it, when there is one.
    provider_config = models.ForeignKey(
        SmsProviderConfig,
        related_name="messages",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    provider = models.CharField(max_length=32, db_index=True)
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.QUEUED, db_index=True
    )

    attempts = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=5)
    next_attempt_at = models.DateTimeField(default=timezone.now, db_index=True)

    #: The gateway's id for the send. For a batch call it is the batch's id.
    provider_message_id = models.CharField(max_length=64, blank=True)
    #: The gateway's latest word on delivery: ``waiting``, ``DELIVRD``, …
    provider_status = models.CharField(max_length=32, blank=True)
    parts_count = models.PositiveIntegerField(null=True, blank=True)
    #: What the gateway charged, in minor units of ``cost_currency``. Filled by
    #: ``sms_sync_status`` from the provider's status report.
    cost = models.BigIntegerField(null=True, blank=True)
    cost_currency = models.CharField(max_length=3, blank=True, default="UZS")
    error = models.TextField(blank=True)

    sent_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)

    idempotency_key = models.CharField(max_length=128, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="sms_messages",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        verbose_name = _("SMS message")
        verbose_name_plural = _("SMS messages")
        ordering = ["-created_at"]
        indexes = [
            # The worker's whole query: due rows, oldest first.
            models.Index(fields=["status", "next_attempt_at"]),
            models.Index(fields=["to_phone", "-created_at"]),
            # The reports screen: one team's messages, newest first.
            models.Index(fields=["team", "-created_at"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["idempotency_key"],
                condition=~models.Q(idempotency_key=""),
                name="one_sms_per_idempotency_key",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.to_phone} [{self.status}]"

    @property
    def is_terminal(self) -> bool:
        return self.status in self.TERMINAL

    # --- state -------------------------------------------------------------

    def mark_sent(self, result) -> None:
        self.status = self.Status.SENT
        self.provider_message_id = result.provider_message_id or self.provider_message_id
        self.provider_status = result.status or self.provider_status
        if result.parts is not None:
            self.parts_count = result.parts
        self.sent_at = timezone.now()
        self.error = ""
        self.save(
            update_fields=[
                "status",
                "provider_message_id",
                "provider_status",
                "parts_count",
                "sent_at",
                "error",
                "updated_at",
            ]
        )

    def mark_retry(self, error: str, *, delay_seconds: int) -> None:
        """Stay queued, but not before ``delay_seconds`` from now."""
        self.status = self.Status.QUEUED
        self.attempts += 1
        self.error = error[:2000]
        self.next_attempt_at = timezone.now() + timedelta(seconds=delay_seconds)
        self.save(update_fields=["status", "attempts", "error", "next_attempt_at", "updated_at"])

    def mark_failed(self, error: str) -> None:
        self.status = self.Status.FAILED
        self.attempts += 1
        self.error = error[:2000]
        self.failed_at = timezone.now()
        self.save(update_fields=["status", "attempts", "error", "failed_at", "updated_at"])

    def mark_synced(self, result) -> None:
        """Record what a provider status report said, without changing the state.

        Only the fields the gateway actually returned are touched, so a report
        that omits the cost never blanks a cost recorded earlier.
        """
        fields = ["provider_status", "updated_at"]
        self.provider_status = result.status or self.provider_status
        if result.parts is not None:
            self.parts_count = result.parts
            fields.append("parts_count")
        if result.cost is not None:
            self.cost = result.cost
            fields.append("cost")
        if result.currency and result.currency != self.cost_currency:
            self.cost_currency = result.currency
            fields.append("cost_currency")
        delivered = (result.status or "").upper() in {"DELIVRD", "DELIVERED"}
        if delivered and self.delivered_at is None:
            self.delivered_at = timezone.now()
            fields.append("delivered_at")
        self.save(update_fields=fields)

    def mark_delivered(self, provider_status: str) -> None:
        self.provider_status = provider_status
        if provider_status.upper() in {"DELIVRD", "DELIVERED"}:
            self.delivered_at = timezone.now()
            self.save(update_fields=["provider_status", "delivered_at", "updated_at"])
        else:
            self.save(update_fields=["provider_status", "updated_at"])


class SmsEvent(BaseModel):
    """A delivery callback, stored on arrival.

    Written before anything is acted on, so a payload that is misread still
    leaves evidence. ``(provider, event_id)`` is unique, so a gateway that
    redelivers a status cannot move a row twice.
    """

    provider = models.CharField(max_length=32, db_index=True)
    event_id = models.CharField(max_length=128)
    status = models.CharField(max_length=32, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    message = models.ForeignKey(
        SmsMessage,
        related_name="events",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        verbose_name = _("SMS event")
        verbose_name_plural = _("SMS events")
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "event_id"], name="one_sms_event_per_provider"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.provider}:{self.event_id}"


# drf-spectacular resolves `ENUM_NAME_OVERRIDES` only as far as
# `module.attribute.choices`; it cannot walk into a class nested in a model.
# This alias pins the generated enum's name. It is the same object, not a copy.
SmsMessageStatus = SmsMessage.Status
SmsProviderStatus = SmsProviderConfig.Status
