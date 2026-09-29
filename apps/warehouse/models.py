"""Where a team keeps what it bought, and how much of it is there.

``Warehouse``
    A place stock sits: the main yard, a container on a building site, a
    rented shed. A team has as many as it has places, and moves goods between
    them. It holds no count of its own.

``StockMovement``
    The stock book: one row per change in how much of one product sits in one
    warehouse. It is the fourth append-only book in the system and keeps the
    same three rules as the other three — stock on hand is ``SUM(quantity)``
    and nothing else, the sign belongs to the kind rather than the typist, and
    a correction is a reversal, never an edit.

**Quantities are not money.** They are a ``Decimal`` with three places,
because a construction team buys 2.5 m³ of concrete and 0.75 t of rebar, and a
float would lose the half a bag the next stocktake then goes looking for. What
the goods *cost* lives beside the quantity only on rows that came from a
supplier, in minor units like every other amount, because it is the supplier's
invoice that has a price — a write-off or a transfer moves goods, not money.

A warehouse is archived rather than deleted because rows in the book point at
it, and it can only be archived once it is empty: an archived yard still
holding cement is cement nobody can see.
"""

from __future__ import annotations

from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.core.models import AppendOnlyModel, AppendOnlyQuerySet, BaseModel
from apps.crm.models import Currency


class WarehouseQuerySet(models.QuerySet):
    def for_team(self, team):
        return self.filter(team=team)

    def live(self):
        return self.filter(is_active=True)

    def archived(self):
        return self.filter(is_active=False)


class Warehouse(BaseModel):
    """One place a team keeps goods.

    The name is unique per team, archived rows included: a transfer picker
    offering two "Main yard" rows is a transfer to the wrong one, and bringing
    an archived yard back must not collide with a new one that took its name.
    """

    team = models.ForeignKey("teams.Team", related_name="warehouses", on_delete=models.CASCADE)
    name = models.CharField(_("name"), max_length=120)
    address = models.CharField(_("address"), max_length=255, blank=True)
    note = models.TextField(_("note"), blank=True)

    is_active = models.BooleanField(_("active"), default=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="warehouses_created",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    objects = WarehouseQuerySet.as_manager()

    class Meta:
        verbose_name = _("warehouse")
        verbose_name_plural = _("warehouses")
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["team", "name"], name="unique_warehouse_name_per_team"),
        ]
        indexes = [
            models.Index(fields=["team", "is_active", "name"], name="warehouse_team_active"),
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def is_archived(self) -> bool:
        return not self.is_active


# --- the stock book ---------------------------------------------------------


class StockMovementKind(models.TextChoices):
    """What a row is, and therefore which way it moves the count.

    The sign convention, enforced by ``stock_sign_matches_kind``: **positive
    means more of the product is in the warehouse.**

    ``PURCHASE`` and ``RETURN`` are only ever written by the supplier's book,
    as the goods half of one event whose money half is the payables row they
    point at. A transfer is two rows, out of one warehouse and into another,
    so each warehouse's count stays a plain sum of its own rows. An
    ``ADJUSTMENT`` is what a stocktake posts: the difference between the count
    the book says and the count on the shelf.
    """

    PURCHASE = "purchase", _("Purchase")
    RETURN = "return", _("Return to supplier")
    WRITE_OFF = "write_off", _("Write-off")
    TRANSFER_OUT = "transfer_out", _("Transfer out")
    TRANSFER_IN = "transfer_in", _("Transfer in")
    ADJUSTMENT = "adjustment", _("Stocktake adjustment")
    REVERSAL = "reversal", _("Reversal")


#: Kinds that only the supplier's book writes, each pointing at its payables row.
SUPPLIER_KINDS = frozenset({StockMovementKind.PURCHASE, StockMovementKind.RETURN})

#: Units that name time or a whole job rather than a thing on a shelf.
UNSTOCKABLE_UNITS = frozenset({"hour", "day", "month", "job"})

#: Three places: a litre of primer, a kilogram of nails, a cubic metre of sand.
QUANTITY_PLACES = 3
QUANTITY_STEP = Decimal("0.001")


class StockMovementImmutable(Exception):
    """Raised when something tries to rewrite history."""


class StockMovementQuerySet(AppendOnlyQuerySet):
    def for_team(self, team):
        return self.filter(warehouse__team=team)

    def in_warehouse(self, warehouse):
        return self.filter(warehouse=warehouse)


class StockMovement(AppendOnlyModel, BaseModel):
    """One change in how much of one product sits in one warehouse. Append-only.

    Rows are never edited and never deleted — :meth:`save` refuses the second
    write, and no endpoint offers one. A mistake is corrected by posting a
    reversal, so the history says what happened *and* what was done about it.
    """

    immutable_error = StockMovementImmutable

    warehouse = models.ForeignKey(Warehouse, related_name="movements", on_delete=models.CASCADE)
    # PROTECT: a product is archived, never deleted, and a movement of goods
    # nobody can name any more is a count nobody can check.
    product = models.ForeignKey(
        "products.Product", related_name="stock_movements", on_delete=models.PROTECT
    )
    kind = models.CharField(max_length=16, choices=StockMovementKind.choices)

    #: Signed. Positive: more is on the shelf. Never zero.
    quantity = models.DecimalField(
        max_digits=14,
        decimal_places=QUANTITY_PLACES,
        help_text="Signed; positive means more is in the warehouse.",
    )

    occurred_on = models.DateField(db_index=True)
    note = models.CharField(max_length=255, blank=True)

    # The payables row this line belongs to, for a purchase or a return. A
    # ForeignKey rather than a OneToOne: one invoice is many lines. PROTECT,
    # because the supplier's book is append-only anyway and a line whose
    # invoice vanished is goods that came from nowhere.
    supplier_entry = models.ForeignKey(
        "suppliers.SupplierEntry",
        related_name="stock_movements",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    # What one unit cost on that invoice, and the line's total, in minor units
    # of ``currency``. Only on supplier rows: a transfer moves goods, not money.
    unit_price = models.BigIntegerField(null=True, blank=True)
    cost = models.BigIntegerField(null=True, blank=True)
    currency = models.CharField(max_length=3, choices=Currency.choices, blank=True)

    # A transfer's two halves point at each other through this: the row coming
    # in names the row that went out. OneToOne, so one departure arrives once.
    transfer_from = models.OneToOneField(
        "self",
        related_name="transfer_to",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )

    # A reversal points at the row it undoes. OneToOne, so a row cannot be
    # reversed twice by somebody refreshing the page.
    reverses = models.OneToOneField(
        "self",
        related_name="reversal",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    reversal_reason = models.CharField(max_length=255, blank=True)

    # The building goods were used on. Only a write-off — or the reversal of
    # one, which copies it — names a building, so what a building consumed is
    # minus the sum of its tagged rows and nothing has to be kept in step.
    # PROTECT: a building is archived, never deleted, and consumption that
    # forgot where it went is a plan nobody can check.
    building = models.ForeignKey(
        "estate.Building",
        related_name="stock_movements",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="stock_movements_created",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    objects = StockMovementQuerySet.as_manager()

    class Meta:
        verbose_name = _("stock movement")
        verbose_name_plural = _("stock movements")
        ordering = ["-occurred_on", "-created_at"]
        constraints = [
            # The sign convention, in the database: a write-off that adds goods
            # is not a write-off, so the row is simply not storable.
            models.CheckConstraint(
                condition=(
                    models.Q(kind__in=["purchase", "transfer_in"], quantity__gt=0)
                    | models.Q(kind__in=["return", "write_off", "transfer_out"], quantity__lt=0)
                    | models.Q(kind__in=["adjustment", "reversal"])
                ),
                name="stock_sign_matches_kind",
            ),
            models.CheckConstraint(condition=~models.Q(quantity=0), name="stock_quantity_not_zero"),
            # Goods from a supplier name the invoice they came on; nothing else
            # does, except a reversal of such a row, which names its own.
            models.CheckConstraint(
                condition=(
                    models.Q(kind__in=["purchase", "return"], supplier_entry__isnull=False)
                    | models.Q(kind="reversal")
                    | (
                        ~models.Q(kind__in=["purchase", "return", "reversal"])
                        & models.Q(supplier_entry__isnull=True)
                    )
                ),
                name="stock_supplier_rows_name_their_entry",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(kind="reversal", reverses__isnull=False)
                    | (~models.Q(kind="reversal") & models.Q(reverses__isnull=True))
                ),
                name="stock_reversal_has_a_target",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(kind="transfer_in", transfer_from__isnull=False)
                    | (~models.Q(kind="transfer_in") & models.Q(transfer_from__isnull=True))
                ),
                name="stock_transfer_in_names_its_departure",
            ),
            models.CheckConstraint(
                condition=models.Q(building__isnull=True)
                | models.Q(kind__in=["write_off", "reversal"]),
                name="stock_only_consumption_names_a_building",
            ),
        ]
        indexes = [
            # The count query, covered: one warehouse, one product, summed.
            models.Index(fields=["warehouse", "product", "occurred_on"], name="stock_on_hand"),
            models.Index(fields=["product", "occurred_on"], name="stock_product_history"),
            # What one building consumed, summed per product.
            models.Index(fields=["building", "product"], name="stock_building_use"),
        ]

    def __str__(self) -> str:
        return f"{self.occurred_on} {self.get_kind_display()} {self.quantity} {self.product_id}"

    def save(self, *args, **kwargs):
        """Append only. Loud on purpose: every count trusts that a row, once
        written, still says what it said."""
        if not self._state.adding:
            raise StockMovementImmutable(
                "Stock movements are append-only. Post a reversal instead of editing one."
            )
        return super().save(*args, **kwargs)

    @property
    def team(self):
        """The owning team, for :class:`~apps.teams.permissions.IsTeamMember`."""
        return self.warehouse.team

    @property
    def is_reversed(self) -> bool:
        return hasattr(self, "reversal")


# A module-level name so the generated client's enum can be pinned in
# ENUM_NAME_OVERRIDES, like the other books'.
StockMovementKindChoices = StockMovementKind
