"""Who a team buys from, and what the team owes them.

``Supplier``
    A directory entry: the builders' merchant, the concrete plant, the man with
    the excavator. It holds no money itself — no cached balance, no "owed"
    column — and it is not linked to the price list, which is what the team
    *sells*.

``SupplierEntry``
    The payables book: one row per movement of what the team owes one
    supplier. It is the third append-only book in the system and keeps the same
    three rules as the client ledger and the cashbox — a balance is
    ``SUM(amount)`` and nothing else, the sign belongs to the kind rather than
    the typist, and a correction is a reversal, never an edit.

A supplier is archived rather than deleted because rows in the book point at
it: removing one would leave a debt that belongs to nobody.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.billing.money import format_minor
from apps.core.models import AppendOnlyModel, AppendOnlyQuerySet, BaseModel
from apps.crm.models import Currency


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


# --- the payables book ------------------------------------------------------


class SupplierEntryKind(models.TextChoices):
    """What a row is, and therefore which way it moves what the team owes.

    The sign convention, enforced by ``supplier_sign_matches_kind``: **positive
    means the team owes the supplier more.** The mirror of the client ledger,
    where positive means the client owes the team.

    ``RETURN`` is goods sent back — the debt falls without any money moving,
    which is why it is a kind of its own rather than a payment with a note.
    """

    PURCHASE = "purchase", _("Purchase")
    PAYMENT = "payment", _("Payment")
    RETURN = "return", _("Return")
    REVERSAL = "reversal", _("Reversal")


#: Kinds that raise what the team owes.
DEBIT_KINDS = frozenset({SupplierEntryKind.PURCHASE})
#: Kinds that lower it.
CREDIT_KINDS = frozenset({SupplierEntryKind.PAYMENT, SupplierEntryKind.RETURN})


class SupplierEntryImmutable(Exception):
    """Raised when something tries to rewrite history."""


class SupplierEntryQuerySet(AppendOnlyQuerySet):
    def for_supplier(self, supplier):
        return self.filter(supplier=supplier)

    def in_currency(self, currency):
        return self.filter(currency=str(currency).upper())


class SupplierEntry(AppendOnlyModel, BaseModel):
    """One movement of what the team owes one supplier. Append-only.

    Rows are never edited and never deleted — :meth:`save` refuses the second
    write, and no endpoint offers one. A mistake is corrected by posting a
    reversal, so the history says what happened *and* what was done about it.
    """

    immutable_error = SupplierEntryImmutable

    supplier = models.ForeignKey(Supplier, related_name="entries", on_delete=models.CASCADE)
    currency = models.CharField(max_length=3, choices=Currency.choices, default=Currency.UZS)
    kind = models.CharField(max_length=16, choices=SupplierEntryKind.choices)

    #: Signed minor units. Positive: the team owes more. Never zero.
    amount = models.BigIntegerField(help_text="Signed minor units; positive means owed.")

    # The day it happened, which is not the day somebody typed it in. Sand
    # delivered on Friday on credit is Friday's debt.
    occurred_on = models.DateField(db_index=True)

    description = models.CharField(max_length=255, blank=True)
    reference = models.CharField(
        max_length=64, blank=True, help_text="Invoice number, waybill, receipt."
    )

    # The cashbox row that carried this payment out of a drawer, when it did.
    # OneToOne, so one payment leaves a box exactly once. The row lives on
    # this side so the cashbox knows nothing about suppliers; SET_NULL because
    # the only way a cashbox row disappears is its whole team being deleted.
    cashbox_entry = models.OneToOneField(
        "cashbox.CashboxEntry",
        related_name="supplier_entry",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    # A reversal points at the row it undoes. OneToOne, so an entry cannot be
    # reversed twice by somebody refreshing the page.
    reverses = models.OneToOneField(
        "self",
        related_name="reversal",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    reversal_reason = models.CharField(max_length=255, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="supplier_entries_created",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    objects = SupplierEntryQuerySet.as_manager()

    class Meta:
        verbose_name = _("supplier entry")
        verbose_name_plural = _("supplier entries")
        ordering = ["-occurred_on", "-created_at"]
        constraints = [
            # The sign convention, in the database: a payment that raises the
            # debt is not a payment, so the row is simply not storable.
            models.CheckConstraint(
                condition=(
                    models.Q(kind="purchase", amount__gte=0)
                    | models.Q(kind="payment", amount__lt=0)
                    | models.Q(kind="return", amount__lte=0)
                    | models.Q(kind="reversal")
                ),
                name="supplier_sign_matches_kind",
            ),
            # Zero only where goods can carry it: samples, a warranty
            # replacement, a bonus bag — an invoice whose lines cost nothing
            # still brings goods in, and those goods need their invoice. The
            # service allows zero only when lines are listed; a reversal of
            # such an invoice is zero too. A payment of nothing is never a
            # payment.
            models.CheckConstraint(
                condition=~models.Q(amount=0)
                | models.Q(kind__in=["purchase", "return", "reversal"]),
                name="supplier_amount_not_zero",
            ),
            # A reversal reverses something; nothing else does.
            models.CheckConstraint(
                condition=(
                    models.Q(kind="reversal", reverses__isnull=False)
                    | (~models.Q(kind="reversal") & models.Q(reverses__isnull=True))
                ),
                name="supplier_reversal_has_a_target",
            ),
        ]
        indexes = [
            # The balance query, covered: one supplier, one currency, summed.
            models.Index(
                fields=["supplier", "currency", "occurred_on"], name="supplier_ledger_balance"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.occurred_on} {self.get_kind_display()} {self.display_amount}"

    def save(self, *args, **kwargs):
        """Append only. Loud on purpose: every balance trusts that a row, once
        written, still says what it said."""
        if not self._state.adding:
            raise SupplierEntryImmutable(
                "Supplier entries are append-only. Post a reversal instead of editing one."
            )
        return super().save(*args, **kwargs)

    @property
    def team(self):
        """The owning team, for :class:`~apps.teams.permissions.IsTeamMember`."""
        return self.supplier.team

    @property
    def display_amount(self) -> str:
        return format_minor(self.amount, self.currency)

    @property
    def is_reversed(self) -> bool:
        return hasattr(self, "reversal")


# A module-level name so the generated client's enum can be pinned in
# ENUM_NAME_OVERRIDES, like the other books'.
SupplierEntryKindChoices = SupplierEntryKind
