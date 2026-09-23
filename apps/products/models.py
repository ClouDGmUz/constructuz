"""What a team sells: the price list its quotes and invoices are built from.

The shape of the module:

``ProductCategory``
    A team's own grouping — "Concrete work", "Finishing materials". A row
    rather than a choices list, for the same reason ``CashboxReason`` is one: a
    crew that starts doing roofing adds a line, it does not wait for a deploy.
    Each team owns its catalogue, so two teams both having a ``finishing`` row
    means nothing to each other.

``Product``
    One priced line: a bag of cement, a square metre of plaster, a day of an
    excavator. Name, unit, and a price in minor units of exactly one currency.

**A product is a price list entry, not a stock record and not money.** Nothing
here says how many bags are in the yard, and nothing here reaches a balance.
Those are the cashbox's and the client ledger's questions, and both of those
books are append-only for a reason a catalogue does not share: a price is
*meant* to be edited, because next month cement costs something else.

That is also why a product is archived rather than deleted. The row is what a
past quote quoted, so removing it would leave a quote nobody can read;
``PROTECT`` on the category's side says the same about a grouping still in use.
"""

from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.core.models import BaseModel
from apps.crm.models import Currency


class ProductUnit(models.TextChoices):
    """What one of this product *is*.

    Fixed choices rather than a per-team catalogue, unlike the category beside
    it: a square metre is a square metre in every team, and a free-text unit is
    how one list ends up holding "m2", "м2" and "sq.m" as three different
    things that mean one.
    """

    PIECE = "piece", _("Piece")
    SET = "set", _("Set")
    METRE = "m", _("Metre")
    SQUARE_METRE = "m2", _("Square metre")
    CUBIC_METRE = "m3", _("Cubic metre")
    KILOGRAM = "kg", _("Kilogram")
    TONNE = "t", _("Tonne")
    LITRE = "l", _("Litre")
    HOUR = "hour", _("Hour")
    DAY = "day", _("Day")
    MONTH = "month", _("Month")
    # A lump sum: "build the fence", quoted whole and not per anything.
    JOB = "job", _("Job")


class ProductCategoryQuerySet(models.QuerySet):
    def for_team(self, team):
        return self.filter(team=team)

    def active(self):
        return self.filter(is_active=True)


class ProductCategory(BaseModel):
    """A team's own grouping of its price list.

    ``code`` is the stable key a report groups by, derived from the name when
    the row is created and not editable afterwards — products quote the
    category, and a code that moves is a report that silently changes what it
    counted.

    Retiring one is ``is_active = False``, which takes it out of the pickers and
    leaves every product sitting in it readable. There is no delete: the
    product's ``PROTECT`` would refuse one on any category actually in use, and
    a button that works only on the rows nobody cared about is worse than none.
    """

    team = models.ForeignKey(
        "teams.Team", related_name="product_categories", on_delete=models.CASCADE
    )
    code = models.SlugField(_("code"), max_length=48)
    name = models.CharField(_("name"), max_length=120)
    is_active = models.BooleanField(_("active"), default=True)
    sort_order = models.PositiveIntegerField(_("order"), default=100)

    objects = ProductCategoryQuerySet.as_manager()

    class Meta:
        verbose_name = _("product category")
        verbose_name_plural = _("product categories")
        ordering = ["sort_order", "name"]
        constraints = [
            # Two rows sharing a code on one team is two groups a report cannot
            # tell apart. Across teams it is two teams using the same word,
            # which is none of the database's business.
            models.UniqueConstraint(
                fields=["team", "code"], name="unique_product_category_per_team"
            ),
        ]
        indexes = [
            models.Index(fields=["team", "is_active", "sort_order"], name="product_cat_active"),
        ]

    def __str__(self) -> str:
        return self.name


class ProductQuerySet(models.QuerySet):
    def for_team(self, team):
        return self.filter(team=team)

    def live(self):
        return self.filter(is_active=True)

    def archived(self):
        return self.filter(is_active=False)

    def in_currency(self, currency):
        return self.filter(currency=currency)

    def with_related(self):
        return self.select_related("category", "created_by")


class Product(BaseModel):
    """One priced line in a team's catalogue.

    The price is an integer count of minor units of ``currency``, the way every
    other amount in this system is stored — see :mod:`apps.billing.money`. A
    price list that held 15 000.50 as a float would disagree with an invoice
    built from it about the 50, and the customer would be the one who noticed.

    A product carries one currency because a price *is* a currency: the same
    excavator at 1 200 000 UZS a day and at 95 USD a day is two rows, and there
    is no exchange rate in this system to turn either into the other.

    Zero is a legal price — a line given away with a job, or one quoted on
    request. Negative is not: a discount is a line on a quote, not a product,
    and a negative row here would quietly subtract from every total built out
    of this list.
    """

    team = models.ForeignKey("teams.Team", related_name="products", on_delete=models.CASCADE)
    code = models.SlugField(
        _("code"),
        max_length=64,
        help_text="Stable reporting key, unique per team. Derived from the name.",
    )
    name = models.CharField(_("name"), max_length=160)
    description = models.TextField(_("description"), blank=True)

    category = models.ForeignKey(
        ProductCategory,
        related_name="products",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        help_text="Optional: a price list is useful before anybody groups it.",
    )
    unit = models.CharField(
        _("unit"),
        max_length=8,
        choices=ProductUnit.choices,
        default=ProductUnit.PIECE,
    )
    price = models.BigIntegerField(
        _("price"),
        help_text="Price of one unit, in minor units of `currency`.",
    )
    currency = models.CharField(max_length=3, choices=Currency.choices, default=Currency.UZS)

    is_active = models.BooleanField(_("active"), default=True)
    sort_order = models.PositiveIntegerField(_("order"), default=100)

    created_by = models.ForeignKey(
        "users.User",
        related_name="products_created",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    objects = ProductQuerySet.as_manager()

    class Meta:
        verbose_name = _("product")
        verbose_name_plural = _("products")
        ordering = ["sort_order", "name"]
        constraints = [
            models.UniqueConstraint(fields=["team", "code"], name="unique_product_per_team"),
            models.CheckConstraint(
                condition=models.Q(price__gte=0), name="product_price_not_negative"
            ),
        ]
        indexes = [
            models.Index(fields=["team", "is_active", "sort_order"], name="product_team_active"),
            models.Index(fields=["team", "category"], name="product_team_category"),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.code})"

    @property
    def is_archived(self) -> bool:
        return not self.is_active


# drf-spectacular names the generated enum from this, so the client's enum name
# stays put when the components around it move. Same trick as the CRM's.
ProductUnitChoices = ProductUnit
