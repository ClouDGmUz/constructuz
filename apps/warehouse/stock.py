"""The stock book: how much of each product sits in each warehouse.

The fourth append-only book, and it keeps the other three's rules without
exception:

**Stock on hand is ``SUM(quantity)`` and nothing else.** Filtered to one
warehouse and one product. No count is cached on the product, the warehouse or
anywhere else, so there is nothing that can drift out of step with the rows.

**The sign belongs to the kind.** Every function here takes a positive
quantity; a purchase or a transfer in adds, a write-off, a return or a
transfer out takes away. Only a stocktake adjustment carries its own sign,
because it *is* a difference.

**Corrections never rewrite a row.** :func:`reverse_movement` posts the
opposite, and the history shows both.

One rule is new here: **a warehouse never holds less than nothing.** Money can
go negative — a supplier paid ahead owes the team — but a yard cannot hold
minus three bags of cement. Every row that takes goods away locks the
warehouse and checks the count first, so two people writing off the last bag
at the same moment get one write-off and one refusal, not a shelf at -1.

Goods bought from a supplier are posted *by the supplier's book*, in the same
transaction as the purchase they belong to, and each line names that
purchase. They are reversed from there too, never on their own — the same
arrangement a supplier payment has with the cashbox.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .models import (
    QUANTITY_STEP,
    SUPPLIER_KINDS,
    UNSTOCKABLE_UNITS,
    StockMovement,
    StockMovementKind,
    Warehouse,
)
from .services import StockError

#: The largest quantity one row may carry: 99 999 999 999.999 fits the column.
MAX_QUANTITY = Decimal("99999999999.999")


@dataclass(frozen=True)
class Line:
    """One product on a supplier's invoice, already priced.

    ``cost`` is ``quantity × unit_price`` rounded half-up to a whole minor unit
    — once, here, so the invoice total the payables book records and the sum
    of the lines the stock book records are the same number.
    """

    product: object
    quantity: Decimal
    unit_price: int

    @property
    def cost(self) -> int:
        return int((self.quantity * self.unit_price).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def price_lines(*, team, lines) -> list[Line]:
    """Validate an invoice's lines and price them. Nothing is written.

    ``lines`` is an iterable of mappings with ``product``, ``quantity`` and
    ``unit_price``. Called by the supplier's book before it writes anything,
    so a bad line refuses the whole purchase rather than half of it.
    """
    priced = []
    for raw in lines:
        product = raw["product"]
        _check_product(team, product, receiving=True)
        unit_price = raw.get("unit_price", 0)
        if isinstance(unit_price, bool) or not isinstance(unit_price, int) or unit_price < 0:
            raise StockError(
                "A unit price is a whole, non-negative number of minor units.", code="bad_price"
            )
        priced.append(Line(product, _validated_quantity(raw["quantity"]), unit_price))
    if not priced:
        raise StockError("An invoice with goods lists at least one line.", code="no_lines")
    return priced


# --- writing ----------------------------------------------------------------


def post_supplier_lines(
    *, entry, warehouse: Warehouse, lines: list[Line], actor=None
) -> list[StockMovement]:
    """The goods half of a purchase or a return, posted by the supplier's book.

    Must run inside the caller's transaction: the payables row and these lines
    are one event, and a return that would empty the shelf below zero takes
    the payables row down with it.
    """
    if entry.kind not in SUPPLIER_KINDS:
        raise StockError("Only a purchase or a return moves goods.", code="lines_not_allowed")
    _check_warehouse(entry.supplier.team, warehouse)
    locked = _lock([warehouse])[warehouse.pk]
    kind = StockMovementKind(entry.kind)
    sign = 1 if kind == StockMovementKind.PURCHASE else -1

    if sign < 0:
        _ensure_available(
            locked,
            {line.product.pk: line.quantity for line in _merged(lines)},
            entry.occurred_on,
        )

    return [
        _append(
            warehouse=locked,
            product=line.product,
            kind=kind,
            quantity=sign * line.quantity,
            occurred_on=entry.occurred_on,
            note=entry.description,
            supplier_entry=entry,
            unit_price=line.unit_price,
            cost=line.cost,
            currency=entry.currency,
            actor=actor,
        )
        for line in lines
    ]


@transaction.atomic
def write_off(
    *,
    warehouse: Warehouse,
    product,
    quantity,
    note: str = "",
    occurred_on: date | None = None,
    building=None,
    actor=None,
) -> StockMovement:
    """Goods that left without going anywhere: used on the job, broken, lost.

    Naming a ``building`` is what makes the goods count as that building's
    consumption against its material plan. Left out, they are simply gone —
    broken in the van, lost on the way.
    """
    _check_warehouse(warehouse.team, warehouse)
    _check_product(warehouse.team, product)
    if building is not None and building.team_id != warehouse.team_id:
        raise StockError("That building belongs to another team.", code="wrong_team")
    quantity = _validated_quantity(quantity)
    occurred_on = occurred_on or timezone.localdate()
    locked = _lock([warehouse])[warehouse.pk]
    _ensure_available(locked, {product.pk: quantity}, occurred_on)
    return _append(
        warehouse=locked,
        product=product,
        kind=StockMovementKind.WRITE_OFF,
        quantity=-quantity,
        occurred_on=occurred_on,
        note=note,
        building=building,
        actor=actor,
    )


@transaction.atomic
def transfer(
    *,
    source: Warehouse,
    destination: Warehouse,
    product,
    quantity,
    note: str = "",
    occurred_on: date | None = None,
    actor=None,
) -> tuple[StockMovement, StockMovement]:
    """Move goods from one warehouse to another: two rows, one event.

    Two rows rather than one row with two warehouses, so that each warehouse's
    count stays a plain sum of its own rows and never has to ask which side of
    a transfer it was on.
    """
    team = source.team
    _check_warehouse(team, source)
    _check_warehouse(team, destination)
    if source.pk == destination.pk:
        raise StockError("Goods move between two different warehouses.", code="same_warehouse")
    _check_product(team, product)
    quantity = _validated_quantity(quantity)
    occurred_on = occurred_on or timezone.localdate()

    locked = _lock([source, destination])
    _ensure_available(locked[source.pk], {product.pk: quantity}, occurred_on)
    departure = _append(
        warehouse=locked[source.pk],
        product=product,
        kind=StockMovementKind.TRANSFER_OUT,
        quantity=-quantity,
        occurred_on=occurred_on,
        note=note,
        actor=actor,
    )
    arrival = _append(
        warehouse=locked[destination.pk],
        product=product,
        kind=StockMovementKind.TRANSFER_IN,
        quantity=quantity,
        occurred_on=occurred_on,
        note=note,
        transfer_from=departure,
        actor=actor,
    )
    return departure, arrival


@transaction.atomic
def adjust(
    *,
    warehouse: Warehouse,
    product,
    counted,
    note: str = "",
    occurred_on: date | None = None,
    actor=None,
) -> StockMovement:
    """A stocktake: the shelf holds ``counted``, so post whatever makes the book agree.

    The caller says what they counted, not by how much the book is wrong — a
    person with a clipboard knows the first and would have to work out the
    second, and the book already knows its own side. This is also how goods
    that were there before anyone used the system get into it.
    """
    _check_warehouse(warehouse.team, warehouse)
    _check_product(warehouse.team, product)
    counted = _validated_quantity(counted, allow_zero=True)
    occurred_on = occurred_on or timezone.localdate()
    locked = _lock([warehouse])[warehouse.pk]
    # The count is what was on the shelf that day, so it is compared with the
    # book's count for that day — not today's, which would fold in everything
    # that moved since and post the wrong difference.
    difference = counted - _count_on(locked, product.pk, occurred_on)
    if difference == 0:
        raise StockError(
            "The count matches the book already; there is nothing to adjust.",
            code="nothing_to_adjust",
        )
    if difference > 0:
        # A surplus is goods arriving in the book, and new goods do not arrive
        # under a line the team has retired — the same rule a purchase keeps.
        # A shortfall stays open to an archived product: goods on the shelf
        # can always be found missing.
        _check_product(warehouse.team, product, receiving=True)
    if difference < 0:
        # A shortfall is a removal from that day onward, and must leave every
        # later day's count at zero or above, like any other removal.
        _ensure_available(locked, {product.pk: -difference}, occurred_on)
    return _append(
        warehouse=locked,
        product=product,
        kind=StockMovementKind.ADJUSTMENT,
        quantity=difference,
        occurred_on=occurred_on,
        note=note,
        actor=actor,
    )


@transaction.atomic
def reverse_movement(
    *,
    movement: StockMovement,
    actor=None,
    reason: str = "",
    occurred_on: date | None = None,
    via_source: bool = False,
    supplier_entry=None,
) -> StockMovement:
    """Undo a row by posting its opposite.

    A transfer is undone whole: reversing either half reverses both, since
    goods that left one yard and arrived nowhere are goods the book has lost.
    The reversal of the half it was asked about is returned.

    A purchase or a return line is refused unless the supplier's book is the
    caller (``via_source``): the goods and the debt were one event, and undoing
    only the goods would leave the team owing for cement it never received.

    Undoing goods that came *in* is refused like any other removal once they
    have been used — reversing a purchase whose cement is already in the
    foundation would leave the yard at minus forty bags.
    """
    locked = StockMovement.objects.select_for_update().get(pk=movement.pk)
    if locked.kind == StockMovementKind.REVERSAL:
        raise StockError("A reversal cannot itself be reversed.", code="already_reversal")
    if StockMovement.objects.filter(reverses=locked).exists():
        raise StockError("That movement has already been reversed.", code="already_reversed")
    if not via_source and locked.kind in SUPPLIER_KINDS:
        raise StockError(
            "These goods came on a supplier's invoice. Reverse the invoice on the "
            "supplier's page, which takes the goods back out as well.",
            code="reverse_at_source",
        )

    rows = [locked]
    if locked.kind == StockMovementKind.TRANSFER_OUT:
        rows.append(StockMovement.objects.select_for_update().get(transfer_from=locked))
    elif locked.kind == StockMovementKind.TRANSFER_IN:
        rows.insert(0, StockMovement.objects.select_for_update().get(pk=locked.transfer_from_id))

    occurred_on = occurred_on or timezone.localdate()
    warehouses = _lock([row.warehouse for row in rows])
    for warehouse in warehouses.values():
        # An archived yard was archived empty. A reversal putting goods back
        # into it is cement nobody can see; one taking goods out of it finds
        # nothing there anyway. Restore it first, either way.
        _check_warehouse(warehouse.team, warehouse)
    for row in rows:
        # A row that added goods takes them away again when reversed.
        if row.quantity > 0:
            _ensure_available(
                warehouses[row.warehouse_id], {row.product_id: row.quantity}, occurred_on
            )

    reversals = {
        row.pk: _append(
            warehouse=warehouses[row.warehouse_id],
            product=row.product,
            kind=StockMovementKind.REVERSAL,
            quantity=-row.quantity,
            occurred_on=occurred_on,
            note=f"Reversal of {row.get_kind_display().lower()}",
            supplier_entry=supplier_entry if row.kind in SUPPLIER_KINDS else None,
            unit_price=row.unit_price,
            cost=-row.cost if row.cost is not None else None,
            currency=row.currency,
            reverses=row,
            reversal_reason=reason,
            # Undoing a write-off gives the building its goods back, so the
            # reversal carries the tag the consumption report sums over.
            building_id=row.building_id,
            actor=actor,
        )
        for row in rows
    }
    return reversals[locked.pk]


def _append(
    *,
    warehouse: Warehouse,
    product,
    kind: str,
    quantity: Decimal,
    occurred_on: date | None = None,
    note: str = "",
    supplier_entry=None,
    unit_price: int | None = None,
    cost: int | None = None,
    currency: str = "",
    transfer_from: StockMovement | None = None,
    reverses: StockMovement | None = None,
    reversal_reason: str = "",
    building=None,
    building_id=None,
    actor=None,
) -> StockMovement:
    """The one place a stock row is written."""
    return StockMovement.objects.create(
        warehouse=warehouse,
        product=product,
        kind=kind,
        quantity=quantity,
        occurred_on=occurred_on or timezone.localdate(),
        note=(note or "")[:255],
        supplier_entry=supplier_entry,
        unit_price=unit_price,
        cost=cost,
        currency=currency or "",
        transfer_from=transfer_from,
        reverses=reverses,
        reversal_reason=reversal_reason,
        building_id=building.pk if building is not None else building_id,
        created_by=actor,
    )


# --- reading it back --------------------------------------------------------


def on_hand(warehouse: Warehouse, product) -> Decimal:
    """How much of one product one warehouse holds."""
    total = StockMovement.objects.filter(warehouse=warehouse, product=product).aggregate(
        total=Sum("quantity")
    )["total"]
    return total or Decimal(0)


def has_stock(warehouse: Warehouse) -> bool:
    """Whether a warehouse holds anything at all."""
    return (
        StockMovement.objects.in_warehouse(warehouse)
        .values("product")
        .annotate(total=Sum("quantity"))
        .exclude(total=0)
        .exists()
    )


def warehouse_stock(warehouse: Warehouse) -> list[dict]:
    """Every product one warehouse holds, with how much. Empty shelves left out."""
    from apps.products.models import Product

    totals = dict(
        StockMovement.objects.in_warehouse(warehouse)
        .values_list("product")
        .annotate(total=Sum("quantity"))
        .exclude(total=0)
    )
    products = Product.objects.filter(pk__in=totals).select_related("category")
    return [
        {"product": product, "quantity": totals[product.pk]}
        for product in sorted(products, key=lambda p: (p.sort_order, p.name))
    ]


def team_stock(team) -> list[dict]:
    """Every product the team holds anywhere: the total, and where it sits.

    One grouped query for the counts, one for the products and one for the
    warehouses, whatever the size of the team.
    """
    from apps.products.models import Product

    per_place: dict = defaultdict(dict)
    for product_id, warehouse_id, total in (
        StockMovement.objects.for_team(team)
        .values_list("product", "warehouse")
        .annotate(total=Sum("quantity"))
        .exclude(total=0)
    ):
        per_place[product_id][warehouse_id] = total

    products = Product.objects.filter(pk__in=per_place).select_related("category")
    warehouses = {
        w.pk: w for w in Warehouse.objects.filter(pk__in={w for p in per_place.values() for w in p})
    }
    rows = []
    for product in sorted(products, key=lambda p: (p.sort_order, p.name)):
        places = per_place[product.pk]
        rows.append(
            {
                "product": product,
                "quantity": sum(places.values(), Decimal(0)),
                "warehouses": [
                    {"warehouse": warehouses[wid], "quantity": qty}
                    for wid, qty in sorted(places.items(), key=lambda kv: warehouses[kv[0]].name)
                ],
            }
        )
    return rows


# --- rules ------------------------------------------------------------------


def _lock(warehouses) -> dict:
    """Lock warehouses in primary-key order, so two transfers never deadlock.

    The order that matters is the one the database takes the locks in, which
    is the query's ``ORDER BY`` — not any order the ids are held in here. The
    model's default ordering is by name, which only happened to be safe
    because names are unique per team; the explicit order does not depend on
    that staying true.
    """
    ids = {w.pk for w in warehouses}
    rows = Warehouse.objects.select_for_update().filter(pk__in=ids).order_by("pk")
    return {w.pk: w for w in rows}


def _ensure_available(warehouse: Warehouse, wanted: dict, on: date) -> None:
    """Refuse to take away more of any product than the warehouse holds.

    Held *on the day the goods leave, and on every day after it*. A write-off
    dated last Tuesday comes out of Tuesday's count and every count since;
    checking only today's total would let it through when the shelf was bare
    on Tuesday and filled on Wednesday, and the book would show minus forty
    bags for the days in between. So the lowest end-of-day count from ``on``
    onward is what has to cover it — today's total is the last of those, so
    the old check is still part of this one.
    """
    for product_id, quantity in wanted.items():
        available = _lowest_count_from(warehouse, product_id, on)
        if quantity > available:
            held = (
                f"holds {_plain(available)} of that"
                if on >= timezone.localdate()
                else f"held as little as {_plain(available)} of that from {on} on"
            )
            raise StockError(
                f"'{warehouse.name}' {held}, not {_plain(quantity)}.",
                code="insufficient_stock",
            )


def _count_on(warehouse: Warehouse, product_id, day: date) -> Decimal:
    """How much the book says was on the shelf at the end of ``day``."""
    total = StockMovement.objects.filter(
        warehouse=warehouse, product_id=product_id, occurred_on__lte=day
    ).aggregate(total=Sum("quantity"))["total"]
    return total or Decimal(0)


def _lowest_count_from(warehouse: Warehouse, product_id, day: date) -> Decimal:
    """The smallest end-of-day count on ``day`` or any day after it.

    Two queries: the count the day before, then one grouped row per later day
    with movement, walked forward. A day with no movement cannot be lower than
    the day before it, so skipping those loses nothing.
    """
    rows = StockMovement.objects.filter(warehouse=warehouse, product_id=product_id)
    running = rows.filter(occurred_on__lt=day).aggregate(total=Sum("quantity"))["total"]
    running = running or Decimal(0)
    daily = (
        rows.filter(occurred_on__gte=day)
        .values_list("occurred_on")
        .annotate(total=Sum("quantity"))
        .order_by("occurred_on")
    )

    lowest = None
    for moved_on, total in daily:
        if lowest is None and moved_on != day:
            # Nothing moved on ``day`` itself, so its count is yesterday's.
            lowest = running
        running += total
        lowest = running if lowest is None else min(lowest, running)
    return running if lowest is None else lowest


def _merged(lines: list[Line]) -> list[Line]:
    """One line per product, so an invoice listing cement twice is checked once."""
    merged: dict = {}
    for line in lines:
        if line.product.pk in merged:
            prior = merged[line.product.pk]
            merged[line.product.pk] = Line(prior.product, prior.quantity + line.quantity, 0)
        else:
            merged[line.product.pk] = line
    return list(merged.values())


def _check_warehouse(team, warehouse: Warehouse) -> None:
    if warehouse.team_id != team.pk:
        raise StockError("That warehouse belongs to another team.", code="wrong_team")
    if not warehouse.is_active:
        raise StockError(
            f"'{warehouse.name}' is archived. Restore it before moving goods through it.",
            code="warehouse_archived",
        )


def _check_product(team, product, *, receiving: bool = False) -> None:
    if product.team_id != team.pk:
        raise StockError("That product belongs to another team.", code="wrong_team")
    if product.unit in UNSTOCKABLE_UNITS:
        raise StockError(
            f"'{product.name}' is sold by the {product.get_unit_display().lower()}, which "
            "cannot sit in a warehouse.",
            code="not_stockable",
        )
    # Goods already on the shelf can still leave after their product is
    # archived; new goods cannot arrive under a line the team has retired.
    if receiving and not product.is_active:
        raise StockError(
            f"'{product.name}' is archived. Restore it before buying more.",
            code="product_archived",
        )


def _validated_quantity(value, *, allow_zero: bool = False) -> Decimal:
    try:
        quantity = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise StockError("A quantity is a number.", code="bad_quantity") from exc
    if not quantity.is_finite():
        raise StockError("A quantity is a number.", code="bad_quantity")
    if quantity != quantity.quantize(QUANTITY_STEP):
        raise StockError("A quantity has at most three decimal places.", code="bad_quantity")
    if quantity < 0 or (quantity == 0 and not allow_zero):
        raise StockError("Quantities are given as a positive number.", code="bad_quantity")
    if quantity > MAX_QUANTITY:
        raise StockError("That quantity is too large.", code="bad_quantity")
    return quantity.quantize(QUANTITY_STEP)


def _plain(quantity: Decimal) -> str:
    """``12.500`` reads as ``12.5`` in a refusal; the column's padding is not news."""
    return format(quantity.normalize(), "f")


__all__ = [
    "Line",
    "adjust",
    "has_stock",
    "on_hand",
    "post_supplier_lines",
    "price_lines",
    "reverse_movement",
    "team_stock",
    "transfer",
    "warehouse_stock",
    "write_off",
]
