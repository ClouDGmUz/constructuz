"""Everything that writes to what a team builds and sells.

Three groups of rules live here.

**Structure** — sites, buildings, layouts, homes. Nothing is deleted: a home
somebody bought has a contract pointing at it, and a building has homes and
consumed stock pointing at it. Archiving takes a row out of the pickers and is
refused while it would hide something still live — a site with standing
buildings, a building or a home with a contract or a hold on it.

**Selling** — a home is held (:func:`reserve_unit`) and sold (:func:`sell_unit`)
under a row lock on the home, so two managers pressing "sell" on flat 42 at the
same moment get one contract and one refusal. The partial unique indexes on
:class:`~apps.estate.models.Sale` and :class:`~apps.estate.models.Reservation`
are the backstop if anything ever skips the lock.

**Money is not kept here.** A sale writes an ordinary payment schedule into the
client ledger (:mod:`apps.crm.ledger`) and stops there. Posting instalments,
taking payments, reminders and the cashbox all work on that schedule already,
and none of them needs to know a flat is involved. Cancelling a sale cancels
what is still only a plan; charges already posted stay on the client's ledger,
because a cancelled contract is not the same as saying the billing never
happened — a refund or a credit is recorded there, deliberately, by a person.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.billing.models import add_months
from apps.crm import ledger
from apps.crm.models import Currency
from apps.crm.services import CrmError
from apps.warehouse.models import UNSTOCKABLE_UNITS

from .models import (
    AREA_STEP,
    NORM_PLACES,
    Building,
    BuildingStage,
    FloorRate,
    Layout,
    LayoutRoom,
    MaterialNorm,
    Reservation,
    RoomKind,
    Sale,
    Site,
    Unit,
    UnitKind,
    UnitStatus,
    list_price,
)

#: Basement levels: parking and storage sit below ground, numbered -1, -2, …
LOWEST_FLOOR = -5

#: Instalment plans longer than this are almost certainly a typo for days.
MAX_MONTHS = 240

NORM_STEP = Decimal(1).scaleb(-NORM_PLACES)


class EstateError(Exception):
    """A refusal about buildings, homes or sales, with a machine-readable code."""

    def __init__(self, message: str, *, code: str = "estate_error"):
        super().__init__(message)
        self.code = code


# --- sites ------------------------------------------------------------------

_SITE_TEXT = ("address", "region", "district", "note")


@transaction.atomic
def create_site(*, team, actor=None, name: str, **fields) -> Site:
    site = Site(team=team, name=_name(name, "A site"), created_by=actor)
    _set_text(site, fields, _SITE_TEXT)
    return _save_named(site, Site.objects.filter(team=team), "site")


@transaction.atomic
def update_site(*, site: Site, **fields) -> Site:
    if "name" in fields:
        site.name = _name(fields["name"], "A site")
    _set_text(site, fields, _SITE_TEXT)
    return _save_named(site, Site.objects.filter(team=site.team_id), "site")


@transaction.atomic
def archive_site(*, site: Site) -> Site:
    """Only a site with no standing buildings: archiving it would hide them all."""
    if site.is_archived:
        raise EstateError(f"'{site.name}' is already archived.", code="already_archived")
    if site.buildings.live().exists():
        raise EstateError(
            f"'{site.name}' still has buildings. Archive them first.", code="site_not_empty"
        )
    site.archived_at = timezone.now()
    site.save(update_fields=["archived_at", "updated_at"])
    return site


def restore_site(*, site: Site) -> Site:
    return _restore(site)


# --- buildings --------------------------------------------------------------

_BUILDING_TEXT = ("note",)


@transaction.atomic
def create_building(
    *,
    team,
    actor=None,
    site: Site,
    name: str,
    floors: int,
    stage: str = BuildingStage.PLANNED,
    starts_on: date | None = None,
    ends_on: date | None = None,
    price_per_m2: int = 0,
    currency: str = "UZS",
    warehouse=None,
    note: str = "",
) -> Building:
    _same_team(team, site, "site")
    if site.is_archived:
        raise EstateError(
            f"'{site.name}' is archived. Restore it before building on it.", code="site_archived"
        )
    if warehouse is not None:
        _same_team(team, warehouse, "warehouse")
    building = Building(
        team=team,
        site=site,
        name=_name(name, "A building"),
        floors=_floors(floors),
        stage=_choice(stage, BuildingStage, "stage"),
        starts_on=starts_on,
        ends_on=ends_on,
        price_per_m2=_rate(price_per_m2),
        currency=_currency(currency),
        warehouse=warehouse,
        note=note or "",
        created_by=actor,
    )
    _check_dates(building)
    return _save_named(building, Building.objects.filter(site=site), "building on this site")


@transaction.atomic
def update_building(*, building: Building, **fields) -> Building:
    """Change a building's details.

    ``floors`` cannot shrink below a home already on the top floor, and the
    currency is fixed once anything has been sold in it: the per-floor and
    per-home rates, and every contract, were written in that currency, and
    changing one field would silently re-denominate all of them.
    """
    if "name" in fields:
        building.name = _name(fields["name"], "A building")
    if "floors" in fields:
        floors = _floors(fields["floors"])
        top = building.units.order_by("-floor").values_list("floor", flat=True).first()
        if top is not None and top > floors:
            raise EstateError(
                f"There are homes on floor {top}; the building cannot have fewer floors.",
                code="floors_below_units",
            )
        building.floors = floors
    if "stage" in fields:
        building.stage = _choice(fields["stage"], BuildingStage, "stage")
    for field in ("starts_on", "ends_on"):
        if field in fields:
            setattr(building, field, fields[field])
    if "price_per_m2" in fields:
        building.price_per_m2 = _rate(fields["price_per_m2"])
    if "currency" in fields:
        currency = _currency(fields["currency"])
        if currency != building.currency and Sale.objects.filter(unit__building=building).exists():
            raise EstateError(
                "Homes in this building were sold in "
                f"{building.currency}; its currency can no longer change.",
                code="currency_locked",
            )
        building.currency = currency
    if "warehouse" in fields:
        if fields["warehouse"] is not None:
            _same_team(building.team, fields["warehouse"], "warehouse")
        building.warehouse = fields["warehouse"]
    _set_text(building, fields, _BUILDING_TEXT)
    _check_dates(building)
    return _save_named(building, Building.objects.filter(site=building.site_id), "building")


@transaction.atomic
def archive_building(*, building: Building) -> Building:
    if building.is_archived:
        raise EstateError(f"'{building.name}' is already archived.", code="already_archived")
    today = timezone.localdate()
    if (
        Sale.objects.active().filter(unit__building=building).exists()
        or Reservation.objects.open()
        .filter(unit__building=building, reserved_until__gte=today)
        .exists()
    ):
        raise EstateError(
            f"'{building.name}' has homes sold or held. A building people bought into "
            "stays on the list.",
            code="building_has_sales",
        )
    building.archived_at = timezone.now()
    building.save(update_fields=["archived_at", "updated_at"])
    return building


def restore_building(*, building: Building) -> Building:
    if building.site.is_archived:
        raise EstateError(
            f"'{building.site.name}' is archived. Restore the site first.", code="site_archived"
        )
    return _restore(building)


@transaction.atomic
def set_floor_rate(*, building: Building, floor: int, price_per_m2: int | None) -> FloorRate | None:
    """Price one floor apart from the building. ``None`` returns it to the building's rate."""
    _floor_in(building, floor)
    if price_per_m2 is None:
        FloorRate.objects.filter(building=building, floor=floor).delete()
        return None
    rate, _created = FloorRate.objects.update_or_create(
        building=building, floor=floor, defaults={"price_per_m2": _rate(price_per_m2)}
    )
    return rate


# --- layouts ----------------------------------------------------------------


@transaction.atomic
def create_layout(
    *,
    team,
    name: str,
    area,
    rooms_count: int = 1,
    note: str = "",
    rooms: list[dict] | None = None,
) -> Layout:
    layout = Layout(
        team=team,
        name=_name(name, "A layout"),
        area=_area(area),
        rooms_count=_count(rooms_count, "rooms_count"),
        note=note or "",
    )
    _save_named(layout, Layout.objects.filter(team=team), "layout")
    if rooms:
        _replace_rooms(layout, rooms)
    return layout


@transaction.atomic
def update_layout(*, layout: Layout, rooms: list[dict] | None = None, **fields) -> Layout:
    """Change a layout. A new ``area`` is not pushed into homes already built to it.

    A home's area is what was measured for that home; a layout drawing that is
    corrected later has no business restating flats somebody already signed
    for. The rooms, given, replace the old list whole — they are a description,
    and a description is sent as one piece.
    """
    if "name" in fields:
        layout.name = _name(fields["name"], "A layout")
    if "area" in fields:
        layout.area = _area(fields["area"])
    if "rooms_count" in fields:
        layout.rooms_count = _count(fields["rooms_count"], "rooms_count")
    if "note" in fields:
        layout.note = fields["note"] or ""
    _save_named(layout, Layout.objects.filter(team=layout.team_id), "layout")
    if rooms is not None:
        _replace_rooms(layout, rooms)
    return layout


@transaction.atomic
def archive_layout(*, layout: Layout) -> Layout:
    """Out of the pickers. Homes already built to it keep pointing at it."""
    if layout.is_archived:
        raise EstateError(f"'{layout.name}' is already archived.", code="already_archived")
    layout.archived_at = timezone.now()
    layout.save(update_fields=["archived_at", "updated_at"])
    return layout


def restore_layout(*, layout: Layout) -> Layout:
    return _restore(layout)


def _replace_rooms(layout: Layout, rooms: list[dict]) -> None:
    layout.rooms.all().delete()
    LayoutRoom.objects.bulk_create(
        [
            LayoutRoom(
                layout=layout,
                name=_name(room.get("name", ""), "A room"),
                kind=_choice(room.get("kind") or RoomKind.OTHER, RoomKind, "kind"),
                area=_area(room["area"]) if room.get("area") is not None else None,
                position=index,
            )
            for index, room in enumerate(rooms)
        ]
    )


# --- homes ------------------------------------------------------------------


@transaction.atomic
def create_unit(
    *,
    building: Building,
    floor: int,
    number: str,
    layout: Layout | None = None,
    area=None,
    rooms_count: int | None = None,
    position: int = 0,
    kind: str = UnitKind.APARTMENT,
    price_per_m2: int | None = None,
    withheld: bool = False,
    note: str = "",
) -> Unit:
    """One home. Area and room count default to the layout's."""
    _assert_building_open(building)
    _floor_in(building, floor)
    if layout is not None:
        _check_layout(building.team, layout)
    if area is None:
        if layout is None:
            raise EstateError(
                "A home needs an area, or a layout to take it from.", code="area_required"
            )
        area = layout.area
    unit = Unit(
        team_id=building.team_id,
        building=building,
        floor=floor,
        position=_count(position, "position"),
        number=_number(number),
        kind=_choice(kind, UnitKind, "kind"),
        layout=layout,
        area=_area(area),
        rooms_count=_count(
            rooms_count if rooms_count is not None else (layout.rooms_count if layout else 0),
            "rooms_count",
        ),
        price_per_m2=_rate(price_per_m2) if price_per_m2 is not None else None,
        withheld=bool(withheld),
        note=note or "",
    )
    return _save_unit(unit)


@transaction.atomic
def update_unit(*, unit: Unit, **fields) -> Unit:
    """Correct a home. A signed contract keeps the area and price it was signed at."""
    unit = _lock(unit)
    if "floor" in fields:
        _floor_in(unit.building, fields["floor"])
        unit.floor = fields["floor"]
    if "position" in fields:
        unit.position = _count(fields["position"], "position")
    if "number" in fields:
        unit.number = _number(fields["number"])
    if "kind" in fields:
        unit.kind = _choice(fields["kind"], UnitKind, "kind")
    if "layout" in fields:
        if fields["layout"] is not None and fields["layout"].pk != unit.layout_id:
            _check_layout(unit.team, fields["layout"])
        unit.layout = fields["layout"]
    if "area" in fields:
        unit.area = _area(fields["area"])
    if "rooms_count" in fields:
        unit.rooms_count = _count(fields["rooms_count"], "rooms_count")
    if "price_per_m2" in fields:
        value = fields["price_per_m2"]
        unit.price_per_m2 = _rate(value) if value is not None else None
    if "note" in fields:
        unit.note = fields["note"] or ""
    if "withheld" in fields and bool(fields["withheld"]) != unit.withheld:
        if fields["withheld"] and status_of(unit) != UnitStatus.OPEN:
            raise EstateError(
                "A home that is sold or held cannot be taken off the market.",
                code="unit_not_open",
            )
        unit.withheld = bool(fields["withheld"])
    return _save_unit(unit)


@transaction.atomic
def archive_unit(*, unit: Unit) -> Unit:
    unit = _lock(unit)
    if unit.is_archived:
        raise EstateError(f"Home {unit.number} is already archived.", code="already_archived")
    if status_of(unit) in (UnitStatus.SOLD, UnitStatus.RESERVED):
        raise EstateError(
            f"Home {unit.number} is sold or held. Cancel that first.", code="unit_not_open"
        )
    unit.archived_at = timezone.now()
    unit.save(update_fields=["archived_at", "updated_at"])
    return unit


def restore_unit(*, unit: Unit) -> Unit:
    return _restore(unit)


@transaction.atomic
def generate_units(
    *,
    building: Building,
    floor_from: int,
    floor_to: int,
    layouts: list[Layout | None],
    numbering: str = "sequential",
    start_number: int = 1,
    kind: str = UnitKind.APARTMENT,
) -> list[Unit]:
    """Lay out a block in one call: every floor in the range gets one home per layout.

    ``layouts`` is one floor read left to right — ``[A, B, B, A]`` is four
    homes a floor. ``sequential`` numbers them 1, 2, 3 … up the building from
    ``start_number``; ``by_floor`` numbers them 101, 102 … 901, 902, the way a
    hotel does. A number the building already has is skipped rather than
    refused, so a block half-entered by hand can be finished with this.

    Nobody types thirty-six flats in one at a time, and a screen that makes
    them will not be used.
    """
    _assert_building_open(building)
    if floor_to < floor_from:
        raise EstateError("The last floor is at or above the first.", code="bad_range")
    _floor_in(building, floor_from)
    _floor_in(building, floor_to)
    if not layouts:
        raise EstateError("Give at least one layout for a floor.", code="layouts_required")
    if len(layouts) > 50:
        raise EstateError("At most 50 homes a floor.", code="too_many_units")
    if numbering not in ("sequential", "by_floor"):
        raise EstateError("Numbering is 'sequential' or 'by_floor'.", code="bad_numbering")
    for layout in {layout.pk: layout for layout in layouts if layout is not None}.values():
        _check_layout(building.team, layout)
    if any(layout is None for layout in layouts):
        raise EstateError("Every position on a floor needs a layout.", code="layouts_required")

    kind = _choice(kind, UnitKind, "kind")
    taken = set(Unit.objects.filter(building=building).values_list("number", flat=True))
    counter = start_number
    created = []
    for floor in range(floor_from, floor_to + 1):
        for position, layout in enumerate(layouts, start=1):
            if numbering == "by_floor":
                number = f"{floor}{position:02d}" if floor > 0 else f"B{-floor}{position:02d}"
            else:
                number = str(counter)
                counter += 1
            if number in taken:
                continue
            created.append(
                Unit(
                    team_id=building.team_id,
                    building=building,
                    floor=floor,
                    position=position,
                    number=number,
                    kind=kind,
                    layout=layout,
                    area=layout.area,
                    rooms_count=layout.rooms_count,
                )
            )
    return Unit.objects.bulk_create(created)


def status_of(unit: Unit, today: date | None = None) -> str:
    """One home's status, derived the same way the listings derive it."""
    return Unit.objects.with_status(today).values_list("status", flat=True).get(pk=unit.pk)


# --- selling ----------------------------------------------------------------


@transaction.atomic
def reserve_unit(
    *, unit: Unit, client, reserved_until: date, actor=None, note: str = ""
) -> Reservation:
    """Hold a home for a client until a date, inclusive."""
    unit = _lock(unit)
    _check_client(unit, client)
    today = timezone.localdate()
    if reserved_until < today:
        raise EstateError("A reservation runs until today or later.", code="bad_date")
    _assert_sellable(unit, client, today)

    # A hold that ran out still occupies the unique index; close it, since
    # the whole point of an expiry is that the home is free again.
    Reservation.objects.open().filter(unit=unit, reserved_until__lt=today).update(
        cancelled_at=timezone.now(), updated_at=timezone.now()
    )
    existing = Reservation.objects.open().filter(unit=unit).first()
    if existing is not None:
        # Same client again: extend rather than refuse. Anyone else was
        # refused by _assert_sellable above.
        existing.reserved_until = reserved_until
        existing.note = (note or existing.note)[:255]
        existing.save(update_fields=["reserved_until", "note", "updated_at"])
        return existing
    return Reservation.objects.create(
        team_id=unit.team_id,
        unit=unit,
        client=client,
        reserved_until=reserved_until,
        note=(note or "")[:255],
        created_by=actor,
    )


@transaction.atomic
def cancel_reservation(*, reservation: Reservation) -> Reservation:
    reservation = Reservation.objects.select_for_update().get(pk=reservation.pk)
    if reservation.cancelled_at is not None:
        raise EstateError("That reservation is already cancelled.", code="already_cancelled")
    if reservation.sale_id is not None:
        raise EstateError(
            "That reservation became a sale. Cancel the sale instead.", code="already_sold"
        )
    reservation.cancelled_at = timezone.now()
    reservation.save(update_fields=["cancelled_at", "updated_at"])
    return reservation


@transaction.atomic
def sell_unit(
    *,
    unit: Unit,
    client,
    actor=None,
    signed_on: date | None = None,
    discount: int = 0,
    down_payment: int = 0,
    months: int = 0,
    first_due_on: date | None = None,
    number: str = "",
    note: str = "",
) -> Sale:
    """Sign a contract for a home and write its payment plan into the client ledger.

    The price is the home's area times its rate today, less ``discount``.
    ``down_payment`` falls due on the day of signing; the rest is spread over
    ``months`` monthly instalments from ``first_due_on`` (a month after
    signing by default), the last one absorbing the rounding so the plan adds
    back to exactly the price. ``months = 0`` is a sale paid whole on the day.

    A home held for this client is sold through the hold, which is then marked
    as having become this sale. One held for anybody else is refused.
    """
    unit = _lock(unit)
    _check_client(unit, client)
    today = timezone.localdate()
    signed_on = signed_on or today
    _assert_sellable(unit, client, today)

    rate = Unit.objects.with_status(today).values_list("effective_rate", flat=True).get(pk=unit.pk)
    if not rate:
        raise EstateError(
            "This home has no price per square metre. Set one on the building, the floor "
            "or the home first.",
            code="no_price",
        )
    full = list_price(unit.area, rate)
    discount = _money(discount, "discount", allow_zero=True)
    if discount >= full:
        raise EstateError("The discount leaves nothing to pay.", code="bad_discount")
    price = full - discount
    down_payment = _money(down_payment, "down_payment", allow_zero=True)
    months = _count(months, "months")
    if months > MAX_MONTHS:
        raise EstateError(f"At most {MAX_MONTHS} monthly instalments.", code="bad_months")

    if months == 0:
        if down_payment not in (0, price):
            raise EstateError(
                "A sale paid whole has no separate down payment.", code="bad_down_payment"
            )
        plan = [(signed_on, price, "")]
    else:
        if down_payment >= price:
            raise EstateError(
                "The down payment covers the price; there is nothing left to spread. "
                "Sell with months = 0 instead.",
                code="bad_down_payment",
            )
        if first_due_on is not None and (
            first_due_on < signed_on or (down_payment and first_due_on == signed_on)
        ):
            raise EstateError(
                "The first instalment falls after the day of signing.", code="bad_date"
            )
        # Months are counted from one anchor each time, never from the previous
        # date: a contract signed on 31 January is due on the 28th in February
        # and back on the 31st in March, not stuck on the 28th for two years.
        # With no first date given, the anchor is the signing day itself.
        anchor, offset = (first_due_on, 0) if first_due_on else (signed_on, 1)
        remaining = price - down_payment
        base, remainder = divmod(remaining, months)
        if base <= 0:
            raise EstateError(
                "What is left after the down payment is too small to split over that "
                "many months.",
                code="amount_too_small",
            )
        # The last instalment absorbs the rounding, so the plan adds back to
        # exactly the price — the same rule the ledger's own generator keeps.
        plan = [(signed_on, down_payment, "Down payment")] if down_payment else []
        plan += [
            (add_months(anchor, offset + k), base + (remainder if k == months - 1 else 0), "")
            for k in range(months)
        ]

    number = (number or "").strip()
    if number and Sale.objects.filter(team_id=unit.team_id, number=number).exists():
        raise EstateError(
            f"Contract number {number} is already used on this team.", code="duplicate_number"
        )

    building = unit.building
    try:
        schedule = ledger.create_schedule(
            client=client,
            actor=actor,
            starts_on=signed_on,
            ends_on=plan[-1][0],
            currency=building.currency,
            title=f"{building.site.name}, {building.name}, No. {unit.number}"[:200],
            note=f"Contract {number}" if number else "",
        )
        for due_on, amount, label in plan:
            ledger.add_installment(schedule=schedule, due_on=due_on, amount=amount, note=label)
    except CrmError as exc:
        raise EstateError(str(exc), code=exc.code) from exc

    sale = Sale(
        team_id=unit.team_id,
        unit=unit,
        client=client,
        number=number,
        signed_on=signed_on,
        area=unit.area,
        price_per_m2=rate,
        list_price=full,
        discount=discount,
        price=price,
        currency=building.currency,
        down_payment=down_payment if months else 0,
        months=months,
        schedule=schedule,
        note=note or "",
        created_by=actor,
    )
    try:
        with transaction.atomic():
            sale.save()
    except IntegrityError as exc:
        if "unique_sale_number_per_team" in str(exc) or "estate_sale.number" in str(exc):
            raise EstateError(
                f"Contract number {number} is already used on this team.",
                code="duplicate_number",
            ) from exc
        raise

    Reservation.objects.open().filter(unit=unit, client=client).update(
        sale=sale, updated_at=timezone.now()
    )
    return sale


@transaction.atomic
def cancel_sale(*, sale: Sale, actor=None, reason: str = "") -> Sale:
    """Call a contract off and put the home back on the market.

    What is still only planned is cancelled with the schedule. Charges already
    posted, and payments already taken, stay on the client's ledger exactly as
    they are: returning money is a refund or a credit recorded there, and the
    amount of it is a decision this function has no business guessing.
    """
    sale = Sale.objects.select_for_update().select_related("schedule").get(pk=sale.pk)
    if sale.is_cancelled:
        raise EstateError("That sale is already cancelled.", code="already_cancelled")
    if not sale.schedule.is_cancelled:
        ledger.cancel_schedule(schedule=sale.schedule, actor=actor)
    sale.cancelled_at = timezone.now()
    sale.cancelled_by = actor
    sale.cancel_reason = (reason or "")[:255]
    sale.save(update_fields=["cancelled_at", "cancelled_by", "cancel_reason", "updated_at"])
    return sale


# --- material norms ---------------------------------------------------------


@transaction.atomic
def set_norm(
    *,
    product,
    quantity,
    layout: Layout | None = None,
    building: Building | None = None,
    note: str = "",
) -> MaterialNorm | None:
    """Plan ``quantity`` of a product per home of a layout, or once for a building.

    Zero removes the line. A norm is a plan, and a plan is meant to be edited,
    unlike the stock book it is later compared against.
    """
    target = layout if layout is not None else building
    if (layout is None) == (building is None):
        raise EstateError("A norm belongs to a layout or a building.", code="bad_target")
    team_id = target.team_id
    if product.team_id != team_id:
        raise EstateError("That product belongs to another team.", code="foreign_product")
    if product.unit in UNSTOCKABLE_UNITS:
        raise EstateError(
            f"'{product.name}' is sold by the {product.get_unit_display().lower()} and is "
            "not a material.",
            code="not_stockable",
        )
    quantity = _quantity(quantity)
    lookup = {"layout": layout} if layout is not None else {"building": building}
    if quantity == 0:
        MaterialNorm.objects.filter(product=product, **lookup).delete()
        return None
    norm, _created = MaterialNorm.objects.update_or_create(
        product=product,
        **lookup,
        defaults={"team_id": team_id, "quantity": quantity, "note": (note or "")[:255]},
    )
    return norm


# --- rules ------------------------------------------------------------------


def _lock(unit: Unit) -> Unit:
    return Unit.objects.select_for_update().select_related("building__site").get(pk=unit.pk)


def _assert_sellable(unit: Unit, client, today: date) -> None:
    if unit.is_archived:
        raise EstateError(f"Home {unit.number} is archived.", code="unit_archived")
    if unit.building.is_archived:
        raise EstateError(f"'{unit.building.name}' is archived.", code="building_archived")
    status = status_of(unit, today)
    if status == UnitStatus.WITHHELD:
        raise EstateError(f"Home {unit.number} is not for sale.", code="unit_unavailable")
    if status == UnitStatus.SOLD:
        raise EstateError(f"Home {unit.number} is already sold.", code="unit_unavailable")
    if status == UnitStatus.RESERVED:
        held_by_other = (
            Reservation.objects.open()
            .filter(unit=unit, reserved_until__gte=today)
            .exclude(client=client)
            .exists()
        )
        if held_by_other:
            raise EstateError(
                f"Home {unit.number} is held for another client.", code="unit_unavailable"
            )


def _check_client(unit: Unit, client) -> None:
    if client.team_id != unit.team_id:
        raise EstateError("That client belongs to another team.", code="foreign_client")
    if client.archived_at is not None:
        raise EstateError(
            "That client is archived. Restore them before selling to them.",
            code="client_archived",
        )


def _check_layout(team, layout: Layout) -> None:
    if layout.team_id != _pk(team):
        raise EstateError("That layout belongs to another team.", code="foreign_layout")
    if layout.is_archived:
        raise EstateError(f"'{layout.name}' is archived.", code="layout_archived")


def _assert_building_open(building: Building) -> None:
    if building.is_archived:
        raise EstateError(
            f"'{building.name}' is archived. Restore it first.", code="building_archived"
        )


def _floor_in(building: Building, floor) -> None:
    if not isinstance(floor, int) or isinstance(floor, bool):
        raise EstateError("A floor is a whole number.", code="bad_floor")
    # No floor 0: the ground floor is the first, and basements count down
    # from -1, the way the numbers are written on a lift panel here.
    if floor == 0 or floor < LOWEST_FLOOR or floor > building.floors:
        raise EstateError(
            f"'{building.name}' has floors 1 to {building.floors}, and basements "
            f"-1 to {LOWEST_FLOOR}.",
            code="bad_floor",
        )


def _same_team(team, obj, what: str) -> None:
    if obj.team_id != _pk(team):
        raise EstateError(f"That {what} belongs to another team.", code=f"foreign_{what}")


def _pk(team):
    return getattr(team, "pk", team)


def _check_dates(building: Building) -> None:
    if building.starts_on and building.ends_on and building.ends_on < building.starts_on:
        raise EstateError("A building is finished on or after it is started.", code="bad_range")


def _restore(obj):
    if obj.archived_at is None:
        raise EstateError("That is not archived.", code="not_archived")
    obj.archived_at = None
    obj.save(update_fields=["archived_at", "updated_at"])
    return obj


def _save_named(obj, siblings, what: str):
    """Save, refusing a name the parent already uses — readably, and again if two race."""
    message = f"Another {what} already has that name. It may be one that was archived."
    if siblings.exclude(pk=obj.pk).filter(name__iexact=obj.name).exists():
        raise EstateError(message, code="duplicate_name")
    try:
        with transaction.atomic():
            obj.save()
    except IntegrityError as exc:
        if "unique_" in str(exc) or ".name" in str(exc):
            raise EstateError(message, code="duplicate_name") from exc
        raise
    return obj


def _save_unit(unit: Unit) -> Unit:
    message = f"'{unit.building.name}' already has a home numbered {unit.number}."
    if (
        Unit.objects.filter(building=unit.building_id, number=unit.number)
        .exclude(pk=unit.pk)
        .exists()
    ):
        raise EstateError(message, code="duplicate_number")
    try:
        with transaction.atomic():
            unit.save()
    except IntegrityError as exc:
        if "unique_unit_number" in str(exc) or "estate_unit.number" in str(exc):
            raise EstateError(message, code="duplicate_number") from exc
        raise
    return unit


def _set_text(obj, fields: dict, names) -> None:
    for field in names:
        if field in fields:
            value = fields[field] or ""
            setattr(obj, field, value if field == "note" else value.strip())


def _name(value, what: str) -> str:
    value = (value or "").strip()
    if not value:
        raise EstateError(f"{what} needs a name.", code="name_required")
    return value


def _number(value) -> str:
    value = str(value or "").strip()
    if not value:
        raise EstateError("A home needs a number.", code="number_required")
    return value


def _choice(value, choices, field: str) -> str:
    if value not in choices.values:
        raise EstateError(f"Unknown {field} '{value}'.", code=f"bad_{field}")
    return value


def _floors(value) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 200:
        raise EstateError("A building has between 1 and 200 floors.", code="bad_floors")
    return value


def _count(value, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise EstateError(f"'{field}' is a whole number, zero or more.", code=f"bad_{field}")
    return value


def _rate(value) -> int:
    return _money(value, "price_per_m2", allow_zero=True)


def _money(value, field: str, *, allow_zero: bool) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EstateError("Amounts are whole minor units.", code="bad_amount")
    if value < 0 or (value == 0 and not allow_zero):
        raise EstateError(f"'{field}' cannot be negative.", code="bad_amount")
    return value


def _currency(value) -> str:
    code = str(value or "").upper()
    if code not in Currency.values:
        raise EstateError(f"Unknown currency '{value}'.", code="bad_currency")
    return code


def _decimal(value, step: Decimal, what: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise EstateError(f"{what} is a number.", code="bad_quantity") from exc
    if not number.is_finite() or number != number.quantize(step):
        raise EstateError(f"{what} has too many decimal places.", code="bad_quantity")
    return number.quantize(step)


def _area(value) -> Decimal:
    area = _decimal(value, AREA_STEP, "An area")
    if area <= 0 or area > Decimal("9999999"):
        raise EstateError("An area is a positive number of square metres.", code="bad_area")
    return area


def _quantity(value) -> Decimal:
    quantity = _decimal(value, NORM_STEP, "A quantity")
    if quantity < 0 or quantity > Decimal("99999999999"):
        raise EstateError("A quantity is zero or more.", code="bad_quantity")
    return quantity


__all__ = [
    "EstateError",
    "archive_building",
    "archive_layout",
    "archive_site",
    "archive_unit",
    "cancel_reservation",
    "cancel_sale",
    "create_building",
    "create_layout",
    "create_site",
    "create_unit",
    "generate_units",
    "reserve_unit",
    "restore_building",
    "restore_layout",
    "restore_site",
    "restore_unit",
    "sell_unit",
    "set_floor_rate",
    "set_norm",
    "status_of",
    "update_building",
    "update_layout",
    "update_site",
    "update_unit",
]
