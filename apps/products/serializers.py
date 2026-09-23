"""Price list serializers.

Reads and writes are separate classes, as everywhere else in this codebase: the
read shape carries derived values a screen needs — a formatted price, the
category as an object — and the write shape carries only what a caller may set.

A price goes over the wire as an integer count of minor units under ``price``,
next to a pre-formatted ``price_display``. A client should never have to know
that UZS has two decimal places to render a figure, and it should never do
arithmetic on a float it parsed out of "1 200 000,00 so'm".
"""

from __future__ import annotations

from rest_framework import serializers

from apps.billing.money import format_minor
from apps.crm.models import Currency
from apps.users.serializers import UserSerializer

from .models import Product, ProductCategory, ProductUnit


class ProductCategorySerializer(serializers.ModelSerializer):
    """One grouping, as a picker lists it."""

    product_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = ProductCategory
        fields = ["id", "code", "name", "sort_order", "is_active", "product_count"]
        read_only_fields = fields


class ProductCategoryWriteSerializer(serializers.Serializer):
    """Add a grouping.

    ``code`` is optional and derived from the name when it is left out: it is a
    reporting key, not something anybody wants to invent twice.
    """

    name = serializers.CharField(max_length=120)
    code = serializers.SlugField(
        max_length=48,
        required=False,
        allow_blank=True,
        help_text="Defaults to the name, slugified.",
    )
    sort_order = serializers.IntegerField(min_value=0, required=False)


class ProductCategoryPatchSerializer(serializers.Serializer):
    """Rename, reorder or retire one grouping.

    The code is not offered: products quote it and a report groups by it.
    ``is_active: false`` is how one is retired — it leaves the pickers and every
    product in it stays readable.
    """

    name = serializers.CharField(max_length=120, required=False)
    sort_order = serializers.IntegerField(min_value=0, required=False)
    is_active = serializers.BooleanField(required=False)


class ProductSerializer(serializers.ModelSerializer):
    """One line of the price list, as a list or a picker shows it."""

    category = ProductCategorySerializer(read_only=True)
    price_display = serializers.SerializerMethodField()
    created_by = UserSerializer(read_only=True)
    is_archived = serializers.BooleanField(read_only=True)

    class Meta:
        model = Product
        fields = [
            "id",
            "code",
            "name",
            "description",
            "category",
            "unit",
            "price",
            "price_display",
            "currency",
            "sort_order",
            "is_active",
            "is_archived",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_price_display(self, obj) -> str:
        return format_minor(obj.price, obj.currency)


class ProductWriteSerializer(serializers.Serializer):
    """Add a line to the price list."""

    name = serializers.CharField(max_length=160)
    price = serializers.IntegerField(
        min_value=0,
        help_text=(
            "Price of one unit in minor units of `currency` (1200000 = 12000.00). "
            "Zero is allowed; negative is not."
        ),
    )
    currency = serializers.ChoiceField(choices=Currency.choices, default=Currency.UZS)
    unit = serializers.ChoiceField(choices=ProductUnit.choices, default=ProductUnit.PIECE)
    code = serializers.SlugField(
        max_length=64,
        required=False,
        allow_blank=True,
        help_text="Defaults to the name, slugified.",
    )
    description = serializers.CharField(required=False, allow_blank=True)
    category_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="A category belonging to this team, or null for none.",
    )
    sort_order = serializers.IntegerField(min_value=0, required=False)


class ProductPatchSerializer(serializers.Serializer):
    """Change what a line says or costs.

    ``code`` is not offered — a report groups by it. ``is_active`` is not
    either: archiving is ``DELETE`` and bringing one back is
    ``POST .../restore/``, so there is exactly one way to cross that line.
    """

    name = serializers.CharField(max_length=160, required=False)
    price = serializers.IntegerField(min_value=0, required=False)
    currency = serializers.ChoiceField(choices=Currency.choices, required=False)
    unit = serializers.ChoiceField(choices=ProductUnit.choices, required=False)
    description = serializers.CharField(required=False, allow_blank=True)
    category_id = serializers.UUIDField(required=False, allow_null=True)
    sort_order = serializers.IntegerField(min_value=0, required=False)
