"""Per-team Telegram bots and the messages they send.

The deployment's own bot signs people in (see ``apps.users``); this is a
different thing. A team connects *its own* bot and uses it to reach its people —
and, once a client's chat id has been captured, its clients too.

The bot token is a bearer credential: anyone holding it can post as the bot, so
it is encrypted at rest with the same scheme as an SMS provider's password
(:mod:`apps.sms.crypto`) and never returned by the API.
"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.core.models import BaseModel
from apps.sms.crypto import CredentialError, decrypt_credentials, encrypt_credentials


class TelegramBotConfig(BaseModel):
    """One team's bot: a token, and what the last check made of it."""

    class Status(models.TextChoices):
        UNKNOWN = "unknown", _("Not checked")
        CONNECTED = "connected", _("Connected")
        ERROR = "error", _("Needs attention")

    team = models.OneToOneField("teams.Team", related_name="telegram_bot", on_delete=models.CASCADE)
    #: Fernet token of ``{"token": "..."}``; never rendered.
    credentials = models.TextField(blank=True)
    #: Read from ``getMe`` on install, for display and the ``t.me`` link.
    bot_username = models.CharField(_("username"), max_length=64, blank=True)
    is_enabled = models.BooleanField(_("enabled"), default=True)

    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.UNKNOWN, db_index=True
    )
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="telegram_bots",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        verbose_name = _("Telegram bot")
        verbose_name_plural = _("Telegram bots")

    def __str__(self) -> str:
        return f"{self.team} · @{self.bot_username}" if self.bot_username else str(self.team)

    def set_token(self, token: str) -> None:
        self.credentials = encrypt_credentials({"token": token})

    def get_token(self) -> str:
        try:
            return str(decrypt_credentials(self.credentials).get("token") or "")
        except CredentialError:
            return ""

    @property
    def has_token(self) -> bool:
        return bool(self.credentials)


class TelegramMessage(BaseModel):
    """One message in the Telegram outbox.

    A recipient is either a team member (by their linked Telegram) or a raw chat
    id — the latter is how a client's chat will be addressed once a flow exists
    to capture it. The body and the resolved label are snapshots, so nothing
    drifts if a member is renamed or a client is edited.
    """

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        SENDING = "sending", _("Sending")
        SENT = "sent", _("Sent")
        FAILED = "failed", _("Failed")
        CANCELLED = "cancelled", _("Cancelled")

    TERMINAL = frozenset({Status.SENT, Status.FAILED, Status.CANCELLED})

    team = models.ForeignKey(
        "teams.Team", related_name="telegram_messages", on_delete=models.CASCADE
    )
    #: The bot it goes out through; nulled rather than deleted if the bot is removed.
    bot = models.ForeignKey(
        TelegramBotConfig,
        related_name="messages",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    #: A team member's chat, resolved from their linked Telegram at send time.
    recipient_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="telegram_messages",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    #: A raw chat id, for a client or anything not a member.
    recipient_chat_id = models.BigIntegerField(null=True, blank=True)
    #: What the recipient was called when the message was queued.
    recipient_label = models.CharField(max_length=120, blank=True)

    body = models.TextField(_("body"))

    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.QUEUED, db_index=True
    )
    attempts = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=5)
    next_attempt_at = models.DateTimeField(default=timezone.now, db_index=True)

    #: Telegram's ``message_id`` once accepted.
    provider_message_id = models.BigIntegerField(null=True, blank=True)
    error = models.TextField(blank=True)

    sent_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)

    idempotency_key = models.CharField(max_length=128, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="telegram_messages_created",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        verbose_name = _("Telegram message")
        verbose_name_plural = _("Telegram messages")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "next_attempt_at"]),
            models.Index(fields=["team", "-created_at"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["idempotency_key"],
                condition=~models.Q(idempotency_key=""),
                name="one_telegram_per_idempotency_key",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.recipient_label or self.recipient_chat_id} [{self.status}]"

    @property
    def is_terminal(self) -> bool:
        return self.status in self.TERMINAL

    @property
    def chat_id(self) -> int | None:
        """Where this goes: an explicit chat id, or the member's Telegram."""
        if self.recipient_chat_id is not None:
            return self.recipient_chat_id
        if self.recipient_user is not None:
            return self.recipient_user.telegram_id
        return None

    def mark_sent(self, provider_message_id: int | None) -> None:
        self.status = self.Status.SENT
        if provider_message_id is not None:
            self.provider_message_id = provider_message_id
        self.sent_at = timezone.now()
        self.error = ""
        self.save(
            update_fields=[
                "status",
                "provider_message_id",
                "sent_at",
                "error",
                "updated_at",
            ]
        )

    def mark_retry(self, error: str, *, delay_seconds: int) -> None:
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
