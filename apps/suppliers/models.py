"""Who a team buys from: the builders' merchant, the concrete plant, the
man with the excavator.

A supplier is a directory entry and nothing else. It holds no money — what a
team owes a supplier, or paid one, is not recorded here — and it is not linked
to the price list, which is what the team *sells*. Both are deliberate: a
contact list that half-tracks debt is a contact list nobody trusts about debt.
If payables arrive they will be a book of their own, append-only like the
other two, pointing at these rows rather than living on them.

That is also why a supplier is archived rather than deleted. The day a payable
or a purchase names a supplier, removing the row would leave that record
pointing at nothing; archiving now keeps the rule the same before and after.
"""

from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.core.models import BaseModel


class SupplierQuerySet(models.QuerySet):
    def for_team(self, team):
        return self.filter(team=team)

    def live(self):
        return self.filter(is_active=True)

    def archived(self):
        return self.filter(is_active=False)


class Supplier(BaseModel):
    """One company or person a team buys materials or work from.

    ``phone`` is E.164, normalised through :mod:`apps.core.phone` like every
    other number in the system, and unique per team when it is given — the same
    partial index a client has, for the same reason: the number is how a person
    is found again, and two rows answering to one number is one supplier
    entered twice. A name is not unique: two merchants called "Qurilish
    Materiallari" in two districts are two suppliers.
    """

    team = models.ForeignKey("teams.Team", related_name="suppliers", on_delete=models.CASCADE)
    name = models.CharField(_("name"), max_length=160)
    contact_name = models.CharField(_("contact person"), max_length=120, blank=True)
    phone = models.CharField(_("phone number"), max_length=20, blank=True)
    address = models.CharField(_("address"), max_length=255, blank=True)
    note = models.TextField(_("note"), blank=True)

    is_active = models.BooleanField(_("active"), default=True)

    created_by = models.ForeignKey(
        "users.User",
        related_name="suppliers_created",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    objects = SupplierQuerySet.as_manager()

    class Meta:
        verbose_name = _("supplier")
        verbose_name_plural = _("suppliers")
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["team", "phone"],
                condition=~models.Q(phone=""),
                name="unique_supplier_phone_per_team",
            ),
        ]
        indexes = [
            models.Index(fields=["team", "is_active", "name"], name="supplier_team_active"),
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def is_archived(self) -> bool:
        return not self.is_active
