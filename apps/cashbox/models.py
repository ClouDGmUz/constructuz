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

``CashboxReason``
    What a movement was for, and which way money may move under it. A
    catalogue each team owns, seeded with the same starting list: a foreign key
    rather than a choices list, so one more reason is a row a leader adds and
    not a migration somebody has to deploy.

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
from apps.core.models import AppendOnlyModel, AppendOnlyQuerySet, BaseModel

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


class CashboxReasonDirection(models.TextChoices):
    """Which way money is allowed to move under a reason.

    A salary is not a thing money arrives as, and an owner's contribution is
    not a thing it leaves as. Binding the direction to the reason is what lets
    a movement form offer the dozen reasons that can apply instead of every
    reason that exists, and what stops "Salary" appearing against money in.

    ``BOTH`` is not a hedge. A reason like "Other" genuinely runs both ways,
    and forcing it into two rows would split a bucket that reads as one.
    """

    IN = "in", _("Money in")
    OUT = "out", _("Money out")
    BOTH = "both", _("Both ways")


#: The directions a movement of this kind may pick from.
DIRECTIONS_FOR_KIND = {
    CashboxEntryKind.INCOME: (CashboxReasonDirection.IN, CashboxReasonDirection.BOTH),
    CashboxEntryKind.OPENING: (CashboxReasonDirection.IN, CashboxReasonDirection.BOTH),
    CashboxEntryKind.EXPENSE: (CashboxReasonDirection.OUT, CashboxReasonDirection.BOTH),
}


#: Reasons the system posts on its own behalf. They are hidden from every
#: picker, so a person can never choose one by mistake.
OPENING_REASON_CODE = "opening"
CLIENT_PAYMENT_REASON_CODE = "client_payment"
OTHER_REASON_CODE = "other"


#: The catalogue every team starts with: ``(code, name, direction, is_system,
#: sort_order)``. A team owns its copy from the moment it is created and may
#: rename, retire or add to it; this list is only the starting point, which is
#: why editing it changes nothing for a team that already exists.
#:
#: The directions are what the names already implied. A salary is not money
#: arriving and an owner's contribution is not money leaving; ``other`` is the
#: one row that genuinely runs both ways.
SEED_REASONS = [
    ("opening", "Opening balance", "in", True, 0),
    ("client_payment", "Client payment", "in", False, 10),
    ("sales", "Other sales", "in", False, 20),
    ("investment", "Owner contribution", "in", False, 30),
    ("materials", "Materials", "out", False, 40),
    ("subcontractor", "Subcontractor", "out", False, 50),
    ("salary", "Salary", "out", False, 60),
    ("fuel", "Fuel and transport", "out", False, 70),
    ("equipment", "Equipment and tools", "out", False, 80),
    ("rent", "Rent", "out", False, 90),
    ("utilities", "Utilities", "out", False, 100),
    ("tax", "Tax and duties", "out", False, 110),
    ("subscription", "Software and subscriptions", "out", False, 120),
    ("other", "Other", "both", False, 130),
]


class CashboxReasonQuerySet(models.QuerySet):
    def for_team(self, team):
        return self.filter(team=team)

    def active(self):
        return self.filter(is_active=True)

    def pickable(self):
        """What a movement form offers: live, and not a system row."""
        return self.active().filter(is_system=False)

    def for_kind(self, kind):
        """Narrowed to the reasons a movement of this kind may carry.

        An unknown kind matches nothing rather than everything: a picker that
        silently widens when it is asked the wrong question is how a salary
        ends up recorded as money in.
        """
        return self.filter(direction__in=DIRECTIONS_FOR_KIND.get(kind, ()))


class CashboxReason(BaseModel):
    """What a movement was for, and which way money may move under it.

    A row rather than a choices list, so adding a reason the day a crew starts
    a new kind of job is something a leader does and not something that has to
    be deployed. Each team owns its own catalogue, seeded from
    :data:`SEED_REASONS` when the team is created: two teams both calling a row
    ``fuel`` is normal and means nothing to each other, which is why ``code`` is
    unique per team rather than globally.

    ``is_system`` rows — the opening balance — are posted by the code itself
    and kept out of the pickers, so a person can never choose one by mistake. ``PROTECT`` on the entry's side means a reason
    that history already uses cannot be deleted — the same refusal to rewrite
    the past the rest of the module is built on. Retiring one is
    ``is_active = False``, which takes it out of the pickers and leaves every
    row that quotes it readable.
    """

    team = models.ForeignKey("teams.Team", related_name="cashbox_reasons", on_delete=models.CASCADE)
    code = models.SlugField(_("code"), max_length=48)
    name = models.CharField(_("name"), max_length=120)
    direction = models.CharField(
        _("direction"),
        max_length=8,
        choices=CashboxReasonDirection.choices,
        default=CashboxReasonDirection.BOTH,
        help_text="Which way money may move under this reason.",
    )
    is_active = models.BooleanField(_("active"), default=True)
    is_system = models.BooleanField(
        _("system"),
        default=False,
        help_text="Posted by the system, hidden from pickers.",
    )
    sort_order = models.PositiveIntegerField(_("order"), default=100)

    objects = CashboxReasonQuerySet.as_manager()

    class Meta:
        verbose_name = _("cashbox reason")
        verbose_name_plural = _("cashbox reasons")
        ordering = ["sort_order", "name"]
        constraints = [
            # Two rows sharing a code on one team is two buckets a report
            # cannot tell apart. Across teams it is simply two teams using the
            # same word, which is none of the database's business.
            models.UniqueConstraint(fields=["team", "code"], name="unique_cashbox_reason_per_team"),
        ]
        indexes = [
            models.Index(fields=["team", "is_active", "sort_order"], name="cashbox_reason_active"),
        ]

    def __str__(self) -> str:
        return self.name

    def allows(self, kind) -> bool:
        """Whether a movement of this kind may be posted under this reason."""
        return self.direction in DIRECTIONS_FOR_KIND.get(kind, ())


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


class CashboxImmutable(Exception):
    """Raised when something tries to rewrite history."""


class CashboxEntryQuerySet(AppendOnlyQuerySet):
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


class CashboxEntry(AppendOnlyModel, BaseModel):
    """One movement into or out of one box. Append-only.

    Rows are never edited and never deleted — :meth:`save` refuses the second
    write, and there is no endpoint that offers one. A mistake is corrected by
    posting a reversal, so the history says what happened *and* what was done
    about it.
    """

    immutable_error = CashboxImmutable

    cashbox = models.ForeignKey(Cashbox, related_name="entries", on_delete=models.CASCADE)
    kind = models.CharField(max_length=16, choices=CashboxEntryKind.choices)
    #: What the money was for. Required: an amount with no reason is a figure a
    #: report cannot place. PROTECT, so a reason history already uses cannot be
    #: deleted out from under it.
    reason = models.ForeignKey(CashboxReason, related_name="entries", on_delete=models.PROTECT)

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

    # The client-ledger row this banks, when it banks one. A ForeignKey, not a
    # OneToOne: a payment banked into the wrong box is reversed out of it and
    # banked again into the right one, and both banking rows name the payment.
    # "In a box at most once" means at most one *unreversed* row, which no
    # index can say because the reversal is another row; bank_client_payment
    # holds it by locking the ledger row before it looks.
    source_ledger_entry = models.ForeignKey(
        "crm.LedgerEntry",
        related_name="cashbox_entries",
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
            # The reason report, covered: one box, grouped, over a range.
            models.Index(fields=["cashbox", "reason", "occurred_on"], name="cashbox_reason"),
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


# See the note in apps/billing/models.py: module-level names so the generated
# client enums for these choice sets can be pinned in ENUM_NAME_OVERRIDES.
CashboxKindChoices = CashboxKind
CashboxEntryKindChoices = CashboxEntryKind
