"""What a team builds, and who each home is sold to.

The shape of the module:

``Site``
    A residential complex or a sector — "Sector 1" — holding the buildings put
    up on it. A place, not a project plan: dates and prices live on the
    buildings, because two blocks on one site are rarely started together.

``Building``
    One block: its floors, the construction stage it is at, and the price of a
    square metre in it. Optionally the site warehouse its materials sit in.

``FloorRate``
    A price per square metre for one floor of one building, where it differs
    from the building's — higher floors, or a ground floor with shop fronts.

``Layout`` / ``LayoutRoom``
    A floor-plan type many homes share: "2 rooms, 65 m²". Its rooms are a
    description (kitchen 12 m², bedroom 16 m²), not something sold on their
    own. Material norms hang off the layout, so a block of forty identical
    flats is planned once, not forty times.

``Unit``
    One home (or shop, or parking space) in a building: floor, number, area,
    layout. **Its sale status is derived, never stored** — see
    :meth:`UnitQuerySet.with_status`. A stored status is a status that says
    "reserved" the morning after the reservation ran out.

``Reservation``
    A home held for a client until a date. It stops counting the day after
    that date on its own; no cron has to notice.

``Sale``
    The contract: which home, which client, at what price, and the payment
    schedule in the client ledger that the price is paid through. The area
    and the rate are *snapshots* — changing a building's price next month
    never moves a contract somebody already signed.

``MaterialNorm``
    How much of one stock product one layout or one building is planned to
    use. A plan, like a payment schedule: what was actually used is the stock
    book's write-offs tagged with the building.

Money is integer minor units, as everywhere (:mod:`apps.billing.money`), and a
building is priced in exactly one currency. Areas are decimals with two places:
a flat is 64.35 m², and a float would sell it as 64.349999.

Every row carries its team directly, even where it could be reached through a
parent. Units never move between buildings, so the copy cannot drift, and it
lets every listing and the paywall scope on one indexed column.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db import models
from django.db.models import Case, Exists, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.core.models import BaseModel
from apps.crm.models import Currency

#: Two places: 64.35 m².
AREA_PLACES = 2
AREA_STEP = Decimal("0.01")

#: Norm quantities keep the stock book's precision, so a plan and a write-off
#: are compared without rounding either.
NORM_PLACES = 3


def list_price(area: Decimal, rate: int) -> int:
    """Area times the price of a square metre, rounded half-up to a minor unit once."""
    return int((Decimal(area) * rate).quantize(Decimal(1), rounding=ROUND_HALF_UP))


# --- sites and buildings ----------------------------------------------------


class SiteQuerySet(models.QuerySet):
    def for_team(self, team):
        return self.filter(team=team)

    def live(self):
        return self.filter(archived_at__isnull=True)

    def archived(self):
        return self.filter(archived_at__isnull=False)


class Site(BaseModel):
    """A sector or residential complex: where a team's buildings stand."""

    team = models.ForeignKey("teams.Team", related_name="sites", on_delete=models.CASCADE)
    name = models.CharField(_("name"), max_length=120)
    address = models.CharField(_("address"), max_length=255, blank=True)
    region = models.CharField(_("region"), max_length=120, blank=True)
    district = models.CharField(_("district"), max_length=120, blank=True)
    note = models.TextField(_("note"), blank=True)

    archived_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="sites_created",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    objects = SiteQuerySet.as_manager()

    class Meta:
        verbose_name = _("site")
        verbose_name_plural = _("sites")
        ordering = ["name"]
        constraints = [
            # Archived rows included: restoring one must not collide with a new
            # site that took its name in the meantime.
            models.UniqueConstraint(fields=["team", "name"], name="unique_site_name_per_team"),
        ]
        indexes = [
            models.Index(fields=["team", "archived_at", "name"], name="estate_site_team_live"),
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None


class BuildingStage(models.TextChoices):
    PLANNED = "planned", _("Planned")
    CONSTRUCTION = "construction", _("Under construction")
    COMPLETED = "completed", _("Completed")


class BuildingQuerySet(models.QuerySet):
    def for_team(self, team):
        return self.filter(team=team)

    def live(self):
        return self.filter(archived_at__isnull=True)

    def archived(self):
        return self.filter(archived_at__isnull=False)


class Building(BaseModel):
    """One block on a site.

    ``price_per_m2`` is the building's default rate, in minor units of
    ``currency``. A floor may override it (:class:`FloorRate`), and so may a
    single home. There is one currency per building because there is no
    exchange rate in this system: a block priced partly in so'm and partly in
    dollars has no total.
    """

    team = models.ForeignKey("teams.Team", related_name="buildings", on_delete=models.CASCADE)
    site = models.ForeignKey(Site, related_name="buildings", on_delete=models.PROTECT)
    name = models.CharField(_("name"), max_length=120)
    floors = models.PositiveSmallIntegerField(_("floors"))
    stage = models.CharField(
        max_length=16, choices=BuildingStage.choices, default=BuildingStage.PLANNED
    )
    starts_on = models.DateField(_("planned start"), null=True, blank=True)
    ends_on = models.DateField(_("planned completion"), null=True, blank=True)

    price_per_m2 = models.BigIntegerField(
        _("price per m²"), default=0, help_text="Minor units of `currency`."
    )
    currency = models.CharField(max_length=3, choices=Currency.choices, default=Currency.UZS)

    # Where this block's materials are kept, if it has a container of its own.
    # Informational: stock is consumed by tagging a write-off with the
    # building, whichever warehouse the goods left from.
    warehouse = models.ForeignKey(
        "warehouse.Warehouse",
        related_name="buildings",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    note = models.TextField(_("note"), blank=True)

    archived_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="buildings_created",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    objects = BuildingQuerySet.as_manager()

    class Meta:
        verbose_name = _("building")
        verbose_name_plural = _("buildings")
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["site", "name"], name="unique_building_name_per_site"),
            models.CheckConstraint(condition=Q(floors__gte=1), name="building_has_floors"),
            models.CheckConstraint(
                condition=Q(price_per_m2__gte=0), name="building_rate_not_negative"
            ),
            models.CheckConstraint(
                condition=Q(ends_on__isnull=True)
                | Q(starts_on__isnull=True)
                | Q(ends_on__gte=models.F("starts_on")),
                name="building_dates_ordered",
            ),
        ]
        indexes = [
            models.Index(fields=["team", "archived_at", "name"], name="estate_building_team_live"),
        ]

    def __str__(self) -> str:
        return f"{self.site} / {self.name}"

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None


class FloorRate(BaseModel):
    """The price of a square metre on one floor, where it differs from the building's."""

    building = models.ForeignKey(Building, related_name="floor_rates", on_delete=models.CASCADE)
    floor = models.SmallIntegerField(_("floor"))
    price_per_m2 = models.BigIntegerField(_("price per m²"))

    class Meta:
        verbose_name = _("floor rate")
        verbose_name_plural = _("floor rates")
        ordering = ["floor"]
        constraints = [
            models.UniqueConstraint(fields=["building", "floor"], name="one_rate_per_floor"),
            models.CheckConstraint(
                condition=Q(price_per_m2__gte=0), name="floor_rate_not_negative"
            ),
        ]

    @property
    def team(self):
        return self.building.team


# --- layouts ------------------------------------------------------------------


class LayoutQuerySet(models.QuerySet):
    def for_team(self, team):
        return self.filter(team=team)

    def live(self):
        return self.filter(archived_at__isnull=True)

    def archived(self):
        return self.filter(archived_at__isnull=False)


class Layout(BaseModel):
    """A floor-plan type: "2 rooms, 65 m²", shared by every home built to it."""

    team = models.ForeignKey("teams.Team", related_name="layouts", on_delete=models.CASCADE)
    name = models.CharField(_("name"), max_length=120)
    rooms_count = models.PositiveSmallIntegerField(_("rooms"), default=1)
    area = models.DecimalField(_("area, m²"), max_digits=9, decimal_places=AREA_PLACES)
    note = models.TextField(_("note"), blank=True)

    archived_at = models.DateTimeField(null=True, blank=True)

    objects = LayoutQuerySet.as_manager()

    class Meta:
        verbose_name = _("layout")
        verbose_name_plural = _("layouts")
        ordering = ["rooms_count", "area", "name"]
        constraints = [
            models.UniqueConstraint(fields=["team", "name"], name="unique_layout_name_per_team"),
            models.CheckConstraint(condition=Q(area__gt=0), name="layout_area_positive"),
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None


class RoomKind(models.TextChoices):
    LIVING = "living", _("Living room")
    BEDROOM = "bedroom", _("Bedroom")
    KITCHEN = "kitchen", _("Kitchen")
    BATHROOM = "bathroom", _("Bathroom")
    BALCONY = "balcony", _("Balcony")
    HALL = "hall", _("Hall")
    STORAGE = "storage", _("Storage")
    OTHER = "other", _("Other")


class LayoutRoom(BaseModel):
    """One room of a layout. Descriptive: only the whole home is sold."""

    layout = models.ForeignKey(Layout, related_name="rooms", on_delete=models.CASCADE)
    name = models.CharField(_("name"), max_length=80)
    kind = models.CharField(max_length=16, choices=RoomKind.choices, default=RoomKind.OTHER)
    area = models.DecimalField(
        _("area, m²"), max_digits=9, decimal_places=AREA_PLACES, null=True, blank=True
    )
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        verbose_name = _("room")
        verbose_name_plural = _("rooms")
        ordering = ["position", "name"]


# --- homes ------------------------------------------------------------------


class UnitKind(models.TextChoices):
    APARTMENT = "apartment", _("Apartment")
    COMMERCIAL = "commercial", _("Commercial")
    PARKING = "parking", _("Parking space")
    STORAGE = "storage", _("Storage room")


class UnitStatus(models.TextChoices):
    """Where a home stands. Derived on every read, never written to a column."""

    OPEN = "open", _("Open for sale")
    RESERVED = "reserved", _("Reserved")
    SOLD = "sold", _("Sold")
    WITHHELD = "withheld", _("Not for sale")


class UnitQuerySet(models.QuerySet):
    def for_team(self, team):
        return self.filter(team=team)

    def live(self):
        return self.filter(archived_at__isnull=True)

    def archived(self):
        return self.filter(archived_at__isnull=False)

    def with_status(self, today=None):
        """Annotate ``status`` — and ``effective_rate`` — in the same query.

        Sold beats reserved beats open; a withheld home is withheld whatever
        else is true of it. A reservation counts through its ``reserved_until``
        day and stops counting the day after, so an expired hold needs no job
        to release it.
        """
        today = today or timezone.localdate()
        sold = Sale.objects.filter(unit=OuterRef("pk"), cancelled_at__isnull=True)
        held = Reservation.objects.open().filter(unit=OuterRef("pk"), reserved_until__gte=today)
        floor_rate = FloorRate.objects.filter(
            building=OuterRef("building"), floor=OuterRef("floor")
        ).values("price_per_m2")[:1]
        return self.annotate(
            status=Case(
                When(withheld=True, then=Value(UnitStatus.WITHHELD.value)),
                When(Exists(sold), then=Value(UnitStatus.SOLD.value)),
                When(Exists(held), then=Value(UnitStatus.RESERVED.value)),
                default=Value(UnitStatus.OPEN.value),
                output_field=models.CharField(),
            ),
            effective_rate=Coalesce("price_per_m2", Subquery(floor_rate), "building__price_per_m2"),
        )


class Unit(BaseModel):
    """One home in a building — or a shop, or a parking space.

    ``area`` starts as the layout's and may be changed for the one home that
    was built differently. ``price_per_m2`` is null unless this home is priced
    apart from its floor and building. ``position`` orders homes along a floor
    on the chessboard; ``number`` is what is painted on the door.
    """

    team = models.ForeignKey("teams.Team", related_name="units", on_delete=models.CASCADE)
    building = models.ForeignKey(Building, related_name="units", on_delete=models.PROTECT)
    floor = models.SmallIntegerField(_("floor"))
    position = models.PositiveSmallIntegerField(_("position on floor"), default=0)
    number = models.CharField(_("number"), max_length=20)
    kind = models.CharField(max_length=16, choices=UnitKind.choices, default=UnitKind.APARTMENT)
    layout = models.ForeignKey(
        Layout, related_name="units", on_delete=models.PROTECT, null=True, blank=True
    )
    rooms_count = models.PositiveSmallIntegerField(_("rooms"), default=0)
    area = models.DecimalField(_("area, m²"), max_digits=9, decimal_places=AREA_PLACES)
    price_per_m2 = models.BigIntegerField(
        _("price per m²"),
        null=True,
        blank=True,
        help_text="Overrides the floor's and the building's rate. Minor units.",
    )
    withheld = models.BooleanField(
        _("not for sale"),
        default=False,
        help_text="Kept off the market: the owner's own flat, a show flat.",
    )
    note = models.TextField(_("note"), blank=True)

    archived_at = models.DateTimeField(null=True, blank=True)

    objects = UnitQuerySet.as_manager()

    class Meta:
        verbose_name = _("unit")
        verbose_name_plural = _("units")
        ordering = ["floor", "position", "number"]
        constraints = [
            # Archived included: a door number is painted once.
            models.UniqueConstraint(fields=["building", "number"], name="unique_unit_number"),
            models.CheckConstraint(condition=Q(area__gt=0), name="unit_area_positive"),
            models.CheckConstraint(
                condition=Q(price_per_m2__isnull=True) | Q(price_per_m2__gte=0),
                name="unit_rate_not_negative",
            ),
        ]
        indexes = [
            models.Index(fields=["building", "floor", "position"], name="estate_unit_board"),
            models.Index(fields=["team", "archived_at"], name="estate_unit_team_live"),
        ]

    def __str__(self) -> str:
        return f"{self.building} / {self.number}"

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None


# --- selling ----------------------------------------------------------------


class ReservationQuerySet(models.QuerySet):
    def for_team(self, team):
        return self.filter(team=team)

    def open(self):
        """Neither cancelled nor turned into a sale. May still have run out."""
        return self.filter(cancelled_at__isnull=True, sale__isnull=True)


class Reservation(BaseModel):
    """A home held for one client until a date.

    One open reservation per home is a database fact
    (``one_open_reservation_per_unit``). One that ran out is still "open" in
    that sense until something closes it; :func:`apps.estate.services.reserve_unit`
    closes an expired one before taking its place.
    """

    team = models.ForeignKey("teams.Team", related_name="reservations", on_delete=models.CASCADE)
    unit = models.ForeignKey(Unit, related_name="reservations", on_delete=models.PROTECT)
    client = models.ForeignKey("crm.Client", related_name="reservations", on_delete=models.PROTECT)
    reserved_until = models.DateField(_("reserved until"))
    note = models.CharField(_("note"), max_length=255, blank=True)

    # Set when the hold became a contract.
    sale = models.OneToOneField(
        "estate.Sale",
        related_name="reservation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="reservations_created",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    objects = ReservationQuerySet.as_manager()

    class Meta:
        verbose_name = _("reservation")
        verbose_name_plural = _("reservations")
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["unit"],
                condition=Q(cancelled_at__isnull=True, sale__isnull=True),
                name="one_open_reservation_per_unit",
            ),
        ]
        indexes = [
            models.Index(fields=["team", "-created_at"], name="estate_reservation_team"),
        ]

    def __str__(self) -> str:
        return f"{self.unit} for {self.client} until {self.reserved_until}"

    def is_active(self, today=None) -> bool:
        today = today or timezone.localdate()
        return self.cancelled_at is None and self.sale_id is None and self.reserved_until >= today


class SaleQuerySet(models.QuerySet):
    def for_team(self, team):
        return self.filter(team=team)

    def active(self):
        return self.filter(cancelled_at__isnull=True)


class Sale(BaseModel):
    """A home sold to a client: the contract, and the plan it is paid through.

    ``area``, ``price_per_m2`` and ``list_price`` are what they were on the
    day it was signed. ``price`` is ``list_price − discount`` and is what the
    payment schedule adds up to, down payment included.

    The money itself is the client ledger's business. The schedule is an
    ordinary :class:`~apps.crm.models.PaymentSchedule`, so the due-date sweep,
    reminders, payments and the cashbox all work on it with no idea a home
    is involved.
    """

    team = models.ForeignKey("teams.Team", related_name="sales", on_delete=models.CASCADE)
    unit = models.ForeignKey(Unit, related_name="sales", on_delete=models.PROTECT)
    client = models.ForeignKey("crm.Client", related_name="sales", on_delete=models.PROTECT)
    number = models.CharField(_("contract number"), max_length=40, blank=True)
    signed_on = models.DateField(_("signed on"))

    area = models.DecimalField(_("area, m²"), max_digits=9, decimal_places=AREA_PLACES)
    price_per_m2 = models.BigIntegerField(_("price per m²"))
    list_price = models.BigIntegerField(_("list price"))
    discount = models.BigIntegerField(_("discount"), default=0)
    price = models.BigIntegerField(_("price"))
    currency = models.CharField(max_length=3, choices=Currency.choices)
    down_payment = models.BigIntegerField(_("down payment"), default=0)
    months = models.PositiveSmallIntegerField(_("instalment months"), default=0)

    schedule = models.OneToOneField(
        "crm.PaymentSchedule", related_name="sale", on_delete=models.PROTECT
    )
    note = models.TextField(_("note"), blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="sales_created",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="sales_cancelled",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    cancel_reason = models.CharField(_("cancel reason"), max_length=255, blank=True)

    objects = SaleQuerySet.as_manager()

    class Meta:
        verbose_name = _("sale")
        verbose_name_plural = _("sales")
        ordering = ["-signed_on", "-created_at"]
        constraints = [
            # One home, one live contract. The service locks the unit first and
            # names the problem; this decides the race.
            models.UniqueConstraint(
                fields=["unit"],
                condition=Q(cancelled_at__isnull=True),
                name="one_active_sale_per_unit",
            ),
            models.UniqueConstraint(
                fields=["team", "number"],
                condition=~Q(number=""),
                name="unique_sale_number_per_team",
            ),
            models.CheckConstraint(condition=Q(price__gt=0), name="sale_price_positive"),
            models.CheckConstraint(
                condition=Q(discount__gte=0)
                & Q(price=models.F("list_price") - models.F("discount")),
                name="sale_price_is_list_less_discount",
            ),
            models.CheckConstraint(
                condition=Q(down_payment__gte=0) & Q(down_payment__lte=models.F("price")),
                name="sale_down_payment_in_range",
            ),
        ]
        indexes = [
            models.Index(fields=["team", "-signed_on"], name="estate_sale_team_signed"),
        ]

    def __str__(self) -> str:
        return f"{self.unit} → {self.client}"

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled_at is not None


# --- materials --------------------------------------------------------------


class MaterialNorm(BaseModel):
    """How much of one product a layout — or a whole building — is planned to use.

    Exactly one of ``layout`` and ``building`` is set. A layout's norm is per
    home built to it: forty flats of a layout needing three tonnes of cement
    plan a hundred and twenty. A building's norm is what the block needs once,
    whatever is inside it — the foundation, the roof, the stairwell.
    """

    team = models.ForeignKey("teams.Team", related_name="material_norms", on_delete=models.CASCADE)
    layout = models.ForeignKey(
        Layout, related_name="norms", on_delete=models.CASCADE, null=True, blank=True
    )
    building = models.ForeignKey(
        Building, related_name="norms", on_delete=models.CASCADE, null=True, blank=True
    )
    product = models.ForeignKey(
        "products.Product", related_name="material_norms", on_delete=models.PROTECT
    )
    quantity = models.DecimalField(max_digits=14, decimal_places=NORM_PLACES)
    note = models.CharField(_("note"), max_length=255, blank=True)

    class Meta:
        verbose_name = _("material norm")
        verbose_name_plural = _("material norms")
        ordering = ["created_at"]
        constraints = [
            models.CheckConstraint(
                condition=(Q(layout__isnull=False) & Q(building__isnull=True))
                | (Q(layout__isnull=True) & Q(building__isnull=False)),
                name="norm_has_one_target",
            ),
            models.CheckConstraint(condition=Q(quantity__gt=0), name="norm_quantity_positive"),
            models.UniqueConstraint(
                fields=["layout", "product"],
                condition=Q(layout__isnull=False),
                name="one_norm_per_layout_product",
            ),
            models.UniqueConstraint(
                fields=["building", "product"],
                condition=Q(building__isnull=False),
                name="one_norm_per_building_product",
            ),
        ]


# drf-spectacular names generated enums from these, as elsewhere.
BuildingStageChoices = BuildingStage
UnitKindChoices = UnitKind
UnitStatusChoices = UnitStatus
RoomKindChoices = RoomKind
