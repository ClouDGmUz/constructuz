"""The team's cash: what came in, what went out, and what is left in each box.

Where the client ledger answers *what a customer owes us*, this answers *what
we are holding*. The two are different questions and deliberately different
tables — a client can owe 40 000 000 while the drawer is empty, and no single
number can honestly say both.

The shape of the module:

``Cashbox``
    One place money sits: the drawer in the site office, a bank account, a
    card. Named, owned by exactly one team, and denominated in exactly one
    currency. Several per team is the normal case.

``CashboxEntry``
    One movement into or out of one box. Append-only, in minor units, and the
    **only** source of a balance — there is no cached total on the box, for the
    same reason there is none on a client: a stored balance is a balance that
    will one day disagree with the rows it claims to add up.

**The sign convention is the opposite of the client ledger's, and that is not
an accident.** Here, positive means *we are holding more*. There, positive
means *the client owes more*. A customer paying 5 000 000 lowers their ledger
balance by that amount and raises a cashbox balance by the same amount; the two
rows disagree in sign because they record two different facts about one event.
``cashbox_sign_matches_kind`` keeps this in the database rather than in a
docstring somebody will one day not read.

One currency per box, held on the box and never copied onto the row. An entry
cannot drift into a currency its box does not hold, because there is nothing on
the entry to drift.

Corrections never rewrite a row. A mistake is undone by
:func:`~apps.cashbox.services.reverse_entry`, which posts the opposite and
leaves both visible.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.billing.money import format_minor
from apps.core.models import BaseModel

# The currency list lives with the client ledger because that is where it was
# first needed. Both modules quoting from one list is the point: a box in a
# currency no client can be billed in is a box nothing can ever be paid into.
from apps.crm.models import Currency


class CashboxKind(models.TextChoices):
    """What kind of place the money is sitting in."""

    CASH = "cash", _("Cash")
    BANK = "bank", _("Bank account")
    CARD = "card", _("Card")
    OTHER = "other", _("Other")


class CashboxEntryKind(models.TextChoices):
    """What a row is, and therefore which way it moves the balance.

    The sign convention, enforced by ``cashbox_sign_matches_kind``: **positive
    means the team is holding more**.

    ``OPENING`` is what a box starts with — the float already in the drawer on
    the day somebody first opens the screen. It is a row like any other rather
    than a column on the box, so a balance stays ``SUM(amount)`` with no
    special case, and the day the float was counted is recorded along with it.
    """

    INCOME = "income", _("Income")
    EXPENSE = "expense", _("Expense")
    OPENING = "opening", _("Opening balance")
    REVERSAL = "reversal", _("Reversal")


#: Kinds that raise what the team is holding.
IN_KINDS = frozenset({CashboxEntryKind.INCOME, CashboxEntryKind.OPENING})
#: Kinds that lower it.
OUT_KINDS = frozenset({CashboxEntryKind.EXPENSE})


class CashboxCategory(models.TextChoices):
    """What the money was for.

    Flat choices rather than the tree a chart of accounts would be. A crew
    wants "fuel" and "salary" on a report, not a hierarchy it has to maintain,
    and a list every team shares is a list the operator console can report
    across teams later. Adding one is a line here and a migration that touches
    no data.
    """

    CLIENT_PAYMENT = "client_payment", _("Client payment")
    SALES = "sales", _("Other sales")
    INVESTMENT = "investment", _("Owner contribution")
    MATERIALS = "materials", _("Materials")
    SUBCONTRACTOR = "subcontractor", _("Subcontractor")
    SALARY = "salary", _("Salary")
    FUEL = "fuel", _("Fuel and transport")
    EQUIPMENT = "equipment", _("Equipment and tools")
    RENT = "rent", _("Rent")
    UTILITIES = "utilities", _("Utilities")
    TAX = "tax", _("Tax and duties")
    SUBSCRIPTION = "subscription", _("Software and subscriptions")
    OTHER = "other", _("Other")


class CashboxQuerySet(models.QuerySet):
    def for_team(self, team):
        return self.filter(team=team)

    def open(self):
        """Boxes still in use. What every picker is built on."""
        return self.filter(closed_at__isnull=True)

    def in_currency(self, currency):
        return self.filter(currency=str(currency).upper())


class Cashbox(BaseModel):
    """One place a team's money sits, in one currency.

    Closing is archival, not deletion: a box that held money for two years is
    the only explanation for where that money went, so ``closed_at`` takes it
    out of the pickers and leaves every row it holds readable.
    """

    team = models.ForeignKey("teams.Team", related_name="cashboxes", on_delete=models.CASCADE)
    name = models.CharField(_("name"), max_length=120)
    kind = models.CharField(
        _("kind"), max_length=16, choices=CashboxKind.choices, default=CashboxKind.CASH
    )
    # Not editable after creation; see services.update_cashbox for why.
    currency = models.CharField(
        _("currency"), max_length=3, choices=Currency.choices, default=Currency.UZS
    )
    note = models.TextField(_("note"), blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="cashboxes_created",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="cashboxes_closed",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    objects = CashboxQuerySet.as_manager()

    class Meta:
        verbose_name = _("cashbox")
        verbose_name_plural = _("cashboxes")
        ordering = ["name"]
        constraints = [
            # Two boxes called "Main cash" is two people guessing which one the
            # money went into. Partial, so a closed box gives its name back
            # rather than reserving it forever.
            models.UniqueConstraint(
                fields=["team", "name"],
                condition=models.Q(closed_at__isnull=True),
                name="unique_open_cashbox_name_per_team",
            ),
        ]
        indexes = [
            models.Index(fields=["team", "name"], name="cashbox_team_name"),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.currency})"

    @property
    def is_closed(self) -> bool:
        return self.closed_at is not None


class CashboxEntryQuerySet(models.QuerySet):
    def for_cashbox(self, cashbox):
        return self.filter(cashbox=cashbox)

    def for_team(self, team):
        return self.filter(cashbox__team=team)

    def in_currency(self, currency):
        return self.filter(cashbox__currency=str(currency).upper())

    def balance(self) -> int:
        """Minor units, of whatever this queryset was already narrowed to.

        Callers narrow to one box, or to one currency across boxes. Summing
        across currencies would be arithmetic on two different things, so
        nothing here does it for them.
        """
        return self.aggregate(total=models.Sum("amount"))["total"] or 0


class CashboxEntry(BaseModel):
    """One movement into or out of one box. Append-only.

    Rows are never edited and never deleted — :meth:`save` refuses the second
    write, and there is no endpoint that offers one. A mistake is corrected by
    posting a reversal, so the history says what happened *and* what was done
    about it.
    """

    cashbox = models.ForeignKey(Cashbox, related_name="entries", on_delete=models.CASCADE)
    kind = models.CharField(max_length=16, choices=CashboxEntryKind.choices)
    category = models.CharField(
        max_length=24, choices=CashboxCategory.choices, blank=True, db_index=True
    )

    #: Signed minor units of the box's currency. Positive: the team holds more.
    amount = models.BigIntegerField(help_text="Signed minor units; positive means held.")

    # The day the money moved, which is not the day somebody typed it in. Cash
    # handed over on site on Friday belongs to Friday.
    occurred_on = models.DateField(db_index=True)

    description = models.CharField(max_length=255, blank=True)
    #: Who it came from or went to. Free text on purpose: most counterparties
    #: are a supplier nobody will ever want a record of.
    counterparty = models.CharField(_("counterparty"), max_length=160, blank=True)
    reference = models.CharField(
        max_length=64, blank=True, help_text="Receipt number, transfer reference, statement line."
    )

    # The client-ledger row this banks, when it banks one. OneToOne, so one
    # payment reaches the drawer exactly once however many times a retry and an
    # impatient operator both try.
    source_ledger_entry = models.OneToOneField(
        "crm.LedgerEntry",
        related_name="cashbox_entry",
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
        related_name="cashbox_entries_created",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    objects = CashboxEntryQuerySet.as_manager()

    class Meta:
        verbose_name = _("cashbox entry")
        verbose_name_plural = _("cashbox entries")
        ordering = ["-occurred_on", "-created_at"]
        constraints = [
            # The sign convention, in the database rather than in a docstring
            # somebody will one day not read. An expense that raises the
            # balance is not an expense, and no amount of application code can
            # make it one, so the row is simply not storable.
            models.CheckConstraint(
                condition=(
                    models.Q(kind__in=["income", "opening"], amount__gt=0)
                    | models.Q(kind="expense", amount__lt=0)
                    | models.Q(kind="reversal")
                ),
                name="cashbox_sign_matches_kind",
            ),
            models.CheckConstraint(condition=~models.Q(amount=0), name="cashbox_amount_not_zero"),
            # A reversal reverses something; nothing else does.
            models.CheckConstraint(
                condition=(
                    models.Q(kind="reversal", reverses__isnull=False)
                    | (~models.Q(kind="reversal") & models.Q(reverses__isnull=True))
                ),
                name="cashbox_reversal_has_a_target",
            ),
        ]
        indexes = [
            # The balance query, covered: one box, summed.
            models.Index(fields=["cashbox", "occurred_on"], name="cashbox_balance"),
            models.Index(fields=["cashbox", "kind"], name="cashbox_entry_kind"),
            # The category report, covered: one box, grouped, over a range.
            models.Index(fields=["cashbox", "category", "occurred_on"], name="cashbox_category"),
        ]

    def __str__(self) -> str:
        return f"{self.occurred_on} {self.get_kind_display()} {self.display_amount}"

    def save(self, *args, **kwargs):
        """Append only.

        Loud on purpose. Everything that reads a balance trusts that a row,
        once written, still says what it said — and every report and
        reconciliation downstream is built on that.
        """
        if not self._state.adding:
            raise CashboxImmutable(
                "Cashbox entries are append-only. Post a reversal instead of editing one."
            )
        return super().save(*args, **kwargs)

    @property
    def team(self):
        """The owning team, for :class:`~apps.teams.permissions.IsTeamMember`."""
        return self.cashbox.team

    @property
    def currency(self) -> str:
        """The box's currency. Never stored here, so it cannot disagree."""
        return self.cashbox.currency

    @property
    def display_amount(self) -> str:
        return format_minor(self.amount, self.currency)

    @property
    def direction(self) -> str:
        """``in`` or ``out``, read off the sign rather than stored beside it."""
        return "in" if self.amount > 0 else "out"

    @property
    def is_reversed(self) -> bool:
        return hasattr(self, "reversal")


class CashboxImmutable(Exception):
    """Raised when something tries to rewrite history."""


# See the note in apps/billing/models.py: module-level names so the generated
# client enums for these choice sets can be pinned in ENUM_NAME_OVERRIDES.
CashboxKindChoices = CashboxKind
CashboxEntryKindChoices = CashboxEntryKind
CashboxCategoryChoices = CashboxCategory
