"""Everything that writes to the price list.

Views stay thin and the rules live here, the same way they do in the cashbox
and the CRM: a serializer that saved a product would put "what a code is" in
one place and "what a duplicate is" in another, and the second one would drift.

Two rules are worth stating out loud, because they are what makes this module
different from the two books beside it:

* A price is editable. That is the point of a price list — cement costs
  something else next month, and a catalogue that refused to say so would be
  copied into a phone within a week. Nothing here is append-only.
* A product is never destroyed. A quote that quoted it has to stay readable, so
  the only removal on offer is ``archive_product``, which takes the row out of
  the pickers and leaves it where every reference to it can still find it.
"""

from __future__ import annotations

from django.db import transaction
from django.db.models import Max
from django.utils.text import slugify

from apps.crm.models import Currency

from .models import Product, ProductCategory, ProductUnit


class ProductError(Exception):
    """A refusal the catalogue can explain, carrying a machine-readable code."""

    def __init__(self, message: str, *, code: str = "product_error"):
        super().__init__(message)
        self.code = code


# --- categories -------------------------------------------------------------


def create_category(*, team, name: str, code: str = "", sort_order: int | None = None):
    """Add a grouping to a team's catalogue.

    The code is derived from the name rather than asked for: it is a reporting
    key, not a thing anybody wants to invent twice. A collision is refused
    rather than suffixed — ``finishing_2`` in a report is a bucket nobody can
    explain, and two groups of one name is almost always somebody adding a row
    that already exists.
    """
    name = _validated_name(name, what="A category")
    code = _code_from(name, given=code, limit=48)

    if ProductCategory.objects.for_team(team).filter(code=code).exists():
        raise ProductError(
            f"This team already has a category called '{name}'.",
            code="duplicate_category",
        )

    if sort_order is None:
        sort_order = _next_sort_order(ProductCategory.objects.for_team(team))

    return ProductCategory.objects.create(team=team, code=code, name=name, sort_order=sort_order)


def update_category(*, category: ProductCategory, **fields) -> ProductCategory:
    """Rename, reorder or retire one category.

    The code is not editable. Products quote it and a report groups by it, so
    changing it would move history into a bucket of a new name — which is the
    one thing the catalogue does not do.
    """
    changed = []

    if "name" in fields:
        category.name = _validated_name(fields["name"], what="A category")
        changed.append("name")

    if "sort_order" in fields:
        category.sort_order = fields["sort_order"]
        changed.append("sort_order")

    if "is_active" in fields:
        category.is_active = bool(fields["is_active"])
        changed.append("is_active")

    if changed:
        category.save(update_fields=[*changed, "updated_at"])
    return category


# --- products ---------------------------------------------------------------


@transaction.atomic
def create_product(
    *,
    team,
    actor=None,
    name: str,
    price: int,
    currency: str = Currency.UZS,
    unit: str = ProductUnit.PIECE,
    code: str = "",
    description: str = "",
    category: ProductCategory | None = None,
    sort_order: int | None = None,
) -> Product:
    """Add a line to a team's price list."""
    name = _validated_name(name, what="A product")
    code = _code_from(name, given=code, limit=64)
    price = _validated_price(price)
    currency = _validated_currency(currency)
    unit = _validated_unit(unit)
    category = _validated_category(team, category)

    if Product.objects.for_team(team).filter(code=code).exists():
        raise ProductError(
            f"This team already has a product called '{name}'.", code="duplicate_product"
        )

    if sort_order is None:
        sort_order = _next_sort_order(Product.objects.for_team(team))

    return Product.objects.create(
        team=team,
        code=code,
        name=name,
        description=description or "",
        category=category,
        unit=unit,
        price=price,
        currency=currency,
        sort_order=sort_order,
        created_by=actor,
    )


@transaction.atomic
def update_product(*, product: Product, **fields) -> Product:
    """Change what a line says or costs.

    ``code`` is absent on purpose, for the same reason it is on a category.
    ``currency`` is not: a team that priced its list in the wrong currency on
    day one has to be able to say so, and a product holds no history of its own
    to contradict — unlike a cashbox, where the rows under it were counted in
    the currency the box claims.
    """
    changed = []

    if "name" in fields:
        product.name = _validated_name(fields["name"], what="A product")
        changed.append("name")

    if "description" in fields:
        product.description = fields["description"] or ""
        changed.append("description")

    if "category" in fields:
        product.category = _validated_category(product.team, fields["category"])
        changed.append("category")

    if "unit" in fields:
        product.unit = _validated_unit(fields["unit"])
        changed.append("unit")

    if "price" in fields:
        product.price = _validated_price(fields["price"])
        changed.append("price")

    if "currency" in fields:
        product.currency = _validated_currency(fields["currency"])
        changed.append("currency")

    if "sort_order" in fields:
        product.sort_order = fields["sort_order"]
        changed.append("sort_order")

    if changed:
        product.save(update_fields=[*changed, "updated_at"])
    return product


def archive_product(*, product: Product) -> Product:
    """Take a line out of the price list without taking it out of the past."""
    if not product.is_active:
        raise ProductError(f"'{product.name}' is already archived.", code="already_archived")

    product.is_active = False
    product.save(update_fields=["is_active", "updated_at"])
    return product


def restore_product(*, product: Product) -> Product:
    if product.is_active:
        raise ProductError(f"'{product.name}' is not archived.", code="not_archived")

    product.is_active = True
    product.save(update_fields=["is_active", "updated_at"])
    return product


# --- validation -------------------------------------------------------------


def _validated_name(name: str, *, what: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ProductError(f"{what} needs a name.", code="name_required")
    return name


def _code_from(name: str, *, given: str, limit: int) -> str:
    code = (given or slugify(name)).strip().replace("-", "_")[:limit].strip("_")
    if not code:
        raise ProductError(
            "That name has no letters or digits to make a code from.", code="bad_code"
        )
    return code


def _validated_price(price) -> int:
    if isinstance(price, bool) or not isinstance(price, int):
        raise ProductError("A price is a whole number of minor units.", code="bad_price")
    if price < 0:
        raise ProductError(
            "A price cannot be negative — a discount is a line on a quote, not a product.",
            code="negative_price",
        )
    return price


def _validated_currency(currency: str) -> str:
    currency = (currency or "").upper()
    if currency not in Currency.values:
        raise ProductError(f"Unknown currency '{currency}'.", code="bad_currency")
    return currency


def _validated_unit(unit: str) -> str:
    if unit not in ProductUnit.values:
        raise ProductError(f"Unknown unit '{unit}'.", code="bad_unit")
    return unit


def _validated_category(team, category: ProductCategory | None) -> ProductCategory | None:
    """A product may only sit in a category its own team owns.

    Checked here rather than trusted from the request: the id arrives from a
    client, and a foreign category would otherwise group one team's price list
    under another team's heading.
    """
    if category is None:
        return None
    if category.team_id != team.id:
        raise ProductError("That category belongs to another team.", code="foreign_category")
    return category


def _next_sort_order(queryset) -> int:
    """After everything already there, so a new row lands at the bottom.

    A catalogue somebody has ordered by hand should not have new rows appear in
    the middle of it.
    """
    last = queryset.aggregate(top=Max("sort_order"))["top"]
    return (last or 0) + 10


__all__ = [
    "ProductError",
    "archive_product",
    "create_category",
    "create_product",
    "restore_product",
    "update_category",
    "update_product",
]
