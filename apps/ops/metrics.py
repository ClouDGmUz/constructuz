"""What the business looks like right now.

Everything here is derived, never stored. A cached MRR figure is a figure that
is wrong for some window after every payment, and the queries below are cheap
enough — a handful of aggregates over the subscription and invoice tables —
that there is nothing to gain by risking it.

Two rules shape the numbers:

*Currencies are never added together.* There is no exchange rate in this
system, and inventing one would turn a reporting screen into a source of wrong
figures. Every total is reported per currency, and the caller decides what to
do with that.

*Recurring revenue counts only what recurs.* A lifetime licence brought money
in once; putting it in MRR would make a one-off look like a subscription and
overstate the business every month thereafter.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta

from django.db.models import Count, Q, Sum
from django.utils import timezone

from apps.billing.models import Invoice, Plan, Subscription
from apps.teams.models import Team


def monthly_value(subscription: Subscription) -> int:
    """This subscription's contribution to MRR, in minor units.

    A yearly licence is divided by twelve rather than counted in the month it
    was paid, so a big annual deal does not make one month look like a trend.
    Lifetime contributes nothing: it does not recur.
    """
    plan = subscription.plan
    if plan.is_lifetime:
        return 0

    total = plan.total_for(subscription.seats).amount
    if plan.period == Plan.Period.YEARLY:
        # Integer division: MRR is a summary, and a rounding cent per
        # subscription is not worth carrying a fraction through the whole file.
        return total // 12
    return total


def overview() -> dict:
    """The operator's landing screen, in one call."""
    now = timezone.now()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    subscriptions = list(Subscription.objects.select_related("plan", "team").all())

    # Recurring revenue, and seats sold, per currency.
    recurring: dict[str, int] = defaultdict(int)
    seats_sold = 0
    seats_used = 0
    for subscription in subscriptions:
        if subscription.status == Subscription.Status.ACTIVE:
            recurring[subscription.plan.currency] += monthly_value(subscription)
            seats_sold += subscription.seats
    seats_used = _seats_in_use()

    by_status = dict(
        Subscription.objects.values_list("status")
        .annotate(count=Count("id"))
        .values_list("status", "count")
    )

    return {
        "generated_at": now,
        "mrr": _as_money_list(recurring),
        "outstanding": _as_money_list(_invoice_totals(status=Invoice.Status.OPEN)),
        "collected_this_month": _as_money_list(
            _invoice_totals(status=Invoice.Status.PAID, paid_at__gte=month_start)
        ),
        "subscriptions": {
            "total": len(subscriptions),
            "by_status": {
                status.value: by_status.get(status.value, 0) for status in Subscription.Status
            },
        },
        "seats": {
            "sold": seats_sold,
            "used": seats_used,
            # What the customer base is paying for but not using. A large
            # number here is churn waiting to happen.
            "idle": max(0, seats_sold - seats_used),
        },
        "teams": {
            "total": Team.objects.count(),
            "new_this_month": Team.objects.filter(created_at__gte=month_start).count(),
            "unsubscribed": Team.objects.filter(subscription__isnull=True).count(),
        },
        "attention": attention(now),
    }


def attention(now=None) -> dict:
    """The short list of things an operator should actually go and look at."""
    now = now or timezone.now()
    soon = now + timedelta(days=7)

    return {
        "overdue_invoices": Invoice.objects.filter(
            status=Invoice.Status.OPEN, due_at__lt=now
        ).count(),
        "past_due_subscriptions": Subscription.objects.filter(
            status=Subscription.Status.PAST_DUE
        ).count(),
        "expiring_within_7_days": Subscription.objects.filter(
            status=Subscription.Status.ACTIVE,
            current_period_end__gte=now,
            current_period_end__lte=soon,
        ).count(),
        "trials_ending_within_7_days": Subscription.objects.filter(
            status=Subscription.Status.TRIALING, trial_end__gte=now, trial_end__lte=soon
        ).count(),
        # A callback that arrived and could not be processed is money that may
        # have left the customer's account without opening their gate.
        "failed_webhooks": _failed_webhooks(),
    }


def revenue_by_month(months: int = 12) -> list[dict]:
    """Collected revenue, newest month last, per currency.

    Grouped in Python rather than with a database date-truncation function,
    because the two supported backends spell that differently and the row count
    here is at most one per invoice per year.
    """
    now = timezone.now()
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for _ in range(months - 1):
        start = (start - timedelta(days=1)).replace(day=1)

    buckets: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    rows = Invoice.objects.filter(status=Invoice.Status.PAID, paid_at__gte=start).values_list(
        "paid_at", "currency", "total"
    )

    for paid_at, currency, total in rows:
        buckets[paid_at.strftime("%Y-%m")][currency] += total

    out = []
    cursor = start
    while cursor <= now:
        key = cursor.strftime("%Y-%m")
        out.append({"month": key, "collected": _as_money_list(buckets.get(key, {}))})
        cursor = (cursor.replace(day=28) + timedelta(days=7)).replace(day=1)
    return out


# --- helpers ---------------------------------------------------------------


def _invoice_totals(**filters) -> dict[str, int]:
    rows = (
        Invoice.objects.filter(**filters)
        .values("currency")
        .annotate(total=Sum("total"))
        .values_list("currency", "total")
    )
    return {currency: total or 0 for currency, total in rows}


def _seats_in_use() -> int:
    """Members plus held invites, across every team that has a subscription.

    Counted the same way the paywall counts it, or the idle-seat figure would
    quietly disagree with what customers see.
    """
    row = Team.objects.filter(subscription__isnull=False).aggregate(
        members=Count("memberships", distinct=True),
        invites=Count("invites", filter=Q(invites__status="pending"), distinct=True),
    )
    return (row["members"] or 0) + (row["invites"] or 0)


def _failed_webhooks() -> int:
    from apps.billing.models import WebhookEvent

    return WebhookEvent.objects.filter(status=WebhookEvent.Status.FAILED).count()


def _as_money_list(totals: dict[str, int]) -> list[dict]:
    """``{"UZS": 1000}`` -> ``[{"currency": "UZS", "amount": 1000}]``.

    A list rather than a mapping so the shape is stable when nothing has been
    sold yet, and so the client is never tempted to sum the values.
    """
    return [
        {"currency": currency, "amount": amount}
        for currency, amount in sorted(totals.items())
        if amount
    ]
