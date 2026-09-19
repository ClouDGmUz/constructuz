"""Operator-side licence changes.

The customer flow bills for everything it grants: ``subscribe``,
``purchase_seats`` and ``renew`` all raise an invoice, and only paying one moves
the entitlement. These functions are the opposite — an operator changing what a
team is entitled to *without* an invoice: a comp, a support correction, a plan
the sales team agreed out of band.

That makes them the most dangerous writes in the console, so they are kept apart
from the billing services, guarded, and logged. The rules they do not break:
a quota may never fall below the seats already in use, a lifetime licence has no
period to extend, and cancel/resume still go through the billing services so a
scheduled stop voids the same open invoices it always did.
"""

from __future__ import annotations

import logging

from django.db import transaction
from django.utils import timezone

from apps.billing.models import Plan, Subscription, add_months
from apps.billing.services import BillingError
from apps.billing.services import cancel as billing_cancel
from apps.billing.services import resume as billing_resume

logger = logging.getLogger(__name__)


def _actor_id(actor) -> str | None:
    return str(getattr(actor, "pk", "") or "") or None


@transaction.atomic
def change_plan(*, subscription: Subscription, plan: Plan, actor=None) -> Subscription:
    """Move a subscription onto another plan.

    The period is left alone: a plan decides what the team is entitled to, not
    how long they have paid for. Seats are raised to the new plan's floor if
    that is higher, and never lowered below what is already in use.
    """
    if not plan.is_active:
        raise BillingError("That plan is no longer on sale.", code="plan_inactive")

    previous = subscription.plan
    if previous.pk == plan.pk:
        return subscription

    seats = max(subscription.seats, plan.included_seats, subscription.seats_used)
    if plan.max_seats is not None:
        seats = min(seats, plan.max_seats)

    subscription.plan = plan
    subscription.seats = seats
    subscription.save(update_fields=["plan", "seats"])

    logger.info(
        "Subscription %s moved from %s to %s by %s",
        subscription.pk,
        previous.code,
        plan.code,
        _actor_id(actor),
    )
    return subscription


@transaction.atomic
def set_seats(*, subscription: Subscription, seats: int, actor=None) -> Subscription:
    """Set the seat quota directly.

    Refuses to go below the seats already taken — members plus invites still
    holding a place — because the alternative is a licence that claims fewer
    seats than it has people, and the next sync would have to evict someone.
    """
    used = subscription.seats_used
    if seats < used:
        raise BillingError(
            f"{used} seats are already in use, so the quota cannot go below that.",
            code="seats_in_use",
        )

    plan = subscription.plan
    if plan.max_seats is not None and seats > plan.max_seats:
        raise BillingError(
            f"This plan allows at most {plan.max_seats} seats.",
            code="over_max_seats",
        )

    subscription.seats = seats
    subscription.save(update_fields=["seats"])

    logger.info(
        "Subscription %s seats set to %s by %s", subscription.pk, seats, _actor_id(actor)
    )
    return subscription


@transaction.atomic
def extend_period(*, subscription: Subscription, months: int, actor=None) -> Subscription:
    """Push the paid-up date out, granting access without payment.

    Counted from the later of now and the current end, so extending a licence
    that lapsed last month adds the whole period rather than quietly swallowing
    the gap. A lapsed or unpaid licence becomes active — the point of the grant
    is that the team can work.
    """
    plan = subscription.plan
    if plan.is_lifetime:
        raise BillingError("A lifetime licence has no period to extend.", code="not_extendable")

    now = timezone.now()
    base = subscription.current_period_end
    if base is None or base < now:
        base = now

    subscription.current_period_end = add_months(base, months)
    if subscription.current_period_start is None or subscription.current_period_start > base:
        subscription.current_period_start = base

    fields = ["current_period_end", "current_period_start"]
    if subscription.status in {
        Subscription.Status.TRIALING,
        Subscription.Status.EXPIRED,
        Subscription.Status.INCOMPLETE,
        Subscription.Status.PAST_DUE,
    }:
        subscription.status = Subscription.Status.ACTIVE
        fields.append("status")

    subscription.save(update_fields=fields)

    logger.info(
        "Subscription %s extended by %s months by %s", subscription.pk, months, _actor_id(actor)
    )
    return subscription


def cancel_at_period_end(*, subscription: Subscription, actor=None) -> Subscription:
    """Stop the licence renewing; the team keeps the time it has paid for."""
    result = billing_cancel(team=subscription.team, at_period_end=True)
    logger.info("Subscription %s cancelled at period end by %s", subscription.pk, _actor_id(actor))
    return result


def resume(*, subscription: Subscription, actor=None) -> Subscription:
    """Undo a scheduled cancellation that has not taken effect yet."""
    result = billing_resume(team=subscription.team)
    logger.info("Subscription %s resumed by %s", subscription.pk, _actor_id(actor))
    return result
