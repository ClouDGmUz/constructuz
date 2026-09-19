"""Applications from phone numbers that are not on the product yet.

An account here is provisioned, never signed up for: the supplier creates a
customer, or a team leader holds a place for a colleague. A number that is
neither leaves somebody at a dead end when they try to sign in, so this is where
they land instead — a request an operator can act on.

The phone is proved *before* the row is written. The bot only refuses a number
after its owner has shared the contact card for it, so the public create
endpoint takes a login session id rather than a raw phone: a request is always
about a number somebody demonstrably controls, which is what keeps the form
from being a way to spam applications for other people's numbers.
"""

from __future__ import annotations

from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.core.models import BaseModel


class AccessRequest(BaseModel):
    """Somebody asking to be put on the product."""

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        APPROVED = "approved", _("Approved")
        REJECTED = "rejected", _("Rejected")

    phone = models.CharField(_("phone number"), max_length=20, db_index=True)
    company_name = models.CharField(_("company name"), max_length=120)
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    email = models.EmailField(blank=True, null=True)  # noqa: DJ001
    note = models.TextField(blank=True)

    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    #: Proved by the Telegram contact share that preceded the request.
    telegram_id = models.BigIntegerField(null=True, blank=True)
    created_ip = models.GenericIPAddressField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            # One open application per number. A rejected or approved one may be
            # followed by another later; only the pending one is unique.
            models.UniqueConstraint(
                fields=["phone"],
                condition=Q(status="pending"),
                name="unique_pending_access_request_per_phone",
            )
        ]
        indexes = [models.Index(fields=["status", "created_at"])]

    def __str__(self) -> str:
        return f"{self.company_name} ({self.phone}, {self.status})"

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    def approve(self) -> None:
        self.status = self.Status.APPROVED
        self.reviewed_at = timezone.now()
        self.save(update_fields=["status", "reviewed_at"])

    def reject(self) -> None:
        self.status = self.Status.REJECTED
        self.reviewed_at = timezone.now()
        self.save(update_fields=["status", "reviewed_at"])
