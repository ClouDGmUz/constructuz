"""Billing: what a team bought, what it owes, and what was paid.

The shape of the domain:

``Plan``
    A price list. The licence price covers ``included_seats`` people; every
    seat beyond that costs ``seat_price`` per period.

``Subscription``
    One per team, holding the *entitlement*: a status, a seat quota, and a
    period it is paid up to. Nothing else in the codebase decides whether a
    team may use the product — :meth:`Subscription.is_usable` does.

``Invoice`` / ``InvoiceLine``
    What a team was asked to pay, and — importantly — what paying it *does*.
    The effect is recorded on the invoice up front (``seats_delta``,
    ``extends_to``), so applying a payment is a deterministic replay rather
    than a re-derivation from whatever the plan happens to say later.

``Payment``
    One attempt at settling one invoice through one gateway.

``WebhookEvent``
    Every gateway callback, stored before it is acted on. ``(gateway,
    event_id)`` is unique, which is what makes redelivery a no-op.

Money is an integer count of minor units throughout — see :mod:`.money`.
"""

from __future__ import annotations

import calendar
from datetime import datetime, timedelta

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.core.models import BaseModel

from .money import Money, format_minor


def add_months(moment: datetime, months: int) -> datetime:
    """Advance by whole months, clamping to the end of a short month.

    31 Jan + 1 month is 28/29 Feb, not 3 March: a subscription renewed on the
    31st must not drift forward a few days every year.
    """
    year = moment.year + (moment.month - 1 + months) // 12
    month = (moment.month - 1 + months) % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def default_due_at() -> datetime:
    return timezone.now() + timedelta(days=settings.BILLING_INVOICE_DUE_DAYS)


class Plan(BaseModel):
    """A price list. Seeded by ``manage.py billing_seed_plans`` or the admin."""

    class Period(models.TextChoices):
        MONTHLY = "monthly", _("Monthly")
        YEARLY = "yearly", _("Yearly")
        LIFETIME = "lifetime", _("Lifetime")

    code = models.SlugField(_("code"), max_length=40, unique=True)
    name = models.CharField(_("name"), max_length=120)
    description = models.TextField(_("description"), blank=True)

    currency = models.CharField(_("currency"), max_length=3, default="UZS")
    # Minor units throughout. See apps.billing.money.
    price = models.BigIntegerField(
        _("licence price"),
        default=0,
        validators=[MinValueValidator(0)],
        help_text=_("Minor units. Covers `included_seats` people."),
    )
    seat_price = models.BigIntegerField(
        _("price per extra seat"),
        default=0,
        validators=[MinValueValidator(0)],
        help_text=_("Minor units, per seat, per period."),
    )
    included_seats = models.PositiveIntegerField(
        _("included seats"),
        default=1,
        help_text=_("Seats the licence price covers; the leader is one of them."),
    )
    max_seats = models.PositiveIntegerField(
        _("maximum seats"), null=True, blank=True, help_text=_("Blank means no ceiling.")
    )

    period = models.CharField(max_length=10, choices=Period.choices, default=Period.MONTHLY)
    trial_days = models.PositiveIntegerField(_("trial days"), default=0)

    is_active = models.BooleanField(_("active"), default=True)
    is_default = models.BooleanField(
        _("default"),
        default=False,
        help_text=_("Given to a team that has never subscribed."),
    )
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = _("plan")
        verbose_name_plural = _("plans")
        ordering = ["sort_order", "price"]
        constraints = [
            # At most one default, so "the plan a new team gets" is never a
            # coin flip between two rows.
            models.UniqueConstraint(
                fields=["is_default"],
                condition=models.Q(is_default=True),
                name="one_default_plan",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({format_minor(self.price, self.currency)})"

    @property
    def is_lifetime(self) -> bool:
        return self.period == self.Period.LIFETIME

    def price_money(self) -> Money:
        return Money(self.price, self.currency)

    def seat_money(self) -> Money:
        return Money(self.seat_price, self.currency)

    def extra_seats(self, seats: int) -> int:
        """Seats charged for, beyond the ones the licence already covers."""
        return max(0, int(seats) - self.included_seats)

    def total_for(self, seats: int) -> Money:
        """Licence + billable seats, for one period."""
        return self.price_money() + self.seat_money() * self.extra_seats(seats)

    def period_end(self, start: datetime) -> datetime | None:
        """When a period beginning at ``start`` runs out. None for lifetime."""
        if self.period == self.Period.MONTHLY:
            return add_months(start, 1)
        if self.period == self.Period.YEARLY:
            return add_months(start, 12)
        return None


class Subscription(BaseModel):
    """One team's entitlement. The single source of truth for the paywall."""

    class Status(models.TextChoices):
        INCOMPLETE = "incomplete", _("Awaiting first payment")
        TRIALING = "trialing", _("Trialing")
        ACTIVE = "active", _("Active")
        PAST_DUE = "past_due", _("Past due")
        CANCELED = "canceled", _("Canceled")
        EXPIRED = "expired", _("Expired")

    #: Statuses that let a team through the paywall.
    USABLE = frozenset({Status.TRIALING, Status.ACTIVE})

    team = models.OneToOneField(
        "teams.Team", related_name="subscription", on_delete=models.CASCADE
    )
    plan = models.ForeignKey(Plan, related_name="subscriptions", on_delete=models.PROTECT)

    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.INCOMPLETE, db_index=True
    )
    seats = models.PositiveIntegerField(
        _("paid seats"),
        default=1,
        help_text=_("Seat quota, including the ones the licence covers."),
    )

    current_period_start = models.DateTimeField(null=True, blank=True)
    current_period_end = models.DateTimeField(null=True, blank=True, db_index=True)
    trial_end = models.DateTimeField(null=True, blank=True)

    cancel_at_period_end = models.BooleanField(default=False)
    canceled_at = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="subscriptions_created",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        verbose_name = _("subscription")
        verbose_name_plural = _("subscriptions")
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "current_period_end"])]

    def __str__(self) -> str:
        return f"{self.team} - {self.plan.code} ({self.status})"

    # --- entitlement -------------------------------------------------------

    @property
    def effective_end(self) -> datetime | None:
        """Whichever of trial or paid period the team is currently riding on."""
        if self.status == self.Status.TRIALING:
            return self.trial_end
        return self.current_period_end

    @property
    def is_expired(self) -> bool:
        """Past its paid-up date. A lifetime subscription never is."""
        end = self.effective_end
        return end is not None and timezone.now() >= end

    @property
    def grace_end(self) -> datetime | None:
        """How long a lapsed subscription keeps working after its period ends.

        A payment that clears a day late should not lock a crew out of a job
        site, so ``past_due`` still passes the paywall until this moment.
        """
        if self.current_period_end is None:
            return None
        return self.current_period_end + timedelta(days=settings.BILLING_GRACE_DAYS)

    @property
    def is_usable(self) -> bool:
        """Whether this team may use the product right now."""
        if self.status == self.Status.PAST_DUE:
            end = self.grace_end
            return end is None or timezone.now() < end
        return self.status in self.USABLE and not self.is_expired

    @property
    def days_remaining(self) -> int | None:
        end = self.effective_end
        if end is None:
            return None
        return max(0, (end - timezone.now()).days)

    # --- seats -------------------------------------------------------------

    @property
    def seats_used(self) -> int:
        """Seats taken, counting invites that have not been accepted yet.

        A list view annotates ``seats_used_count`` and this returns that
        instead, because two queries per row is fine for one team's own page
        and ruinous for an operator listing every subscription there is.

        A pending invite reserves a seat. Without that, a leader could invite a
        hundred phone numbers against a five-seat licence and watch them all
        land the moment their owners signed in — the quota would only bite
        after the fact, on people who had already been told they were on the
        team.
        """
        annotated = getattr(self, "seats_used_count", None)
        if annotated is not None:
            return annotated

        # Imported here, not at module scope: billing refers to teams only by
        # the string in its foreign key, which is what keeps the two apps
        # loadable in either order.
        from apps.teams.models import Invite

        team = self.team
        pending = team.invites.filter(status=Invite.Status.PENDING).count()
        return team.memberships.count() + pending

    @property
    def seats_available(self) -> int:
        return max(0, self.seats - self.seats_used)

    def renewal_total(self) -> Money:
        return self.plan.total_for(self.seats)


class Invoice(BaseModel):
    """A bill, and the entitlement change that paying it buys.

    ``seats_delta`` and ``period_months`` are written when the invoice is
    raised. Payment applies exactly those, so a callback that arrives after the
    plan's prices changed still grants what the customer actually paid for.

    The grant is a *duration*, not an end date. A bank transfer that clears
    three days late then still buys a whole month, measured from when the money
    arrived, instead of a month that has already partly elapsed.
    """

    class Kind(models.TextChoices):
        SUBSCRIPTION = "subscription", _("New subscription")
        RENEWAL = "renewal", _("Renewal")
        SEATS = "seats", _("Additional seats")
        MANUAL = "manual", _("Manual charge")

    class Status(models.TextChoices):
        OPEN = "open", _("Awaiting payment")
        PAID = "paid", _("Paid")
        VOID = "void", _("Void")
        UNCOLLECTIBLE = "uncollectible", _("Uncollectible")

    number = models.CharField(_("number"), max_length=32, unique=True)
    subscription = models.ForeignKey(
        Subscription, related_name="invoices", on_delete=models.CASCADE
    )
    #: The plan this invoice was priced from. Kept so a plan change only takes
    #: effect once it has been paid for, and so an old invoice still reads
    #: correctly after the price list moves on.
    plan = models.ForeignKey(
        Plan, related_name="invoices", null=True, blank=True, on_delete=models.PROTECT
    )
    kind = models.CharField(max_length=14, choices=Kind.choices)
    status = models.CharField(
        max_length=14, choices=Status.choices, default=Status.OPEN, db_index=True
    )

    currency = models.CharField(max_length=3, default="UZS")
    total = models.BigIntegerField(default=0, validators=[MinValueValidator(0)])

    # --- what paying this invoice grants ---
    seats_delta = models.IntegerField(
        default=0, help_text=_("Seats added to the quota when this is paid.")
    )
    period_months = models.PositiveIntegerField(
        default=0,
        help_text=_("Months of access granted on payment. 0 leaves the period alone."),
    )
    grants_lifetime = models.BooleanField(
        default=False, help_text=_("Payment removes the expiry date entirely.")
    )

    due_at = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    #: Set once the entitlement change has been applied. This, not the caller's
    #: care, is what stops a duplicated callback granting seats twice.
    applied_at = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="invoices_created",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        verbose_name = _("invoice")
        verbose_name_plural = _("invoices")
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["subscription", "status"])]

    def __str__(self) -> str:
        return f"{self.number} ({format_minor(self.total, self.currency)}, {self.status})"

    @property
    def team(self):
        return self.subscription.team

    @property
    def is_open(self) -> bool:
        return self.status == self.Status.OPEN

    @property
    def is_overdue(self) -> bool:
        return self.is_open and self.due_at is not None and timezone.now() >= self.due_at

    def total_money(self) -> Money:
        return Money(self.total, self.currency)

    @property
    def amount_paid(self) -> int:
        """Minor units actually settled against this invoice."""
        return (
            self.payments.filter(status=Payment.Status.PAID).aggregate(
                total=models.Sum("amount")
            )["total"]
            or 0
        )


class InvoiceLine(models.Model):
    """One priced row.

    Kept for the customer's benefit, not for arithmetic: ``Invoice.total`` is
    authoritative and is written in the same transaction as these.
    """

    class Kind(models.TextChoices):
        LICENCE = "licence", _("Licence")
        SEAT = "seat", _("Seat")

    invoice = models.ForeignKey(Invoice, related_name="lines", on_delete=models.CASCADE)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    description = models.CharField(max_length=200)
    quantity = models.PositiveIntegerField(default=1)
    unit_amount = models.BigIntegerField(default=0)
    amount = models.BigIntegerField(default=0)

    class Meta:
        verbose_name = _("invoice line")
        verbose_name_plural = _("invoice lines")
        ordering = ["kind", "description"]

    def __str__(self) -> str:
        return f"{self.description} x{self.quantity}"


class Payment(BaseModel):
    """One settlement attempt against one invoice, through one gateway."""

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        PAID = "paid", _("Paid")
        FAILED = "failed", _("Failed")
        CANCELED = "canceled", _("Canceled")
        REFUNDED = "refunded", _("Refunded")

    invoice = models.ForeignKey(Invoice, related_name="payments", on_delete=models.CASCADE)
    gateway = models.CharField(max_length=32, db_index=True)
    #: The gateway's own identifier. Unique per gateway, so a retried callback
    #: updates the row it created rather than adding a second one.
    external_id = models.CharField(max_length=128, blank=True)

    amount = models.BigIntegerField(default=0)
    currency = models.CharField(max_length=3, default="UZS")
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True
    )

    paid_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True)
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = _("payment")
        verbose_name_plural = _("payments")
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["gateway", "external_id"],
                condition=~models.Q(external_id=""),
                name="one_payment_per_gateway_ref",
            ),
        ]
        indexes = [models.Index(fields=["invoice", "status"])]

    def __str__(self) -> str:
        return f"{self.gateway}:{self.external_id or self.pk} ({self.status})"


class WebhookEvent(BaseModel):
    """A gateway callback, stored on arrival.

    Written before anything is acted on, so a payload that crashes the handler
    is still on disk to replay. ``(gateway, event_id)`` is unique: that is what
    makes redelivery safe, rather than the handler's own care.
    """

    class Status(models.TextChoices):
        RECEIVED = "received", _("Received")
        PROCESSED = "processed", _("Processed")
        IGNORED = "ignored", _("Ignored")
        FAILED = "failed", _("Failed")

    gateway = models.CharField(max_length=32, db_index=True)
    event_id = models.CharField(max_length=128)
    event_type = models.CharField(max_length=64, blank=True)

    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.RECEIVED, db_index=True
    )
    payload = models.JSONField(default=dict, blank=True)
    payment = models.ForeignKey(
        Payment, related_name="events", null=True, blank=True, on_delete=models.SET_NULL
    )
    error = models.TextField(blank=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("webhook event")
        verbose_name_plural = _("webhook events")
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["gateway", "event_id"], name="one_event_per_gateway"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.gateway}/{self.event_type}:{self.event_id}"

    def mark(self, status: str, *, error: str = "") -> None:
        self.status = status
        self.error = error[:2000]
        self.processed_at = timezone.now()
        self.save(update_fields=["status", "error", "processed_at"])

# --- choice-set aliases ----------------------------------------------------
#
# drf-spectacular's `ENUM_NAME_OVERRIDES` resolves a dotted path only as far as
# `module.attribute.choices`; it cannot walk into a class nested inside a model.
# These aliases give each set a module-level name so the generated client enums
# can be pinned. They are the same objects, not copies.

SubscriptionStatus = Subscription.Status
InvoiceStatus = Invoice.Status
InvoiceKind = Invoice.Kind
InvoiceLineKind = InvoiceLine.Kind
PaymentStatus = Payment.Status
WebhookEventStatus = WebhookEvent.Status
BillingPeriod = Plan.Period
