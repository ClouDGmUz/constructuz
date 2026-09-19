"""User model (phone as identifier) and the Telegram login handshake."""

from __future__ import annotations

import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.core.models import UUIDModel

from .managers import UserManager


class User(UUIDModel, AbstractBaseUser, PermissionsMixin):
    """Identified by phone. Password is optional (Telegram-only accounts)."""

    phone = models.CharField(_("phone number"), max_length=20, unique=True, db_index=True)
    is_phone_verified = models.BooleanField(_("phone verified"), default=False)

    telegram_id = models.BigIntegerField(
        _("telegram user id"), unique=True, null=True, blank=True, db_index=True
    )
    telegram_username = models.CharField(max_length=64, blank=True)

    # null (not "") on purpose: the partial unique constraint below ignores
    # NULLs, so any number of accounts may have no email while set addresses
    # stay unique. Empty strings would collide with each other instead.
    email = models.EmailField(_("email address"), blank=True, null=True)  # noqa: DJ001
    first_name = models.CharField(_("first name"), max_length=150, blank=True)
    last_name = models.CharField(_("last name"), max_length=150, blank=True)

    is_staff = models.BooleanField(_("staff status"), default=False)
    is_active = models.BooleanField(_("active"), default=True)
    date_joined = models.DateTimeField(_("date joined"), default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    objects = UserManager()

    USERNAME_FIELD = "phone"
    REQUIRED_FIELDS: list[str] = []

    class Meta:
        verbose_name = _("user")
        verbose_name_plural = _("users")
        ordering = ["-date_joined"]
        constraints = [
            models.UniqueConstraint(
                fields=["email"],
                condition=models.Q(email__isnull=False),
                name="unique_email_when_set",
            )
        ]

    def __str__(self) -> str:
        return self.phone

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def has_telegram(self) -> bool:
        return self.telegram_id is not None


def _default_link_expiry():
    return timezone.now() + timedelta(seconds=settings.PHONE_LOGIN_LINK_TTL)


class PhoneLoginSession(UUIDModel):
    """One login attempt for one phone number.

    Two delivery modes:

    ``LINK``
        First contact. The client opens ``t.me/<bot>?start=<nonce>`` and taps
        *Share my phone number*; the bot webhook confirms the session only if
        the contact Telegram vouches for matches :attr:`phone`.

    ``CODE``
        The phone is already bound to a Telegram account, so the bot sends a
        six-digit code straight to that chat. Only the hash is stored.
    """

    class Mode(models.TextChoices):
        LINK = "link", _("Deep link + shared contact")
        CODE = "code", _("Code sent to bound chat")

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        CONFIRMED = "confirmed", _("Confirmed")
        CONSUMED = "consumed", _("Consumed")
        FAILED = "failed", _("Failed")

    phone = models.CharField(max_length=20, db_index=True)
    mode = models.CharField(max_length=8, choices=Mode.choices)
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True
    )

    nonce = models.CharField(max_length=64, unique=True, db_index=True)
    code_hash = models.CharField(max_length=128, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)

    #: Why a session ended up FAILED, when it is worth telling the browser.
    #: ``not_provisioned`` is the one that leads to an access request; a
    #: mismatch is just a refused sign-in.
    failure_reason = models.CharField(max_length=32, blank=True)

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE
    )
    telegram_id = models.BigIntegerField(null=True, blank=True)
    telegram_chat_id = models.BigIntegerField(null=True, blank=True)

    created_ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    expires_at = models.DateTimeField(default=_default_link_expiry)
    confirmed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["phone", "status"])]

    def __str__(self) -> str:
        return f"{self.phone} [{self.mode}/{self.status}]"

    # --- construction ------------------------------------------------------

    @classmethod
    def new_nonce(cls) -> str:
        return secrets.token_urlsafe(32)  # 43 chars, fits Telegram's 64-char start payload

    @classmethod
    def issue_code(cls) -> str:
        return f"{secrets.randbelow(1_000_000):06d}"

    def set_code(self, code: str) -> None:
        self.code_hash = make_password(code)

    def check_code(self, code: str) -> bool:
        return bool(self.code_hash) and check_password(code, self.code_hash)

    # --- state -------------------------------------------------------------

    @property
    def is_expired(self) -> bool:
        return timezone.now() >= self.expires_at

    @property
    def is_open(self) -> bool:
        """Still able to accept a confirmation."""
        return self.status == self.Status.PENDING and not self.is_expired

    def confirm(self, user: User, telegram_id: int | None = None) -> None:
        self.user = user
        self.status = self.Status.CONFIRMED
        self.confirmed_at = timezone.now()
        if telegram_id is not None:
            self.telegram_id = telegram_id
        self.save(update_fields=["user", "status", "confirmed_at", "telegram_id"])

    def consume(self) -> None:
        """Mark the session spent so its tokens are only ever handed out once."""
        self.status = self.Status.CONSUMED
        self.save(update_fields=["status"])

    def fail(self, reason: str = "") -> None:
        self.status = self.Status.FAILED
        if reason:
            self.failure_reason = reason
        self.save(update_fields=["status", "failure_reason"])

    @property
    def can_apply(self) -> bool:
        """Whether this session may be spent on an access request.

        Only a link session the bot refused because the number is unknown, and
        only while it is still fresh — the request endpoint trusts this, so it
        is kept here rather than spelled out at the one call site.
        """
        return (
            self.mode == self.Mode.LINK
            and self.status == self.Status.FAILED
            and self.failure_reason == "not_provisioned"
            and timezone.now() < self.expires_at
        )

    def register_attempt(self) -> None:
        self.attempts += 1
        if self.attempts >= settings.PHONE_LOGIN_MAX_ATTEMPTS:
            self.status = self.Status.FAILED
        self.save(update_fields=["attempts", "status"])
