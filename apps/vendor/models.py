"""The licence the vendor hub signed for a team.

Billing is moving out of this product into the vendor hub (repo
``ClouDGmUz/vendor-hub``, contract in its ``docs/CONTRACT.md``). The hub decides
whether a team has paid and signs an Ed25519 licence saying until when; this
product only stores the newest one and enforces it.

One row per team, replaced in place by a higher serial. It is a delivery slot,
not a history: the hub keeps every licence it ever issued, and the token itself
is kept so the signature can be re-checked at any time rather than trusting the
denormalised columns next to it.
"""

from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.core.models import BaseModel


class TeamLicence(BaseModel):
    team = models.OneToOneField(
        "teams.Team", related_name="vendor_licence", on_delete=models.CASCADE
    )
    serial = models.PositiveIntegerField()
    token = models.TextField()

    account_id = models.CharField(
        _("payment id"), max_length=16, blank=True, help_text=_("What the team pays to: CON-0001")
    )
    plan = models.CharField(max_length=40, blank=True)
    status = models.CharField(max_length=16)
    valid_until = models.DateTimeField(null=True, blank=True)
    grace_days = models.PositiveSmallIntegerField(default=0)
    limits = models.JSONField(default=dict, blank=True)
    modules = models.JSONField(default=list, blank=True)

    class Meta:
        verbose_name = _("vendor licence")
        verbose_name_plural = _("vendor licences")

    def __str__(self) -> str:
        return f"{self.team} #{self.serial}"
