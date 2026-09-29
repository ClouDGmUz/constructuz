"""The team-wide reports: who owes, what is coming in, what sold, what is owed
out, and what still has to be bought.

Each one answers a question an owner asks every week and no single screen
answers, because the answer crosses clients, buildings or suppliers:

:func:`receivables`
    Who owes the team money, and how late it is — aged into the buckets a
    collections call list is worked from.

:func:`collections`
    Month by month: what fell due, what came in against it, and what is
    scheduled to fall due next — the cash a sales business can plan on.

:func:`sales`
    What sold, month by month, and what is left to sell in each building.

:func:`payables`
    What the team owes each supplier, and what it bought and paid in a period.

:func:`procurement`
    Across every building still being built: materials planned, used, held,
    and still to buy.

**Nothing here is stored and nothing is new.** Every figure is summed from
the books the rest of the system writes — the client ledger, the payment
schedules, the sales, the supplier ledger, the stock book — so a report can
only ever agree with the rows it summarises. Every figure is per currency and
never across: there is no exchange rate in this system.

Each function is a fixed handful of grouped queries whatever the size of the
team; ``tests/test_query_counts.py`` holds them to that.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Count, Max, Q, Sum
from django.db.models.functions import TruncMonth
from django.utils import timezone

from apps.billing.models import add_months
from apps.crm.models import Client, Currency, LedgerEntry, LedgerEntryKind, ScheduledPayment
from apps.estate.models import (
    Building,
    BuildingStage,
    MaterialNorm,
    Sale,
    Unit,
    UnitStatus,
    list_price,
)
from apps.suppliers.models import Supplier, SupplierEntry, SupplierEntryKind
from apps.warehouse.models import StockMovement

#: Days late at which each aging bucket starts; the last is open-ended.
AGING_BUCKETS = (("current", None), ("d1_30", 1), ("d31_60", 31), ("d61_90", 61), ("d90", 91))


class ReportError(Exception):
    def __init__(self, message: str, *, code: str = "bad_request"):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Window:
    """A date range, both ends inclusive."""

    since: date
    until: date


def month_start(day: date) -> date:
    return day.replace(day=1)


def months_between(since: date, until: date) -> list[date]:
    """First days of every month from ``since``'s to ``until``'s, inclusive."""
    months, cursor = [], month_start(since)
    while cursor <= until:
        months.append(cursor)
        cursor = add_months(cursor, 1)
    return months


# --- receivables --------------------------------------------------------------


def receivables(team, *, today: date | None = None) -> dict:
    """Every client who owes, per currency, aged by how late the debt is.

    What a client owes is their ledger balance plus any instalment already due
    that the nightly sweep has not posted yet — a missed cron run must not make
    a debt look smaller. The overdue part comes from the instalments: each one
    past its date and not settled goes into the bucket for how many days late
    it is. What is owed but not yet late is ``current``.

    A payment recorded without naming an instalment still pays the client's
    oldest debt first, as any payment does. So when the late instalments add
    up to more than the client owes, the excess is taken off the oldest
    buckets first — first in, first out — and the buckets never add up to more
    than the debt.
    """
    today = today or timezone.localdate()

    owed: dict = defaultdict(int)
    for client_id, currency, total in (
        LedgerEntry.objects.filter(client__team=team)
        .values_list("client_id", "currency")
        .annotate(total=Sum("amount"))
        .order_by()
    ):
        owed[(client_id, currency)] += total or 0

    late = (
        ScheduledPayment.objects.filter(
            schedule__client__team=team,
            schedule__cancelled_at__isnull=True,
            cancelled_at__isnull=True,
            due_on__lt=today,
        )
        .values_list("pk", "schedule__client_id", "schedule__currency", "due_on", "amount")
        .order_by("due_on")
    )
    late = list(late)
    settled = _settled({pk for pk, *_ in late})
    unposted = set(
        ScheduledPayment.objects.filter(
            pk__in=[pk for pk, *_ in late], posted_entry__isnull=True
        ).values_list("pk", flat=True)
    )

    overdue: dict = defaultdict(list)  # (client, currency) -> [(days late, remaining)]
    for pk, client_id, currency, due_on, amount in late:
        remaining = max(amount - settled.get(pk, 0), 0)
        if remaining == 0:
            continue
        if pk in unposted:
            owed[(client_id, currency)] += remaining
        overdue[(client_id, currency)].append(((today - due_on).days, remaining, due_on))

    rows = []
    totals = {
        currency: {"currency": currency, "clients": 0, "owed": 0, **_empty_buckets()}
        for currency in Currency.values
    }
    for key, total in owed.items():
        if total <= 0:
            continue
        client_id, currency = key
        items = overdue.get(key, [])  # oldest first
        excess = max(sum(remaining for _, remaining, _ in items) - total, 0)
        buckets = _empty_buckets()
        oldest = None
        for days, remaining, due_on in items:
            take = min(excess, remaining)
            excess -= take
            remaining -= take
            if remaining == 0:
                continue
            buckets[_bucket(days)] += remaining
            oldest = oldest or due_on
        buckets["current"] = total - sum(buckets.values())
        row = {
            "client_id": client_id,
            "currency": currency,
            "owed": total,
            "overdue": total - buckets["current"],
            "oldest_due_on": oldest,
            **buckets,
        }
        rows.append(row)
        bucket_total = totals[currency]
        bucket_total["clients"] += 1
        bucket_total["owed"] += total
        for name in buckets:
            bucket_total[name] += buckets[name]

    names = dict(
        Client.objects.filter(pk__in={r["client_id"] for r in rows}).values_list("pk", "name")
    )
    for row in rows:
        client_id = row.pop("client_id")
        row["client"] = {"id": str(client_id), "name": names.get(client_id, "")}
    # The call list: most overdue first, then who owes most.
    rows.sort(key=lambda r: (r["currency"], -r["overdue"], -r["owed"]))
    return {
        "as_of": today,
        "totals": [t for t in totals.values() if t["clients"] or t["currency"] == Currency.UZS],
        "rows": rows,
    }


def _empty_buckets() -> dict:
    return {name: 0 for name, _ in AGING_BUCKETS}


def _bucket(days_late: int) -> str:
    name = "current"
    for bucket, starts in AGING_BUCKETS[1:]:
        if days_late >= starts:
            name = bucket
    return name


def _settled(installment_ids) -> dict:
    """Instalment id to what was paid or credited against it, as a positive amount."""
    if not installment_ids:
        return {}
    return {
        pk: -(total or 0)
        for pk, total in LedgerEntry.objects.filter(installment_id__in=installment_ids)
        .exclude(kind=LedgerEntryKind.CHARGE)
        .values_list("installment_id")
        .annotate(total=Sum("amount"))
        .order_by()
    }


# --- collections --------------------------------------------------------------


def collections(team, *, back: int = 6, ahead: int = 12, today: date | None = None) -> dict:
    """Month by month, per currency: what fell due, what came in, what is still to come.

    ``due`` is the instalments dated in the month, cancelled ones left out.
    ``collected`` is the payments recorded in the month, net of their
    reversals — money that actually arrived, whether or not it named an
    instalment. ``outstanding`` is what is still unpaid of that month's
    instalments today: for a past month it is arrears, for a future month it is
    what the plan says will come in.
    """
    today = today or timezone.localdate()
    if not (0 <= back <= 36 and 0 <= ahead <= 36):
        raise ReportError("Look back and ahead at most 36 months.", code="bad_window")
    first = add_months(month_start(today), -back)
    last = add_months(month_start(today), ahead + 1)
    months = months_between(first, add_months(last, -1))

    due: dict = defaultdict(int)
    outstanding: dict = defaultdict(int)
    installments = list(
        ScheduledPayment.objects.filter(
            schedule__client__team=team,
            schedule__cancelled_at__isnull=True,
            cancelled_at__isnull=True,
            due_on__gte=first,
            due_on__lt=last,
        ).values_list("pk", "due_on", "amount", "schedule__currency")
    )
    settled = _settled({pk for pk, *_ in installments})
    for pk, due_on, amount, currency in installments:
        key = (month_start(due_on), currency)
        due[key] += amount
        outstanding[key] += max(amount - settled.get(pk, 0), 0)

    collected: dict = defaultdict(int)
    payments = Q(kind=LedgerEntryKind.PAYMENT) | Q(
        kind=LedgerEntryKind.REVERSAL, reverses__kind=LedgerEntryKind.PAYMENT
    )
    for month, currency, total in (
        LedgerEntry.objects.filter(
            payments, client__team=team, occurred_on__gte=first, occurred_on__lt=last
        )
        .annotate(month=TruncMonth("occurred_on"))
        .values_list("month", "currency")
        .annotate(total=Sum("amount"))
        .order_by()
    ):
        collected[(_as_date(month), currency)] -= total or 0

    rows = []
    for currency in Currency.values:
        for month in months:
            key = (month, currency)
            rows.append(
                {
                    "month": month,
                    "currency": currency,
                    "past": month < month_start(today),
                    "current": month == month_start(today),
                    "due": due[key],
                    "collected": collected[key],
                    "outstanding": outstanding[key],
                }
            )
    return {"as_of": today, "rows": rows}


def _as_date(value) -> date:
    return value.date() if hasattr(value, "date") and callable(value.date) else value


# --- sales and inventory -------------------------------------------------------


def sales(team, window: Window, *, today: date | None = None) -> dict:
    """What sold month by month, and what is left to sell in each building.

    A month's sales are the contracts signed in it that are still live, per
    currency: how many, how many square metres, what they were signed for,
    and the average price of a square metre across them. Contracts signed in
    the month and since cancelled are counted apart — a month that sold ten
    flats and lost three is not the same month as one that sold seven.

    The stock is every live home by status, per building, with the area and
    the list value — today's area × rate — of what is still unsold.
    """
    today = today or timezone.localdate()
    signed = (
        Sale.objects.filter(team=team, signed_on__gte=window.since, signed_on__lte=window.until)
        .annotate(month=TruncMonth("signed_on"))
        .values_list("month", "currency")
        .annotate(
            count=Count("pk", filter=Q(cancelled_at__isnull=True)),
            area=Sum("area", filter=Q(cancelled_at__isnull=True)),
            value=Sum("price", filter=Q(cancelled_at__isnull=True)),
            cancelled=Count("pk", filter=Q(cancelled_at__isnull=False)),
        )
        .order_by()
    )
    by_month = {(_as_date(month), currency): rest for month, currency, *rest in signed}
    months = []
    currencies = sorted({currency for _, currency in by_month}) or [Currency.UZS.value]
    for currency in currencies:
        for month in months_between(window.since, window.until):
            count, area, value, cancelled = by_month.get((month, currency), (0, None, None, 0))
            area = area or Decimal(0)
            value = value or 0
            months.append(
                {
                    "month": month,
                    "currency": currency,
                    "sold": count,
                    "area": area,
                    "value": value,
                    "price_per_m2": _per_m2(value, area),
                    "cancelled": cancelled,
                }
            )

    buildings = {b.pk: b for b in Building.objects.for_team(team).live().select_related("site")}
    stock: dict = {
        pk: {
            "building": b,
            "currency": b.currency,
            "counts": dict.fromkeys(UnitStatus.values, 0),
            "unsold_area": Decimal(0),
            "unsold_value": 0,
            "sold_area": Decimal(0),
        }
        for pk, b in buildings.items()
    }
    for building_id, status, area, rate in (
        Unit.objects.live()
        .filter(building_id__in=buildings)
        .with_status(today)
        .values_list("building_id", "status", "area", "effective_rate")
    ):
        row = stock[building_id]
        row["counts"][status] += 1
        if status in (UnitStatus.OPEN, UnitStatus.RESERVED):
            row["unsold_area"] += area
            row["unsold_value"] += list_price(area, rate or 0)
        elif status == UnitStatus.SOLD:
            row["sold_area"] += area

    return {
        "since": window.since,
        "until": window.until,
        "months": months,
        "buildings": sorted(
            stock.values(), key=lambda r: (r["building"].site.name, r["building"].name)
        ),
    }


def _per_m2(value: int, area: Decimal) -> int:
    if not area:
        return 0
    return int((Decimal(value) / area).quantize(Decimal(1), rounding=ROUND_HALF_UP))


# --- payables ------------------------------------------------------------------


def payables(team, window: Window) -> dict:
    """What the team owes each supplier today, and what moved in the window.

    ``owed`` is the supplier ledger's balance — every row ever, not just the
    window's, because a debt does not start over on the first of the month.
    ``bought`` and ``paid`` are the window's purchases and payments, each net
    of its own reversals, so a mistyped invoice that was reversed counts as
    nothing rather than as a purchase and a payment.
    """
    entries = SupplierEntry.objects.filter(supplier__team=team)
    rows: dict = {}

    def row(supplier_id, currency):
        return rows.setdefault(
            (supplier_id, currency),
            {
                "supplier_id": supplier_id,
                "currency": currency,
                "owed": 0,
                "bought": 0,
                "paid": 0,
                "last_purchase_on": None,
            },
        )

    for supplier_id, currency, total in (
        entries.values_list("supplier_id", "currency").annotate(total=Sum("amount")).order_by()
    ):
        row(supplier_id, currency)["owed"] = total or 0

    purchases = Q(kind=SupplierEntryKind.PURCHASE) | Q(
        kind=SupplierEntryKind.REVERSAL, reverses__kind=SupplierEntryKind.PURCHASE
    )
    payments = Q(kind=SupplierEntryKind.PAYMENT) | Q(
        kind=SupplierEntryKind.REVERSAL, reverses__kind=SupplierEntryKind.PAYMENT
    )
    in_window = entries.filter(occurred_on__gte=window.since, occurred_on__lte=window.until)
    for supplier_id, currency, bought, paid in (
        in_window.values_list("supplier_id", "currency")
        .annotate(bought=Sum("amount", filter=purchases), paid=Sum("amount", filter=payments))
        .order_by()
    ):
        target = row(supplier_id, currency)
        target["bought"] = bought or 0
        target["paid"] = -(paid or 0)
    for supplier_id, currency, last in (
        entries.filter(kind=SupplierEntryKind.PURCHASE)
        .values_list("supplier_id", "currency")
        .annotate(last=Max("occurred_on"))
        .order_by()
    ):
        if (supplier_id, currency) in rows:
            rows[(supplier_id, currency)]["last_purchase_on"] = last

    names = dict(Supplier.objects.filter(team=team).values_list("pk", "name"))
    result = []
    for r in rows.values():
        if not (r["owed"] or r["bought"] or r["paid"]):
            continue
        supplier_id = r.pop("supplier_id")
        result.append(
            {**r, "supplier": {"id": str(supplier_id), "name": names.get(supplier_id, "")}}
        )
    result.sort(key=lambda r: (r["currency"], -r["owed"]))
    totals = []
    for currency in Currency.values:
        mine = [r for r in result if r["currency"] == currency]
        if mine or currency == Currency.UZS:
            totals.append(
                {
                    "currency": currency,
                    "owed": sum(r["owed"] for r in mine),
                    "bought": sum(r["bought"] for r in mine),
                    "paid": sum(r["paid"] for r in mine),
                }
            )
    return {"since": window.since, "until": window.until, "totals": totals, "rows": result}


# --- procurement ---------------------------------------------------------------


def procurement(team) -> dict:
    """Materials across every building still being built: planned, used, held, to buy.

    The per-building material plan, added up over the team's live buildings
    that are not completed, so the one purchase order that covers all of them
    can be written from one list. In stock is every yard's, once — not once per
    building, which would count the same bags of cement three times.
    """
    buildings = list(Building.objects.for_team(team).live().exclude(stage=BuildingStage.COMPLETED))
    ids = [b.pk for b in buildings]
    names = {b.pk: b.name for b in buildings}

    planned: dict = defaultdict(Decimal)
    per_building: dict = defaultdict(lambda: defaultdict(Decimal))
    for building_id, product_id, quantity in MaterialNorm.objects.filter(
        building_id__in=ids
    ).values_list("building_id", "product_id", "quantity"):
        planned[product_id] += quantity
        per_building[product_id][building_id] += quantity

    homes = list(
        Unit.objects.live()
        .filter(building_id__in=ids, layout__isnull=False)
        .values_list("building_id", "layout_id")
        .annotate(count=Count("pk"))
        .order_by()
    )
    layout_norms: dict = defaultdict(list)
    for layout_id, product_id, quantity in MaterialNorm.objects.filter(
        layout_id__in={layout_id for _, layout_id, _ in homes}
    ).values_list("layout_id", "product_id", "quantity"):
        layout_norms[layout_id].append((product_id, quantity))
    for building_id, layout_id, count in homes:
        for product_id, quantity in layout_norms[layout_id]:
            planned[product_id] += quantity * count
            per_building[product_id][building_id] += quantity * count

    used: dict = defaultdict(Decimal)
    used_by: dict = defaultdict(lambda: defaultdict(Decimal))
    for building_id, product_id, total in (
        StockMovement.objects.filter(building_id__in=ids)
        .values_list("building_id", "product_id")
        .annotate(total=Sum("quantity"))
        .order_by()
    ):
        used[product_id] -= total
        used_by[product_id][building_id] -= total

    product_ids = set(planned) | set(used)
    in_stock = dict(
        StockMovement.objects.filter(warehouse__team=team, product_id__in=product_ids)
        .values_list("product_id")
        .annotate(total=Sum("quantity"))
        .order_by()
    )

    from apps.products.models import Product

    rows = []
    costs: dict = defaultdict(int)
    for product in sorted(
        Product.objects.filter(pk__in=product_ids), key=lambda p: (p.sort_order, p.name)
    ):
        plan = planned.get(product.pk, Decimal(0))
        spent = used.get(product.pk, Decimal(0))
        stock = in_stock.get(product.pk) or Decimal(0)
        remaining = max(plan - spent, Decimal(0))
        to_buy = max(remaining - stock, Decimal(0))
        cost = int((to_buy * product.price).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        costs[product.currency] += cost
        rows.append(
            {
                "product": product,
                "planned": plan,
                "used": spent,
                "remaining": remaining,
                "in_stock": stock,
                "to_buy": to_buy,
                "to_buy_cost": cost,
                "currency": product.currency,
                "buildings": [
                    {
                        "id": str(building_id),
                        "name": names[building_id],
                        "remaining": max(
                            quantity - used_by[product.pk].get(building_id, Decimal(0)),
                            Decimal(0),
                        ),
                    }
                    for building_id, quantity in sorted(
                        per_building[product.pk].items(), key=lambda kv: names[kv[0]]
                    )
                ],
            }
        )
    return {
        "buildings": len(buildings),
        "rows": rows,
        "to_buy_cost": [
            {"currency": currency, "amount": amount} for currency, amount in sorted(costs.items())
        ],
    }
