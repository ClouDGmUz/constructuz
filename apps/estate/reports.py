"""What a building looks like from the sales office and from the yard.

Three reads, each a fixed handful of queries however big the block is:

:func:`chessboard`
    The grid a sales office works from ("shaxmatka"): floors top to bottom,
    homes left to right, each with its status, area and price.

:func:`building_summary`
    How many homes are open, held and sold, and what the sold ones are worth —
    contracted, collected, still to come, overdue.

:func:`material_plan`
    What the building is planned to use, per product, against what was
    written off to it and what is still in the yards.

Nothing here is stored. A status, a total or a shortfall that was saved is one
that goes stale the morning a reservation runs out or a bag of cement is used.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Count, Sum
from django.utils import timezone

from apps.crm.models import LedgerEntry, LedgerEntryKind, ScheduledPayment
from apps.warehouse.models import StockMovement

from .models import Building, MaterialNorm, Reservation, Sale, Unit, UnitStatus, list_price


def chessboard(building: Building, *, today: date | None = None, with_buyers: bool = False):
    """Every live home of a building, floor by floor, top floor first.

    Floors with no homes on them are included, empty, so the grid has the
    building's real shape rather than collapsing a floor nobody has entered yet.
    ``with_buyers`` adds who holds or bought each home — only for a caller who
    may see sales.
    """
    today = today or timezone.localdate()
    units = list(
        Unit.objects.live()
        .filter(building=building)
        .with_status(today)
        .select_related("layout")
        .order_by("-floor", "position", "number")
    )
    buyers = _buyers(building, today) if with_buyers else {}

    by_floor: dict[int, list] = defaultdict(list)
    for unit in units:
        by_floor[unit.floor].append(
            {"unit": unit, "list_price": _price(unit), "buyer": buyers.get(unit.pk)}
        )

    lowest = min([1, *by_floor])
    top = max([building.floors, *by_floor])
    floors = [f for f in range(top, lowest - 1, -1) if f != 0]
    return {
        "building": building,
        "floors": [{"floor": floor, "units": by_floor.get(floor, [])} for floor in floors],
    }


def collected_by_sale(sales) -> dict:
    """Sale id to what has been paid against that contract's instalments.

    The same rule as a building's ``collected``, contract by contract, so the
    two can never disagree: each instalment counts what was settled against it
    up to its own amount, cancelled instalments are left out, and a payment
    that named no instalment is not placed on any flat. Not the client's
    ledger balance — a buyer of two homes has one balance and two contracts.

    Two queries for any number of sales, so a page of contracts is not one
    query per row.
    """
    installments = _live_installments(sales)
    settled = _settled(installments)
    collected: dict = defaultdict(int)
    for pk, amount, sale_id in installments.values_list("pk", "amount", "schedule__sale"):
        collected[sale_id] += _paid(settled, pk, amount)
    return dict(collected)


def _live_installments(sales):
    return ScheduledPayment.objects.filter(schedule__sale__in=sales, cancelled_at__isnull=True)


def _settled(installments) -> dict:
    """Instalment id to the signed sum settled against it, the charge itself left out."""
    return dict(
        LedgerEntry.objects.filter(installment__in=installments)
        .exclude(kind=LedgerEntryKind.CHARGE)
        .values_list("installment_id")
        .annotate(total=Sum("amount"))
        .order_by()
    )


def _paid(settled: dict, pk, amount: int) -> int:
    # Credits are stored negative; flip back to what was paid, never more than
    # the instalment itself and never below nothing.
    return max(min(-(settled.get(pk) or 0), amount), 0)


def building_summary(building: Building, *, today: date | None = None) -> dict:
    """Homes by status, and the money the sold ones stand for, per currency.

    ``collected`` is what was paid against the contracts' instalments — a
    payment recorded against the client without naming an instalment is money
    the ledger cannot place on a flat, and is left out rather than guessed at.
    """
    today = today or timezone.localdate()
    by_status = {
        status: {"status": status, "count": 0, "area": Decimal(0)} for status in UnitStatus.values
    }
    rows = (
        Unit.objects.live()
        .filter(building=building)
        .with_status(today)
        .values("status")
        .annotate(count=Count("pk"), area=Sum("area"))
        .order_by()
    )
    for row in rows:
        by_status[row["status"]].update(count=row["count"], area=row["area"] or Decimal(0))

    sales = Sale.objects.active().filter(unit__building=building)
    money: dict[str, dict] = {}
    for row in sales.values("currency").annotate(total=Sum("price"), count=Count("pk")).order_by():
        money[row["currency"]] = {
            "currency": row["currency"],
            "sales": row["count"],
            "contracted": row["total"] or 0,
            "collected": 0,
            "overdue": 0,
        }

    installments = _live_installments(sales)
    settled = _settled(installments)
    for pk, amount, due_on, currency in installments.values_list(
        "pk", "amount", "due_on", "schedule__currency"
    ):
        bucket = money.get(currency)
        if bucket is None:
            continue
        paid = _paid(settled, pk, amount)
        bucket["collected"] += paid
        if due_on < today:
            bucket["overdue"] += amount - paid

    return {
        "building": building,
        "units": sum(row["count"] for row in by_status.values()),
        "by_status": list(by_status.values()),
        "money": [
            {**bucket, "outstanding": bucket["contracted"] - bucket["collected"]}
            for _currency, bucket in sorted(money.items())
        ],
    }


def material_plan(building: Building) -> dict:
    """Per product: planned, used, still to use, in stock, and still to buy.

    Planned is the building's own norms plus each layout's norms times the
    number of live homes built to it. Used is minus the sum of the stock rows
    tagged with this building — write-offs and their reversals — so a
    reversed write-off gives the plan its goods back. In stock counts every
    yard the team has, since goods for one block sit wherever there was room;
    the block's own warehouse, if it has one, is shown beside it.

    Estimated cost is planned quantity times the price list, per currency, and
    only an estimate: what goods cost is on the supplier's invoice, not here.
    """
    planned: dict = defaultdict(Decimal)
    for product_id, quantity in MaterialNorm.objects.filter(building=building).values_list(
        "product_id", "quantity"
    ):
        planned[product_id] += quantity

    homes = dict(
        Unit.objects.live()
        .filter(building=building, layout__isnull=False)
        .values_list("layout_id")
        .annotate(count=Count("pk"))
        .order_by()
    )
    for layout_id, product_id, quantity in MaterialNorm.objects.filter(
        layout_id__in=homes
    ).values_list("layout_id", "product_id", "quantity"):
        planned[product_id] += quantity * homes[layout_id]

    used = {
        product_id: -total
        for product_id, total in StockMovement.objects.filter(building=building)
        .values_list("product_id")
        .annotate(total=Sum("quantity"))
        .order_by()
    }

    product_ids = set(planned) | set(used)
    in_stock = dict(
        StockMovement.objects.filter(warehouse__team=building.team_id, product_id__in=product_ids)
        .values_list("product_id")
        .annotate(total=Sum("quantity"))
        .order_by()
    )
    on_site = {}
    if building.warehouse_id is not None:
        on_site = dict(
            StockMovement.objects.filter(
                warehouse_id=building.warehouse_id, product_id__in=product_ids
            )
            .values_list("product_id")
            .annotate(total=Sum("quantity"))
            .order_by()
        )

    from apps.products.models import Product

    rows = []
    costs: dict[str, int] = defaultdict(int)
    for product in sorted(
        Product.objects.filter(pk__in=product_ids), key=lambda p: (p.sort_order, p.name)
    ):
        plan = planned.get(product.pk, Decimal(0))
        spent = used.get(product.pk, Decimal(0))
        stock = in_stock.get(product.pk, Decimal(0))
        remaining = max(plan - spent, Decimal(0))
        cost = int((plan * product.price).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        costs[product.currency] += cost
        rows.append(
            {
                "product": product,
                "planned": plan,
                "used": spent,
                "remaining": remaining,
                "in_stock": stock,
                "on_site": on_site.get(product.pk, Decimal(0)) if building.warehouse_id else None,
                "to_buy": max(remaining - stock, Decimal(0)),
                "estimated_cost": cost,
                "currency": product.currency,
            }
        )
    return {
        "building": building,
        "rows": rows,
        "estimated_cost": [
            {"currency": currency, "amount": amount} for currency, amount in sorted(costs.items())
        ],
    }


def _price(unit: Unit) -> int:
    return list_price(unit.area, unit.effective_rate or 0)


def _buyers(building: Building, today: date) -> dict:
    """Unit id to the client who bought or holds it, in two queries."""
    buyers = {}
    for unit_id, client_id, name in (
        Reservation.objects.open()
        .filter(unit__building=building, reserved_until__gte=today)
        .values_list("unit_id", "client_id", "client__name")
    ):
        buyers[unit_id] = {"id": str(client_id), "name": name}
    for unit_id, client_id, name in (
        Sale.objects.active()
        .filter(unit__building=building)
        .values_list("unit_id", "client_id", "client__name")
    ):
        buyers[unit_id] = {"id": str(client_id), "name": name}
    return buyers
