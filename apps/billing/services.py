"""Billing operations.

Two rules hold everywhere in this module:

*Entitlement changes only ever happen in :func:`apply_invoice`.* Nothing else
moves a seat quota or a period end. Subscribing, buying seats and renewing all
do the same thing — raise an invoice that records what payment will grant — and
then wait. A team that has not paid is indistinguishable from a team that never
asked.

*Every write that touches an entitlement takes a row lock first.* Gateways
retry, and they retry concurrently; two deliveries of one payment arriving at
the same instant must not both grant seats. The unique constraints in
:mod:`.models` are the backstop, and these locks are what turn a race into a
wait instead of an ``IntegrityError``.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from .gateways import EventKind, GatewayEvent, get_gateway
from .models import (
    Invoice,
    InvoiceLine,
    Payment,
    Plan,
    Subscription,
    WebhookEvent,
    add_months,
    default_due_at,
)
from .money import Money

logger = logging.getLogger(__name__)

INVOICE_NUMBER_ATTEMPTS = 5


class BillingError(Exception):
    """A billing operation was refused; ``code`` is machine-readable."""

    code = "billing_error"
    #: HTTP status a view should answer with. 402 means "pay and retry",
    #: which is a different instruction to the client than a plain 400.
    http_status = 400

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        if code:
            self.code = code


class PaymentRequired(BillingError):
    """The team may not do this until it pays."""

    code = "payment_required"
    http_status = 402


class SubscriptionRequired(PaymentRequired):
    code = "subscription_required"


class SeatLimitReached(PaymentRequired):
    code = "seat_limit_reached"


# --- reading ---------------------------------------------------------------


def subscription_for(team) -> Subscription | None:
    """The team's subscription, or None. Never raises on a team without one."""
    return Subscription.objects.filter(team=team).select_related("plan").first()


def default_plan() -> Plan | None:
    return Plan.objects.filter(is_default=True, is_active=True).first()


def entitlement(team) -> dict:
    """A compact answer to "may this team use the product, and for how long?".

    Shaped for a client that wants to draw a paywall without fetching the whole
    subscription: it is cheap, and it is the same computation the server
    enforces with, so the two cannot disagree.
    """
    if settings.BILLING_SOURCE == "hub":
        return _hub_entitlement(team)

    subscription = subscription_for(team)
    if subscription is None:
        return {
            "source": "local",
            "account_id": None,
            "active": not settings.BILLING_ENFORCED,
            "enforced": settings.BILLING_ENFORCED,
            "status": "none",
            "reason": "no_subscription",
            "plan": None,
            "seats": 0,
            "seats_used": team.memberships.count(),
            "seats_available": 0,
            "expires_at": None,
            "days_remaining": None,
        }

    usable = subscription.is_usable
    return {
        "source": "local",
        "account_id": None,
        "active": usable or not settings.BILLING_ENFORCED,
        "enforced": settings.BILLING_ENFORCED,
        "status": subscription.status,
        "reason": "" if usable else _lapse_reason(subscription),
        "plan": subscription.plan.code,
        "seats": subscription.seats,
        "seats_used": subscription.seats_used,
        "seats_available": subscription.seats_available,
        "expires_at": subscription.effective_end,
        "days_remaining": subscription.days_remaining,
    }


# --- the vendor hub as the source (BILLING_SOURCE = "hub") ------------------
#
# Imported inside the functions: apps.vendor depends on teams and billing, and
# billing must stay importable without it while local billing is still the
# default.


def _hub_entitlement(team) -> dict:
    from apps.vendor.services import hub_state, seats_used

    state = hub_state(team)
    used = seats_used(team)
    limit = state["seat_limit"]
    end = state["ends_at"]
    return {
        "source": "hub",
        "account_id": state["account_id"],
        "active": state["usable"] or not settings.BILLING_ENFORCED,
        "enforced": settings.BILLING_ENFORCED,
        "status": state["state"],
        "reason": "" if state["usable"] else state["state"],
        "plan": state["plan"],
        "seats": limit,
        "seats_used": used,
        "seats_available": None if limit is None else max(0, limit - used),
        "expires_at": end,
        "days_remaining": None if end is None else max(0, (end - timezone.now()).days),
    }


def _assert_hub_active(team) -> None:
    from apps.vendor.services import hub_state

    state = hub_state(team)
    if state["usable"]:
        return
    if state["state"] == "suspended":
        raise PaymentRequired("This team has been suspended. Contact support.", code="suspended")
    payment_id = f" Pay to {state['account_id']}." if state["account_id"] else ""
    raise PaymentRequired(f"This team's licence has expired.{payment_id}", code="expired")


def _assert_hub_seat(team, additional: int) -> None:
    from apps.vendor.services import hub_state, seats_used

    limit = hub_state(team)["seat_limit"]
    if limit is None:
        return
    used = seats_used(team)
    if limit - used < additional:
        raise SeatLimitReached(
            f"This team's plan covers {limit} seat(s) and is using {used}. "
            "Move to a larger plan to add someone.",
        )


def _shadow(team, local_usable: bool) -> None:
    from apps.vendor.services import shadow_compare

    shadow_compare(team, local_usable)


def _lapse_reason(subscription: Subscription) -> str:
    if subscription.status == Subscription.Status.INCOMPLETE:
        return "awaiting_first_payment"
    if subscription.status == Subscription.Status.CANCELED:
        return "canceled"
    return "expired"


# --- the paywall -----------------------------------------------------------


def assert_team_active(team) -> None:
    """Refuse unless the team's subscription is currently usable.

    The single choke point for the paywall: the DRF permission, the seat check
    and any future feature gate all come through here, so "is this team paid
    up" is answered in exactly one place.
    """
    if not settings.BILLING_ENFORCED:
        return
    if settings.BILLING_SOURCE == "hub":
        _assert_hub_active(team)
        return

    subscription = subscription_for(team)
    _shadow(team, subscription is not None and subscription.is_usable)
    if subscription is None:
        raise SubscriptionRequired(
            "This team has no subscription. The team leader must buy a licence first."
        )
    if not subscription.is_usable:
        raise PaymentRequired(
            f"This team's subscription is {subscription.get_status_display().lower()}. "
            "The team leader must settle it before the team can continue.",
            code=_lapse_reason(subscription) or "payment_required",
        )


def assert_seat_available(team, *, additional: int = 1) -> None:
    """Refuse unless the team has ``additional`` seats left in its quota.

    Called before anyone is added to a team — including invites accepted years
    later — so the seat count on the subscription is always the truth about how
    many people the team paid for.
    """
    if not settings.BILLING_ENFORCED:
        return

    assert_team_active(team)
    if settings.BILLING_SOURCE == "hub":
        _assert_hub_seat(team, additional)
        return
    subscription = subscription_for(team)
    if subscription is None:  # pragma: no cover - assert_team_active raised
        return

    if subscription.seats_available < additional:
        raise SeatLimitReached(
            f"This team has paid for {subscription.seats} seat(s) and is using "
            f"{subscription.seats_used}. Buy more seats to add someone.",
        )


def has_seat_available(team, *, additional: int = 1) -> bool:
    """Non-raising form, for callers that must not fail (invite acceptance)."""
    try:
        assert_seat_available(team, additional=additional)
    except PaymentRequired:
        return False
    return True


# --- provisioning ----------------------------------------------------------


@transaction.atomic
def provision_for_new_team(team, *, actor=None) -> Subscription | None:
    """Give a brand new team its trial, if a default plan is configured.

    No default plan means no subscription, which — with ``BILLING_ENFORCED`` on
    — means the team is walled until its leader buys a licence. That is the
    correct failure: a deployment that forgets to seed its price list gives
    nothing away.
    """
    plan = default_plan()
    if plan is None:
        return None
    if Subscription.objects.filter(team=team).exists():
        return None

    now = timezone.now()
    trialing = plan.trial_days > 0
    return Subscription.objects.create(
        team=team,
        plan=plan,
        created_by=actor,
        seats=plan.included_seats,
        status=Subscription.Status.TRIALING if trialing else Subscription.Status.INCOMPLETE,
        trial_end=now + timedelta(days=plan.trial_days) if trialing else None,
    )


# --- raising invoices ------------------------------------------------------


@transaction.atomic
def subscribe(*, team, plan: Plan, seats: int | None = None, actor=None) -> Invoice:
    """Buy (or switch to) a licence. Returns the invoice that must be paid.

    Nothing is granted here. The subscription only becomes usable once this
    invoice is paid, which is what makes the payment callback — and not this
    endpoint — the thing that opens the gate.
    """
    if not plan.is_active:
        raise BillingError("That plan is no longer on sale.", code="plan_inactive")

    subscription = _locked_subscription(team, plan=plan, actor=actor)

    if subscription.status == Subscription.Status.ACTIVE:
        raise BillingError(
            "This team already has an active licence. Renew it, or buy seats, "
            "instead of subscribing again.",
            code="already_subscribed",
        )

    members = subscription.seats_used
    requested = int(seats) if seats is not None else max(plan.included_seats, members)
    _validate_seats(plan, requested, minimum=max(plan.included_seats, members))

    # A second unpaid licence invoice would grant its seats on top of the
    # first. Only one may be outstanding at a time.
    _void_open(subscription, kinds=[Invoice.Kind.SUBSCRIPTION, Invoice.Kind.RENEWAL])

    extra = plan.extra_seats(requested)
    lines = [_licence_line(plan)]
    if extra:
        lines.append(_seat_line(plan, extra))

    return _create_invoice(
        subscription=subscription,
        plan=plan,
        kind=Invoice.Kind.SUBSCRIPTION,
        lines=lines,
        seats_delta=requested - subscription.seats,
        plan_period=plan,
        actor=actor,
    )


@transaction.atomic
def purchase_seats(*, team, additional: int, actor=None) -> Invoice:
    """Buy room for ``additional`` more people.

    Seats are prepaid quota: the charge is a whole period's seat price, and the
    seats stay bought until the subscription lapses. There is no proration —
    that is a deliberate trade for being able to settle through providers that
    only understand a single fixed-amount charge.
    """
    additional = int(additional)
    if additional < 1:
        raise BillingError("Buy at least one seat.", code="invalid_seats")

    subscription = _locked_subscription(team)
    if subscription is None or subscription.status == Subscription.Status.INCOMPLETE:
        raise SubscriptionRequired("Buy a licence before buying seats.")

    plan = subscription.plan
    if plan.seat_price == 0:
        raise BillingError(
            f"The {plan.name} plan does not sell extra seats.", code="seats_not_sold"
        )

    target = subscription.seats + additional
    _validate_seats(plan, target, minimum=target)

    return _create_invoice(
        subscription=subscription,
        plan=plan,
        kind=Invoice.Kind.SEATS,
        lines=[_seat_line(plan, additional)],
        seats_delta=additional,
        plan_period=None,  # seats alone never move the period
        actor=actor,
    )


@transaction.atomic
def renew(*, team, actor=None) -> Invoice:
    """Raise the invoice for the next period at the current seat count."""
    subscription = _locked_subscription(team)
    if subscription is None or subscription.status == Subscription.Status.INCOMPLETE:
        raise SubscriptionRequired("There is nothing to renew yet.")

    plan = subscription.plan
    if plan.is_lifetime:
        raise BillingError("A lifetime licence never needs renewing.", code="not_renewable")

    _void_open(subscription, kinds=[Invoice.Kind.RENEWAL])

    lines = [_licence_line(plan)]
    extra = plan.extra_seats(subscription.seats)
    if extra:
        lines.append(_seat_line(plan, extra))

    return _create_invoice(
        subscription=subscription,
        plan=plan,
        kind=Invoice.Kind.RENEWAL,
        lines=lines,
        seats_delta=0,
        plan_period=plan,
        actor=actor,
    )


@transaction.atomic
def cancel(*, team, at_period_end: bool = True) -> Subscription:
    """Stop billing. By default the team keeps what it already paid for."""
    subscription = _locked_subscription(team)
    if subscription is None:
        raise BillingError("This team has no subscription.", code="no_subscription")
    if subscription.status == Subscription.Status.CANCELED:
        raise BillingError("Already canceled.", code="already_canceled")

    subscription.canceled_at = timezone.now()
    if at_period_end:
        subscription.cancel_at_period_end = True
        fields = ["canceled_at", "cancel_at_period_end"]
    else:
        subscription.status = Subscription.Status.CANCELED
        subscription.cancel_at_period_end = False
        fields = ["canceled_at", "cancel_at_period_end", "status"]
    subscription.save(update_fields=fields)

    _void_open(subscription, kinds=[Invoice.Kind.RENEWAL, Invoice.Kind.SEATS])
    return subscription


@transaction.atomic
def resume(*, team) -> Subscription:
    """Undo a cancellation that has not taken effect yet."""
    subscription = _locked_subscription(team)
    if subscription is None:
        raise BillingError("This team has no subscription.", code="no_subscription")
    if not subscription.cancel_at_period_end:
        raise BillingError("This subscription is not scheduled to stop.", code="not_canceling")

    subscription.cancel_at_period_end = False
    subscription.canceled_at = None
    subscription.save(update_fields=["cancel_at_period_end", "canceled_at"])
    return subscription


@transaction.atomic
def void_invoice(*, invoice: Invoice) -> Invoice:
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.status == Invoice.Status.PAID:
        raise BillingError("A paid invoice cannot be voided.", code="already_paid")
    if invoice.status != Invoice.Status.OPEN:
        return invoice
    invoice.status = Invoice.Status.VOID
    invoice.voided_at = timezone.now()
    invoice.save(update_fields=["status", "voided_at"])
    return invoice


def checkout_for(*, invoice: Invoice, gateway: str = "", return_url: str = ""):
    """Ask a gateway how this invoice should be paid."""
    if not invoice.is_open:
        raise BillingError(
            f"Invoice {invoice.number} is {invoice.status}, not awaiting payment.",
            code="invoice_not_open",
        )
    return get_gateway(gateway or settings.BILLING_DEFAULT_GATEWAY).create_checkout(
        invoice, return_url=return_url
    )


# --- settling --------------------------------------------------------------


@transaction.atomic
def apply_invoice(invoice: Invoice) -> Subscription:
    """Grant what a paid invoice bought. Safe to call more than once.

    ``applied_at`` is the guard. Two callbacks for one payment, a replayed
    webhook and an admin clicking "mark paid" after the gateway already did all
    land here, and only the first one moves anything.
    """
    # ``of=("self",)`` locks the invoice row and not the plan joined beside it.
    # Invoice.plan is nullable, so select_related() makes it a LEFT OUTER JOIN,
    # and Postgres refuses FOR UPDATE on the nullable side of one. SQLite emits
    # no FOR UPDATE at all and so agrees with anything, which is how this got
    # as far as it did — the CI Postgres pass is what found it.
    invoice = (
        Invoice.objects.select_for_update(of=("self",)).select_related("plan").get(pk=invoice.pk)
    )
    subscription = (
        Subscription.objects.select_for_update()
        .select_related("plan")
        .get(pk=invoice.subscription_id)
    )

    if invoice.applied_at is not None:
        return subscription

    now = timezone.now()
    fields = ["status"]

    if invoice.plan_id and invoice.plan_id != subscription.plan_id:
        subscription.plan = invoice.plan
        fields.append("plan")

    if invoice.seats_delta:
        subscription.seats = max(0, subscription.seats + invoice.seats_delta)
        fields.append("seats")

    if invoice.grants_lifetime:
        subscription.current_period_start = subscription.current_period_start or now
        subscription.current_period_end = None
        fields += ["current_period_start", "current_period_end"]
    elif invoice.period_months:
        # Measure from whichever is later: now, or the end of a period the team
        # has already paid for. Renewing early therefore adds time rather than
        # throwing the remainder away.
        anchor = subscription.current_period_end
        if anchor is None or anchor < now:
            anchor = now
            subscription.current_period_start = now
            fields.append("current_period_start")
        subscription.current_period_end = add_months(anchor, invoice.period_months)
        fields.append("current_period_end")

    if invoice.period_months or invoice.grants_lifetime:
        subscription.status = Subscription.Status.ACTIVE
        subscription.trial_end = None
        fields.append("trial_end")
    elif subscription.status in {
        Subscription.Status.INCOMPLETE,
        Subscription.Status.PAST_DUE,
    }:
        # A seats-only invoice does not buy time, so it can only revive a
        # subscription that still has period left on it.
        if subscription.current_period_end and subscription.current_period_end > now:
            subscription.status = Subscription.Status.ACTIVE

    subscription.save(update_fields=sorted(set(fields)))

    invoice.applied_at = now
    invoice.save(update_fields=["applied_at"])
    return subscription


@transaction.atomic
def mark_invoice_paid(
    *,
    invoice: Invoice,
    gateway: str,
    external_id: str = "",
    amount: int | None = None,
    payload: dict | None = None,
) -> Payment:
    """Record settlement and grant the entitlement.

    Used by the webhook and by the admin's "mark as paid" action, so an invoice
    settled by hand goes through exactly the same path — and the same
    idempotency — as one settled by a gateway.
    """
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    now = timezone.now()

    payment = _upsert_payment(
        invoice=invoice,
        gateway=gateway,
        external_id=external_id,
        amount=invoice.total if amount is None else int(amount),
        status=Payment.Status.PAID,
        payload=payload or {},
        paid_at=now,
    )

    if invoice.status != Invoice.Status.PAID:
        invoice.status = Invoice.Status.PAID
        invoice.paid_at = now
        invoice.save(update_fields=["status", "paid_at"])

    apply_invoice(invoice)
    return payment


# --- webhooks --------------------------------------------------------------


def handle_event(*, gateway: str, event: GatewayEvent) -> str:
    """Process one authenticated callback. Returns a short outcome word.

    Deliberately *not* wrapped in a single transaction. The event row and its
    outcome are the audit trail, and a refused callback is exactly the one
    worth having a record of — rolling the whole call back would erase the
    evidence along with the failure. Only the part that moves money runs
    atomically.
    """
    record, created = WebhookEvent.objects.get_or_create(
        gateway=gateway,
        event_id=event.event_id,
        defaults={"event_type": event.kind, "payload": event.raw},
    )
    if not created and record.status == WebhookEvent.Status.PROCESSED:
        return "duplicate"

    if event.kind not in EventKind.ACTIONABLE:
        record.mark(WebhookEvent.Status.IGNORED)
        return "ignored"

    invoice = _find_invoice(event.invoice_ref)
    if invoice is None:
        record.mark(WebhookEvent.Status.FAILED, error=f"No invoice {event.invoice_ref!r}.")
        raise BillingError(f"No invoice matches {event.invoice_ref!r}.", code="invoice_not_found")

    try:
        with transaction.atomic():
            outcome = _apply_event(invoice=invoice, gateway=gateway, event=event, record=record)
    except BillingError as exc:
        record.mark(WebhookEvent.Status.FAILED, error=str(exc))
        raise

    record.mark(WebhookEvent.Status.PROCESSED)
    return outcome


def _apply_event(*, invoice: Invoice, gateway: str, event: GatewayEvent, record) -> str:
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)

    if event.kind == EventKind.PAYMENT_SUCCEEDED:
        _check_amount(invoice, event)
        payment = mark_invoice_paid(
            invoice=invoice,
            gateway=gateway,
            external_id=event.external_id,
            amount=event.amount,
            payload=event.raw,
        )
        record.payment = payment
        record.save(update_fields=["payment"])
        return "paid"

    status = {
        EventKind.PAYMENT_FAILED: Payment.Status.FAILED,
        EventKind.PAYMENT_PENDING: Payment.Status.PENDING,
        EventKind.PAYMENT_CANCELED: Payment.Status.CANCELED,
        EventKind.PAYMENT_REFUNDED: Payment.Status.REFUNDED,
    }[event.kind]

    payment = _upsert_payment(
        invoice=invoice,
        gateway=gateway,
        external_id=event.external_id,
        amount=event.amount if event.amount is not None else invoice.total,
        status=status,
        payload=event.raw,
        failure_reason=event.reason,
    )
    record.payment = payment
    record.save(update_fields=["payment"])

    if event.kind == EventKind.PAYMENT_REFUNDED and invoice.status == Invoice.Status.PAID:
        # The entitlement already granted is left alone on purpose: clawing
        # seats back could drop people off a team mid-shift. A refund is a
        # commercial decision, so it is surfaced for a human to act on.
        logger.warning(
            "Invoice %s refunded through %s; entitlement left in place for review.",
            invoice.number,
            gateway,
        )
        return "refunded"

    return status


def _check_amount(invoice: Invoice, event: GatewayEvent) -> None:
    """Refuse a payment that does not cover the invoice.

    Underpayment is an error rather than a partial credit: this domain has no
    concept of a partly-settled invoice, and silently granting a month for less
    than its price is the kind of bug that is only noticed in the accounts.
    """
    if event.currency and event.currency != invoice.currency:
        raise BillingError(
            f"Invoice {invoice.number} is in {invoice.currency}, callback says {event.currency}.",
            code="currency_mismatch",
        )
    if event.amount is not None and event.amount < invoice.total:
        raise BillingError(
            f"Callback settles {event.amount} against an invoice of {invoice.total}.",
            code="amount_mismatch",
        )


# --- scheduled sweep -------------------------------------------------------


@transaction.atomic
def sweep_expired(*, now=None) -> dict[str, int]:
    """Move lapsed subscriptions along. Run from cron; safe to run often.

    Nothing here changes what a team may do — :meth:`Subscription.is_usable`
    already accounts for a period that has run out. This only makes the stored
    status agree with the clock, so the admin and any report read true.
    """
    now = now or timezone.now()
    grace = timedelta(days=settings.BILLING_GRACE_DAYS)
    counts = {"trial_ended": 0, "past_due": 0, "expired": 0, "canceled": 0}

    counts["trial_ended"] = Subscription.objects.filter(
        status=Subscription.Status.TRIALING, trial_end__lt=now
    ).update(status=Subscription.Status.EXPIRED)

    counts["past_due"] = Subscription.objects.filter(
        status=Subscription.Status.ACTIVE,
        current_period_end__isnull=False,
        current_period_end__lt=now,
        cancel_at_period_end=False,
    ).update(status=Subscription.Status.PAST_DUE)

    counts["canceled"] = Subscription.objects.filter(
        status=Subscription.Status.ACTIVE,
        current_period_end__isnull=False,
        current_period_end__lt=now,
        cancel_at_period_end=True,
    ).update(status=Subscription.Status.CANCELED)

    counts["expired"] = Subscription.objects.filter(
        status=Subscription.Status.PAST_DUE,
        current_period_end__isnull=False,
        current_period_end__lt=now - grace,
    ).update(status=Subscription.Status.EXPIRED)

    return counts


# --- helpers ---------------------------------------------------------------


def _locked_subscription(team, *, plan: Plan | None = None, actor=None) -> Subscription | None:
    """Lock the team's subscription row, creating an empty one if a plan is given.

    Callers that raise invoices pass ``plan`` so a first-time buyer gets a row
    to hang the invoice off; callers that only read pass nothing and handle None.
    """
    subscription = (
        Subscription.objects.select_for_update().select_related("plan").filter(team=team).first()
    )
    if subscription is not None or plan is None:
        return subscription

    return Subscription.objects.create(
        team=team,
        plan=plan,
        created_by=actor,
        seats=0,
        status=Subscription.Status.INCOMPLETE,
    )


def _validate_seats(plan: Plan, seats: int, *, minimum: int) -> None:
    if seats < minimum:
        raise BillingError(
            f"That plan needs at least {minimum} seat(s) for this team.",
            code="too_few_seats",
        )
    if plan.max_seats is not None and seats > plan.max_seats:
        raise BillingError(
            f"The {plan.name} plan tops out at {plan.max_seats} seats.",
            code="plan_seat_ceiling",
        )


def _licence_line(plan: Plan) -> dict:
    return {
        "kind": InvoiceLine.Kind.LICENCE,
        "description": f"{plan.name} licence ({plan.get_period_display().lower()}, "
        f"{plan.included_seats} seat(s) included)",
        "quantity": 1,
        "unit_amount": plan.price,
        "amount": plan.price,
    }


def _seat_line(plan: Plan, quantity: int) -> dict:
    return {
        "kind": InvoiceLine.Kind.SEAT,
        "description": f"Additional seat ({plan.get_period_display().lower()})",
        "quantity": quantity,
        "unit_amount": plan.seat_price,
        "amount": plan.seat_price * quantity,
    }


def _create_invoice(
    *,
    subscription: Subscription,
    plan: Plan,
    kind: str,
    lines: list[dict],
    seats_delta: int,
    plan_period: Plan | None,
    actor=None,
) -> Invoice:
    total = sum(line["amount"] for line in lines)
    months = 0
    lifetime = False
    if plan_period is not None:
        if plan_period.is_lifetime:
            lifetime = True
        else:
            months = 12 if plan_period.period == Plan.Period.YEARLY else 1

    invoice = _insert_with_number(
        subscription=subscription,
        plan=plan,
        kind=kind,
        total=total,
        currency=plan.currency,
        seats_delta=seats_delta,
        period_months=months,
        grants_lifetime=lifetime,
        actor=actor,
    )
    InvoiceLine.objects.bulk_create([InvoiceLine(invoice=invoice, **line) for line in lines])

    # A zero-price plan (an internal or sponsored team) has nothing to settle,
    # so it is granted immediately rather than leaving an invoice nobody will
    # ever pay sitting open forever.
    if total == 0:
        mark_invoice_paid(invoice=invoice, gateway="internal", payload={"reason": "zero_total"})
        invoice.refresh_from_db()

    return invoice


def _insert_with_number(**fields) -> Invoice:
    """Create an invoice, retrying if two requests picked the same number.

    The number is derived from a count rather than a database sequence, because
    a sequence that behaves identically on SQLite and Postgres is more machinery
    than this needs. The unique constraint makes a collision loud, and a
    collision only costs one retry.
    """
    actor = fields.pop("actor", None)
    for attempt in range(INVOICE_NUMBER_ATTEMPTS):
        try:
            with transaction.atomic():
                return Invoice.objects.create(
                    number=_next_invoice_number(),
                    due_at=default_due_at(),
                    created_by=actor,
                    **fields,
                )
        except IntegrityError:
            if attempt == INVOICE_NUMBER_ATTEMPTS - 1:
                raise
            logger.info("Invoice number collision; retrying (%d).", attempt + 1)
    raise AssertionError("unreachable")  # pragma: no cover


def _next_invoice_number() -> str:
    prefix = f"INV-{timezone.now():%Y%m}-"
    last = (
        Invoice.objects.filter(number__startswith=prefix)
        .order_by("-number")
        .values_list("number", flat=True)
        .first()
    )
    sequence = int(last.rsplit("-", 1)[1]) + 1 if last else 1
    return f"{prefix}{sequence:05d}"


def _void_open(subscription: Subscription, *, kinds: list[str]) -> None:
    Invoice.objects.filter(
        subscription=subscription, status=Invoice.Status.OPEN, kind__in=kinds
    ).update(status=Invoice.Status.VOID, voided_at=timezone.now())


def _upsert_payment(
    *,
    invoice: Invoice,
    gateway: str,
    external_id: str,
    amount: int,
    status: str,
    payload: dict,
    paid_at=None,
    failure_reason: str = "",
) -> Payment:
    """One row per gateway transaction, updated in place on redelivery."""
    values = {
        "invoice": invoice,
        "amount": int(amount),
        "currency": invoice.currency,
        "status": status,
        "payload": payload,
        "paid_at": paid_at,
        "failure_reason": failure_reason[:255],
    }
    if not external_id:
        # Nothing stable to key on, so this can only ever be appended.
        return Payment.objects.create(gateway=gateway, external_id="", **values)

    payment, _ = Payment.objects.update_or_create(
        gateway=gateway, external_id=external_id, defaults=values
    )
    return payment


def _find_invoice(reference: str) -> Invoice | None:
    """Look an invoice up by number, or by UUID if the gateway echoed that."""
    invoice = Invoice.objects.filter(number=reference).first()
    if invoice is not None:
        return invoice
    try:
        return Invoice.objects.filter(pk=reference).first()
    except (DjangoValidationError, ValueError, TypeError):
        # Not a UUID either. A gateway sending us nonsense is a bad request,
        # not a server error.
        return None


__all__ = [
    "BillingError",
    "Money",
    "PaymentRequired",
    "SeatLimitReached",
    "SubscriptionRequired",
    "apply_invoice",
    "assert_seat_available",
    "assert_team_active",
    "cancel",
    "checkout_for",
    "default_plan",
    "entitlement",
    "handle_event",
    "has_seat_available",
    "mark_invoice_paid",
    "provision_for_new_team",
    "purchase_seats",
    "renew",
    "resume",
    "subscribe",
    "subscription_for",
    "sweep_expired",
    "void_invoice",
]
