"""Clients, the people at them, and everything said to them.

The shape of the module:

``Client``
    One organisation or private customer, owned by exactly one team. Carries
    the fields every screen needs — name, phone, email, location, status — and
    nothing that belongs to a conversation.

``ClientContact``
    A person at that client. A company has a director who signs and a foreman
    who answers the phone; both are contacts, at most one is primary.

``ClientNote``
    The interaction log: a call, a site visit, a message, a plain note. This is
    what makes the module worth anything a year later.

``PaymentSchedule`` / ``ScheduledPayment``
    What a client *agreed* to pay and when: a date range, and an amount against
    each date inside it. A plan, not money — nothing here moves a balance.

``LedgerEntry``
    What actually happened. One append-only table per client, in minor units,
    and the **only** source of truth for a balance. Nothing anywhere caches a
    total; every balance in this codebase is ``SUM(amount)`` over these rows,
    filtered by currency, because a cached balance is a balance that will one
    day disagree with its own history.

Invariants the database enforces, rather than trusting application code:

- a phone appears at most once per team (``unique_client_phone_per_team``)
- an imported reference appears at most once per team (``unique_client_ref_per_team``)
- a client has at most one primary contact (``one_primary_contact``)

All three are partial indexes, so blank phones, blank references and ordinary
contacts are free to repeat.

Deletion is archival. ``archived_at`` is the soft-delete marker and
:meth:`ClientQuerySet.live` is what every default listing is built on, so a
client that was removed keeps its history and can be brought back.
"""

from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.billing.money import format_minor
from apps.core.models import AppendOnlyModel, AppendOnlyQuerySet, BaseModel
from apps.sms.templating import extract_variables

#: Placeholders a team may use in a reminder body.
ALLOWED_REMINDER_VARIABLES = frozenset(
    {"client_name", "amount", "due_date", "days_left", "days_overdue"}
)


def default_country() -> str:
    """Country new clients start in; ``DEFAULT_COUNTRY`` in settings."""
    return getattr(settings, "DEFAULT_COUNTRY", "") or ""


def default_before_offsets() -> list[int]:
    """A new team's reminder ladder starts as the deployment's."""
    return [int(day) for day in getattr(settings, "CRM_REMINDER_BEFORE_OFFSETS", [7, 5, 3])]


def default_overdue_offsets() -> list[int]:
    return [int(day) for day in getattr(settings, "CRM_REMINDER_OVERDUE_OFFSETS", [1, 3, 7])]


def default_on_due() -> bool:
    return bool(getattr(settings, "CRM_REMINDER_ON_DUE", True))


class ClientKind(models.TextChoices):
    COMPANY = "company", _("Company")
    INDIVIDUAL = "individual", _("Individual")


class ClientStatus(models.TextChoices):
    """Where the relationship stands. Not the same thing as archived."""

    LEAD = "lead", _("Lead")
    ACTIVE = "active", _("Active")
    INACTIVE = "inactive", _("Inactive")
    LOST = "lost", _("Lost")


class ClientSource(models.TextChoices):
    """How this client first arrived. What marketing spend is judged on."""

    REFERRAL = "referral", _("Referral")
    TELEGRAM = "telegram", _("Telegram")
    WEBSITE = "website", _("Website")
    CALL = "call", _("Inbound call")
    WALK_IN = "walk_in", _("Walk-in")
    REPEAT = "repeat", _("Repeat customer")
    OTHER = "other", _("Other")


class NoteKind(models.TextChoices):
    NOTE = "note", _("Note")
    CALL = "call", _("Call")
    MEETING = "meeting", _("Meeting")
    SITE_VISIT = "site_visit", _("Site visit")
    MESSAGE = "message", _("Message")


class ClientQuerySet(models.QuerySet):
    def live(self):
        """Everything not archived — what a listing means by "clients"."""
        return self.filter(archived_at__isnull=True)

    def archived(self):
        return self.filter(archived_at__isnull=False)

    def for_team(self, team):
        return self.filter(team=team)

    def for_user(self, user):
        """Every client on every team this person belongs to.

        The one query behind a cross-team search. Scoped by membership, so it
        cannot widen to a tenant the caller is not on.
        """
        return self.filter(team__memberships__user=user).distinct()

    def with_related(self):
        """The joins a serialized client needs, done once.

        A page of 20 clients is a handful of queries rather than a hundred;
        this is why every view builds its queryset from here.
        """
        return self.select_related("team", "owner", "created_by")


class Client(BaseModel):
    """A customer of one team."""

    team = models.ForeignKey("teams.Team", related_name="clients", on_delete=models.CASCADE)

    kind = models.CharField(
        _("kind"), max_length=16, choices=ClientKind.choices, default=ClientKind.COMPANY
    )
    status = models.CharField(
        _("status"), max_length=16, choices=ClientStatus.choices, default=ClientStatus.LEAD
    )
    source = models.CharField(
        _("source"), max_length=16, choices=ClientSource.choices, default=ClientSource.OTHER
    )

    name = models.CharField(_("name"), max_length=200)
    # E.164, normalised on the way in by apps.core.serializers.PhoneField, so a
    # number typed four different ways is still one client.
    phone = models.CharField(_("phone number"), max_length=20, blank=True, db_index=True)
    email = models.EmailField(_("email address"), blank=True)

    # --- location ----------------------------------------------------------
    # Flat columns rather than a related table: every screen shows them, every
    # filter uses them, and an address has no life of its own.
    country = models.CharField(_("country"), max_length=2, blank=True, default=default_country)
    region = models.CharField(_("region"), max_length=120, blank=True)
    district = models.CharField(_("district"), max_length=120, blank=True)
    city = models.CharField(_("city"), max_length=120, blank=True)
    address_line = models.CharField(_("address"), max_length=255, blank=True)
    postal_code = models.CharField(_("postal code"), max_length=16, blank=True)
    # Nullable rather than 0/0: null means "not located yet", and 0/0 is a real
    # point in the Gulf of Guinea that would show up on a map.
    latitude = models.DecimalField(
        _("latitude"), max_digits=9, decimal_places=6, null=True, blank=True
    )
    longitude = models.DecimalField(
        _("longitude"), max_digits=9, decimal_places=6, null=True, blank=True
    )

    website = models.URLField(_("website"), blank=True)
    tax_id = models.CharField(_("tax id"), max_length=32, blank=True)

    # Whoever holds the relationship. Nullable: unassigned is a real state, and
    # it is the one the "nobody is on this" queue is built from.
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="clients_owned",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    # The id this row had in whatever system it came from. Unique per team, so
    # re-running an import updates rather than duplicates.
    external_ref = models.CharField(_("external reference"), max_length=64, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="clients_created",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    archived_at = models.DateTimeField(null=True, blank=True, db_index=True)
    archived_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="clients_archived",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    objects = ClientQuerySet.as_manager()

    class Meta:
        verbose_name = _("client")
        verbose_name_plural = _("clients")
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["team", "phone"],
                condition=~models.Q(phone=""),
                name="unique_client_phone_per_team",
            ),
            models.UniqueConstraint(
                fields=["team", "external_ref"],
                condition=~models.Q(external_ref=""),
                name="unique_client_ref_per_team",
            ),
        ]
        indexes = [
            # Every listing is "this team, newest first" or "this team, by
            # name", and every filter narrows one of those. Covering both keeps
            # a tenant's page off a full scan as the table grows.
            models.Index(fields=["team", "-created_at"], name="crm_client_team_created"),
            models.Index(fields=["team", "name"], name="crm_client_team_name"),
            models.Index(fields=["team", "status"], name="crm_client_team_status"),
            models.Index(fields=["team", "owner"], name="crm_client_team_owner"),
            models.Index(fields=["team", "archived_at"], name="crm_client_team_archived"),
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None

    @property
    def full_address(self) -> str:
        """The address as one line, for a header or an export."""
        parts = [self.address_line, self.district, self.city, self.region, self.country]
        return ", ".join(part for part in parts if part)

    @property
    def has_coordinates(self) -> bool:
        return self.latitude is not None and self.longitude is not None


class ClientContact(BaseModel):
    """A person to reach at a client."""

    client = models.ForeignKey(Client, related_name="contacts", on_delete=models.CASCADE)
    name = models.CharField(_("name"), max_length=200)
    position = models.CharField(_("position"), max_length=120, blank=True)
    phone = models.CharField(_("phone number"), max_length=20, blank=True, db_index=True)
    email = models.EmailField(_("email address"), blank=True)
    is_primary = models.BooleanField(_("primary"), default=False)

    class Meta:
        verbose_name = _("client contact")
        verbose_name_plural = _("client contacts")
        ordering = ["-is_primary", "name"]
        constraints = [
            # Partial index: many contacts, at most one primary. The service
            # demotes the incumbent in the same transaction as it promotes.
            models.UniqueConstraint(
                fields=["client"],
                condition=models.Q(is_primary=True),
                name="one_primary_contact",
            ),
        ]
        indexes = [models.Index(fields=["client", "is_primary"], name="crm_contact_primary")]

    def __str__(self) -> str:
        return f"{self.name} ({self.client})"

    @property
    def team(self):
        """The team this row ultimately belongs to.

        The team permissions and the paywall both ask an object which team it
        is under. Answering here is what lets a contact be guarded by exactly
        the same classes as the client it hangs off.
        """
        return self.client.team


class ClientNote(BaseModel):
    """One entry in a client's history."""

    client = models.ForeignKey(Client, related_name="notes", on_delete=models.CASCADE)
    kind = models.CharField(max_length=16, choices=NoteKind.choices, default=NoteKind.NOTE)
    body = models.TextField(_("body"))

    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="client_notes",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    # When it happened, which is not when it was typed up: a call logged the
    # next morning belongs on the day of the call.
    occurred_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        verbose_name = _("client note")
        verbose_name_plural = _("client notes")
        ordering = ["-occurred_at"]
        indexes = [models.Index(fields=["client", "-occurred_at"], name="crm_note_client_time")]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} - {self.client}"

    @property
    def team(self):
        """See :attr:`ClientContact.team`."""
        return self.client.team


# ---------------------------------------------------------------------------
# Money: what was agreed, and what actually moved.
# ---------------------------------------------------------------------------


class Currency(models.TextChoices):
    """Currencies a client may be billed in.

    Two, because this deployment quotes two. Adding a third is this list plus
    an entry in :data:`apps.billing.money.EXPONENTS` — no migration of amounts,
    since every amount is already an integer count of that currency's minor
    units. What is *not* on offer is adding two currencies together: there is
    no exchange rate in this system, and inventing one would turn a balance
    into a guess. Every total is per currency, always.
    """

    UZS = "UZS", _("So'm")
    USD = "USD", _("US dollar")


class PaymentSchedule(BaseModel):
    """A client's agreed payment plan: a date range with amounts inside it.

    A schedule is a promise, not a movement. It is deliberately not part of the
    balance — putting a plan into the ledger would mean next year's instalment
    counts as money owed today. An instalment reaches the ledger exactly once,
    when it is posted; see :meth:`ScheduledPayment.is_posted`.
    """

    client = models.ForeignKey(Client, related_name="schedules", on_delete=models.CASCADE)
    title = models.CharField(_("title"), max_length=200, blank=True)
    currency = models.CharField(
        _("currency"), max_length=3, choices=Currency.choices, default=Currency.UZS
    )

    starts_on = models.DateField(_("starts on"))
    ends_on = models.DateField(_("ends on"))

    note = models.TextField(_("note"), blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="schedules_created",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="schedules_cancelled",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        verbose_name = _("payment schedule")
        verbose_name_plural = _("payment schedules")
        ordering = ["-starts_on"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(ends_on__gte=models.F("starts_on")),
                name="schedule_range_ordered",
            ),
        ]
        indexes = [
            models.Index(fields=["client", "-starts_on"], name="crm_schedule_client_start"),
        ]

    def __str__(self) -> str:
        return f"{self.title or 'Schedule'} ({self.client})"

    @property
    def team(self):
        """See :attr:`ClientContact.team`."""
        return self.client.team

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled_at is not None

    def covers(self, day) -> bool:
        """Whether ``day`` falls inside the agreed range."""
        return self.starts_on <= day <= self.ends_on


class ScheduledPayment(BaseModel):
    """One date, one amount: what the client pays that day."""

    schedule = models.ForeignKey(
        PaymentSchedule, related_name="installments", on_delete=models.CASCADE
    )
    due_on = models.DateField(_("due on"), db_index=True)
    amount = models.BigIntegerField(
        _("amount"), help_text="Minor units of the schedule's currency."
    )
    note = models.CharField(_("note"), max_length=200, blank=True)

    # The charge this instalment became. A OneToOne, so the database itself
    # guarantees an instalment can be posted at most once however many times a
    # cron job, a retry and an impatient operator all try at once.
    posted_entry = models.OneToOneField(
        "crm.LedgerEntry",
        related_name="installment_posting",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("scheduled payment")
        verbose_name_plural = _("scheduled payments")
        ordering = ["due_on"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0), name="installment_amount_positive"
            ),
            # One amount per date. A second tap on "add" is the same row, not a
            # duplicate instalment nobody notices until the totals are wrong.
            # Partial: a cancelled instalment keeps its row for the record but
            # gives up its date, so the corrected one can take it.
            models.UniqueConstraint(
                fields=["schedule", "due_on"],
                condition=models.Q(cancelled_at__isnull=True),
                name="one_installment_per_date",
            ),
        ]
        indexes = [
            models.Index(fields=["schedule", "due_on"], name="crm_installment_due"),
        ]

    def __str__(self) -> str:
        return f"{self.due_on}: {format_minor(self.amount, self.currency)}"

    @property
    def currency(self) -> str:
        return self.schedule.currency

    @property
    def client(self) -> Client:
        return self.schedule.client

    @property
    def team(self):
        """See :attr:`ClientContact.team`."""
        return self.schedule.client.team

    @property
    def is_posted(self) -> bool:
        return self.posted_entry_id is not None

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled_at is not None


class ReminderSettings(BaseModel):
    """One team's reminder policy, overriding the deployment defaults.

    A team that has never opened the settings screen has no row, and the worker
    falls back to ``settings.CRM_REMINDER_*``. Creating a row with offsets
    turns the ladder into the team's own; ``is_enabled`` off silences it
    entirely. The three bodies override the global templates when set, and fall
    back to them when blank.
    """

    team = models.OneToOneField(
        "teams.Team", related_name="reminder_settings", on_delete=models.CASCADE
    )
    is_enabled = models.BooleanField(_("enabled"), default=True)

    #: Positive day counts. Empty means "no reminder on this side". A new row
    #: starts from the deployment defaults, not silent.
    before_offsets = models.JSONField(_("days before"), default=default_before_offsets, blank=True)
    on_due = models.BooleanField(_("on the due day"), default=default_on_due)
    overdue_offsets = models.JSONField(_("days after"), default=default_overdue_offsets, blank=True)

    #: Blank falls back to the global SMS template for that situation.
    before_body = models.TextField(_("before-due message"), blank=True)
    due_body = models.TextField(_("due-day message"), blank=True)
    overdue_body = models.TextField(_("overdue message"), blank=True)

    class Meta:
        verbose_name = _("reminder settings")
        verbose_name_plural = _("reminder settings")

    def __str__(self) -> str:
        return f"Reminders for {self.team}"

    def clean(self) -> None:
        """Offsets are positive whole days; bodies use only known placeholders."""
        super().clean()
        errors: dict[str, str] = {}
        for field in ("before_offsets", "overdue_offsets"):
            values = getattr(self, field) or []
            if not all(isinstance(value, int) and value > 0 for value in values):
                errors[field] = _("Use positive whole numbers of days.")
        for field in ("before_body", "due_body", "overdue_body"):
            body = getattr(self, field) or ""
            unknown = set(extract_variables(body)) - ALLOWED_REMINDER_VARIABLES
            if unknown:
                errors[field] = _("Unknown variables: %s.") % ", ".join(sorted(unknown))
        if errors:
            raise ValidationError(errors)

    def body_for(self, slot: str) -> str:
        return {
            "before": self.before_body,
            "due": self.due_body,
            "overdue": self.overdue_body,
        }.get(slot, "")


class PaymentReminder(BaseModel):
    """One reminder decision for one instalment at one offset.

    The row is the durable record of a trigger: it is created the day the offset
    falls, and unique per ``(installment, offset_days)``, so running the command
    again — or two workers at once — cannot send a second message. ``status``
    says what happened; a ``skipped`` row is retried on a later run within the
    same window (for example once a template or a provider is in place).

    A manual send has ``offset_days`` null and ``is_manual`` set: it is not part
    of the ladder, so it is not constrained to fire once.

    The message itself is a :class:`apps.sms.models.SmsMessage` in the outbox;
    this table is the reason it exists, not a copy of it.
    """

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        SKIPPED = "skipped", _("Skipped")
        FAILED = "failed", _("Failed")

    installment = models.ForeignKey(
        ScheduledPayment, related_name="reminders", on_delete=models.CASCADE
    )
    #: Days from the due date: negative before, 0 on the day, positive after.
    #: Null on a manual send.
    offset_days = models.IntegerField(_("offset"), null=True, blank=True, db_index=True)
    is_manual = models.BooleanField(_("manual"), default=False)
    #: Snapshot, so the row still reads correctly if the instalment moves.
    due_on = models.DateField(_("due on"), db_index=True)
    template_code = models.CharField(_("template"), max_length=60, blank=True)

    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.QUEUED, db_index=True
    )
    reason = models.CharField(_("reason"), max_length=255, blank=True)
    sms_message = models.ForeignKey(
        "sms.SmsMessage",
        related_name="payment_reminders",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        verbose_name = _("payment reminder")
        verbose_name_plural = _("payment reminders")
        ordering = ["-created_at"]
        constraints = [
            # One per offset; manual sends (null offset) are unconstrained.
            models.UniqueConstraint(
                fields=["installment", "offset_days"],
                condition=models.Q(offset_days__isnull=False),
                name="one_reminder_per_installment_offset",
            ),
        ]
        indexes = [models.Index(fields=["status", "due_on"], name="crm_reminder_status_due")]

    def __str__(self) -> str:
        at = "manual" if self.offset_days is None else f"{self.offset_days:+d}"
        return f"{self.installment_id} @ {at} [{self.status}]"


class LedgerEntryKind(models.TextChoices):
    """What a row is, and therefore which way it moves the balance.

    The sign convention, enforced by ``ledger_sign_matches_kind``: **positive
    means the client owes more.** A charge is money billed, a payment is money
    received, and the balance is the sum of the column.
    """

    CHARGE = "charge", _("Charge")
    PAYMENT = "payment", _("Payment")
    REFUND = "refund", _("Refund")
    CREDIT = "credit", _("Credit")
    WRITE_OFF = "write_off", _("Write-off")
    REVERSAL = "reversal", _("Reversal")


#: Kinds that increase what the client owes.
DEBIT_KINDS = frozenset({LedgerEntryKind.CHARGE, LedgerEntryKind.REFUND})
#: Kinds that decrease it.
CREDIT_KINDS = frozenset(
    {LedgerEntryKind.PAYMENT, LedgerEntryKind.CREDIT, LedgerEntryKind.WRITE_OFF}
)


class PaymentMethod(models.TextChoices):
    CASH = "cash", _("Cash")
    BANK_TRANSFER = "bank_transfer", _("Bank transfer")
    CARD = "card", _("Card")
    OTHER = "other", _("Other")


class LedgerImmutable(Exception):
    """Raised when something tries to rewrite history."""


class LedgerEntryQuerySet(AppendOnlyQuerySet):
    def for_client(self, client):
        return self.filter(client=client)

    def in_currency(self, currency):
        return self.filter(currency=str(currency).upper())

    def balance(self) -> int:
        """Minor units, of whatever this queryset was already narrowed to.

        Callers narrow by currency first. Summing across currencies would be
        arithmetic on two different things, so nothing here does it for them.
        """
        return self.aggregate(total=models.Sum("amount"))["total"] or 0


class LedgerEntry(AppendOnlyModel, BaseModel):
    """One movement of money on one client's account. Append-only.

    Rows are never edited and never deleted — :meth:`save` refuses the second
    write, and there is no endpoint that offers one. A mistake is corrected by
    posting a reversal, so the history says what happened *and* what was done
    about it. That is the difference between a ledger and a spreadsheet.
    """

    immutable_error = LedgerImmutable

    client = models.ForeignKey(Client, related_name="ledger_entries", on_delete=models.CASCADE)
    currency = models.CharField(max_length=3, choices=Currency.choices, default=Currency.UZS)
    kind = models.CharField(max_length=16, choices=LedgerEntryKind.choices)

    #: Signed minor units. Positive: the client owes more. Never zero.
    amount = models.BigIntegerField(help_text="Signed minor units; positive means owed.")

    # The date the money moved, which is not the date somebody typed it in. A
    # transfer that lands on Friday and is entered on Monday belongs to Friday.
    occurred_on = models.DateField(db_index=True)

    description = models.CharField(max_length=255, blank=True)
    method = models.CharField(max_length=16, choices=PaymentMethod.choices, blank=True)
    reference = models.CharField(
        max_length=64, blank=True, help_text="Bank reference, receipt number, contract line."
    )

    # What this settles, when it settles something scheduled.
    installment = models.ForeignKey(
        ScheduledPayment,
        related_name="entries",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    # A reversal points at the row it undoes. OneToOne, so an entry cannot be
    # reversed twice and then reversed again by somebody refreshing the page.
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
        related_name="ledger_entries_created",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    objects = LedgerEntryQuerySet.as_manager()

    class Meta:
        verbose_name = _("ledger entry")
        verbose_name_plural = _("ledger entries")
        ordering = ["-occurred_on", "-created_at"]
        constraints = [
            # The sign convention, in the database rather than in a docstring
            # somebody will one day not read. A payment that increases a debt
            # is not a payment, and no amount of application code can make it
            # one, so the row is simply not storable.
            models.CheckConstraint(
                condition=(
                    models.Q(kind__in=["charge", "refund"], amount__gt=0)
                    | models.Q(kind__in=["payment", "credit", "write_off"], amount__lt=0)
                    | models.Q(kind="reversal")
                ),
                name="ledger_sign_matches_kind",
            ),
            models.CheckConstraint(condition=~models.Q(amount=0), name="ledger_amount_not_zero"),
            # A reversal reverses something; nothing else does.
            models.CheckConstraint(
                condition=(
                    models.Q(kind="reversal", reverses__isnull=False)
                    | (~models.Q(kind="reversal") & models.Q(reverses__isnull=True))
                ),
                name="ledger_reversal_has_a_target",
            ),
        ]
        indexes = [
            # The balance query, covered: one client, one currency, summed.
            models.Index(fields=["client", "currency", "occurred_on"], name="crm_ledger_balance"),
            models.Index(fields=["client", "kind"], name="crm_ledger_kind"),
        ]

    def __str__(self) -> str:
        return f"{self.occurred_on} {self.get_kind_display()} {self.display_amount}"

    def save(self, *args, **kwargs):
        """Append only.

        Loud on purpose. Everything that reads a balance trusts that a row,
        once written, still says what it said — and every report, statement and
        reconciliation downstream is built on that.
        """
        if not self._state.adding:
            raise LedgerImmutable(
                "Ledger entries are append-only. Post a reversal instead of editing one."
            )
        return super().save(*args, **kwargs)

    @property
    def team(self):
        """See :attr:`ClientContact.team`."""
        return self.client.team

    @property
    def display_amount(self) -> str:
        return format_minor(self.amount, self.currency)

    @property
    def is_reversed(self) -> bool:
        return hasattr(self, "reversal")

    @property
    def banked_entry(self):
        """The cashbox row holding this payment now, or ``None``.

        A payment may have been banked, reversed out of a wrong box and banked
        again, so there can be several rows; only the one not reversed holds
        the money. Walks ``cashbox_entries`` rather than querying, so a list
        that prefetched them with their reversals pays nothing per row.
        """
        for row in self.cashbox_entries.all():
            if not row.is_reversed:
                return row
        return None


# See the note in apps/billing/models.py: module-level names so the generated
# client enums for these choice sets can be pinned in ENUM_NAME_OVERRIDES.
ClientKindChoices = ClientKind
ClientStatusChoices = ClientStatus
ClientSourceChoices = ClientSource
NoteKindChoices = NoteKind
CurrencyChoices = Currency
LedgerEntryKindChoices = LedgerEntryKind
PaymentMethodChoices = PaymentMethod
PaymentReminderStatus = PaymentReminder.Status
