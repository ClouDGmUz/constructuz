"""Warehouse and stock serializers.

Reads and writes are separate classes, as everywhere else in this codebase.
Quantities travel as decimal strings ("12.500"), which is how DRF renders a
``DecimalField`` and what keeps a JavaScript client from turning 0.1 + 0.2
into a stocktake discrepancy.

What goods *cost* is on a movement only for a caller who may read the payables
book; for anyone else the cost fields are null, so a member reading the yard's
counts never receives a supplier's prices.
"""

from __future__ import annotations

from decimal import Decimal

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.crm.serializers import MinorUnitsField
from apps.users.serializers import UserSerializer

from .models import QUANTITY_PLACES, StockMovement, Warehouse

_QUANTITY = {"max_digits": 14, "decimal_places": QUANTITY_PLACES}

_REF = {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
_PRODUCT_REF = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "name": {"type": "string"},
        "code": {"type": "string"},
        "unit": {"type": "string"},
    },
}


def _product(product) -> dict:
    return {
        "id": str(product.pk),
        "name": product.name,
        "code": product.code,
        "unit": product.unit,
    }


def _ref(obj) -> dict | None:
    return None if obj is None else {"id": str(obj.pk), "name": obj.name}


class WarehouseSerializer(serializers.ModelSerializer):
    created_by = UserSerializer(read_only=True)
    is_archived = serializers.BooleanField(read_only=True)

    class Meta:
        model = Warehouse
        fields = [
            "id",
            "name",
            "address",
            "note",
            "is_active",
            "is_archived",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class WarehouseWriteSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=120)
    address = serializers.CharField(max_length=255, required=False, allow_blank=True)
    note = serializers.CharField(required=False, allow_blank=True)


class WarehousePatchSerializer(serializers.Serializer):
    """``is_active`` is not offered: archive is ``DELETE``, and only when empty."""

    name = serializers.CharField(max_length=120, required=False)
    address = serializers.CharField(max_length=255, required=False, allow_blank=True)
    note = serializers.CharField(required=False, allow_blank=True)


# --- counts -----------------------------------------------------------------


class WarehouseStockRowSerializer(serializers.Serializer):
    """How much of one product one warehouse holds."""

    product = serializers.SerializerMethodField()
    quantity = serializers.DecimalField(**_QUANTITY)

    @extend_schema_field(_PRODUCT_REF)
    def get_product(self, row) -> dict:
        return _product(row["product"])


class StockPlaceSerializer(serializers.Serializer):
    warehouse = serializers.SerializerMethodField()
    quantity = serializers.DecimalField(**_QUANTITY)

    @extend_schema_field(_REF)
    def get_warehouse(self, row) -> dict:
        return _ref(row["warehouse"])


class TeamStockRowSerializer(serializers.Serializer):
    """How much of one product the team holds, and in which warehouses."""

    product = serializers.SerializerMethodField()
    quantity = serializers.DecimalField(**_QUANTITY)
    warehouses = StockPlaceSerializer(many=True)

    @extend_schema_field(_PRODUCT_REF)
    def get_product(self, row) -> dict:
        return _product(row["product"])


# --- the book ---------------------------------------------------------------


class StockMovementSerializer(serializers.ModelSerializer):
    warehouse = serializers.SerializerMethodField()
    product = serializers.SerializerMethodField()
    supplier = serializers.SerializerMethodField()
    counterpart = serializers.SerializerMethodField()
    building = serializers.SerializerMethodField()
    unit_price = serializers.SerializerMethodField()
    cost = serializers.SerializerMethodField()
    currency = serializers.SerializerMethodField()
    is_reversed = serializers.BooleanField(read_only=True)
    created_by = UserSerializer(read_only=True)

    class Meta:
        model = StockMovement
        fields = [
            "id",
            "warehouse",
            "product",
            "kind",
            # Signed: positive means more is on the shelf. The sign belongs to
            # the book, not the caller — every write takes a positive quantity.
            "quantity",
            "occurred_on",
            "note",
            "supplier",
            "supplier_entry",
            "counterpart",
            "building",
            "unit_price",
            "cost",
            "currency",
            "reverses",
            "reversal_reason",
            "is_reversed",
            "created_by",
            "created_at",
        ]
        read_only_fields = fields

    @extend_schema_field(_REF)
    def get_warehouse(self, obj) -> dict:
        return _ref(obj.warehouse)

    @extend_schema_field(_PRODUCT_REF)
    def get_product(self, obj) -> dict:
        return _product(obj.product)

    @extend_schema_field({**_REF, "nullable": True})
    def get_supplier(self, obj) -> dict | None:
        """Who the goods came from or went back to, for a supplier's row."""
        if obj.supplier_entry_id is None:
            return None
        return _ref(obj.supplier_entry.supplier)

    @extend_schema_field({**_REF, "nullable": True})
    def get_counterpart(self, obj) -> dict | None:
        """The other warehouse of a transfer: where it went, or where it came from."""
        if obj.transfer_from_id is not None:
            return _ref(obj.transfer_from.warehouse)
        arrival = getattr(obj, "transfer_to", None)
        return _ref(arrival.warehouse) if arrival is not None else None

    @extend_schema_field({**_REF, "nullable": True})
    def get_building(self, obj) -> dict | None:
        """The building a write-off was used on, if it names one."""
        return _ref(obj.building)

    @extend_schema_field(MinorUnitsField(allow_null=True))
    def get_unit_price(self, obj) -> int | None:
        return obj.unit_price if self.context.get("with_costs") else None

    @extend_schema_field(MinorUnitsField(allow_null=True))
    def get_cost(self, obj) -> int | None:
        return obj.cost if self.context.get("with_costs") else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_currency(self, obj) -> str | None:
        return (obj.currency or None) if self.context.get("with_costs") else None


class WriteOffSerializer(serializers.Serializer):
    product_id = serializers.UUIDField()
    quantity = serializers.DecimalField(**_QUANTITY, min_value=Decimal("0.001"))
    note = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        help_text="Where it went: used on the Chilonzor job, broken in the van.",
    )
    occurred_on = serializers.DateField(required=False)
    building_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="The building the goods were used on; counts against its material plan.",
    )


class AdjustSerializer(serializers.Serializer):
    product_id = serializers.UUIDField()
    counted = serializers.DecimalField(
        **_QUANTITY,
        min_value=Decimal("0"),
        help_text="What is actually on the shelf. The book posts the difference.",
    )
    note = serializers.CharField(max_length=255, required=False, allow_blank=True)
    occurred_on = serializers.DateField(required=False)


class TransferSerializer(serializers.Serializer):
    source_id = serializers.UUIDField()
    destination_id = serializers.UUIDField()
    product_id = serializers.UUIDField()
    quantity = serializers.DecimalField(**_QUANTITY, min_value=Decimal("0.001"))
    note = serializers.CharField(max_length=255, required=False, allow_blank=True)
    occurred_on = serializers.DateField(required=False)


class TransferResultSerializer(serializers.Serializer):
    departure = StockMovementSerializer()
    arrival = StockMovementSerializer()


class ReverseMovementSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=255, required=False, allow_blank=True)
    occurred_on = serializers.DateField(required=False)
