"""Estate serializers.

Reads and writes are separate classes, as everywhere else in this codebase.
Areas and quantities travel as decimal strings ("64.35"), amounts as integer
minor units beside their currency.

A home's ``status``, ``effective_rate`` and ``list_price`` are derived on the
way out — the queryset annotates them (:meth:`UnitQuerySet.with_status`) — and
never accepted on the way in.
"""

from __future__ import annotations

from decimal import Decimal

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.crm.models import Currency
from apps.crm.serializers import MinorUnitsField
from apps.users.serializers import UserSerializer

from .models import (
    AREA_PLACES,
    NORM_PLACES,
    Building,
    BuildingStage,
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
from .reports import collected_by_sale

_AREA = {"max_digits": 9, "decimal_places": AREA_PLACES}
_QUANTITY = {"max_digits": 14, "decimal_places": NORM_PLACES}

_REF = {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
_UNIT_REF = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "number": {"type": "string"},
        "floor": {"type": "integer"},
        "building": _REF,
    },
}
_PRODUCT_REF = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "name": {"type": "string"},
        "code": {"type": "string"},
        "unit": {"type": "string"},
    },
}


def _ref(obj) -> dict | None:
    return None if obj is None else {"id": str(obj.pk), "name": obj.name}


def _unit_ref(unit) -> dict:
    return {
        "id": str(unit.pk),
        "number": unit.number,
        "floor": unit.floor,
        "building": _ref(unit.building),
    }


class RateField(serializers.IntegerField):
    """Write side: a price per square metre in minor units, zero or more."""

    def __init__(self, **kwargs):
        kwargs.setdefault("min_value", 0)
        kwargs.setdefault("help_text", "Minor units per square metre (1500000 = 15000.00).")
        super().__init__(**kwargs)


# --- sites ------------------------------------------------------------------


class SiteSerializer(serializers.ModelSerializer):
    buildings_count = serializers.IntegerField(read_only=True)
    is_archived = serializers.BooleanField(read_only=True)
    created_by = UserSerializer(read_only=True)

    class Meta:
        model = Site
        fields = [
            "id",
            "name",
            "address",
            "region",
            "district",
            "note",
            "buildings_count",
            "is_archived",
            "archived_at",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class SiteWriteSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=120)
    address = serializers.CharField(max_length=255, required=False, allow_blank=True)
    region = serializers.CharField(max_length=120, required=False, allow_blank=True)
    district = serializers.CharField(max_length=120, required=False, allow_blank=True)
    note = serializers.CharField(required=False, allow_blank=True)


class SitePatchSerializer(SiteWriteSerializer):
    name = serializers.CharField(max_length=120, required=False)


# --- buildings --------------------------------------------------------------


class FloorRateSerializer(serializers.Serializer):
    floor = serializers.IntegerField()
    price_per_m2 = MinorUnitsField()


class BuildingSerializer(serializers.ModelSerializer):
    site = serializers.SerializerMethodField()
    warehouse = serializers.SerializerMethodField()
    price_per_m2 = MinorUnitsField()
    units_count = serializers.IntegerField(read_only=True)
    floor_rates = FloorRateSerializer(many=True, read_only=True)
    is_archived = serializers.BooleanField(read_only=True)
    created_by = UserSerializer(read_only=True)

    class Meta:
        model = Building
        fields = [
            "id",
            "site",
            "name",
            "floors",
            "stage",
            "starts_on",
            "ends_on",
            "price_per_m2",
            "currency",
            "floor_rates",
            "warehouse",
            "note",
            "units_count",
            "is_archived",
            "archived_at",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    @extend_schema_field(_REF)
    def get_site(self, obj) -> dict:
        return _ref(obj.site)

    @extend_schema_field({**_REF, "nullable": True})
    def get_warehouse(self, obj) -> dict | None:
        return _ref(obj.warehouse)


class BuildingWriteSerializer(serializers.Serializer):
    site_id = serializers.UUIDField()
    name = serializers.CharField(max_length=120)
    floors = serializers.IntegerField(min_value=1, max_value=200)
    stage = serializers.ChoiceField(choices=BuildingStage.choices, required=False)
    starts_on = serializers.DateField(required=False, allow_null=True)
    ends_on = serializers.DateField(required=False, allow_null=True)
    price_per_m2 = RateField(required=False)
    currency = serializers.ChoiceField(choices=Currency.choices, required=False)
    warehouse_id = serializers.UUIDField(required=False, allow_null=True)
    note = serializers.CharField(required=False, allow_blank=True)


class BuildingPatchSerializer(serializers.Serializer):
    """A building does not move between sites; everything else may change."""

    name = serializers.CharField(max_length=120, required=False)
    floors = serializers.IntegerField(min_value=1, max_value=200, required=False)
    stage = serializers.ChoiceField(choices=BuildingStage.choices, required=False)
    starts_on = serializers.DateField(required=False, allow_null=True)
    ends_on = serializers.DateField(required=False, allow_null=True)
    price_per_m2 = RateField(required=False)
    currency = serializers.ChoiceField(choices=Currency.choices, required=False)
    warehouse_id = serializers.UUIDField(required=False, allow_null=True)
    note = serializers.CharField(required=False, allow_blank=True)


class FloorRateWriteSerializer(serializers.Serializer):
    floor = serializers.IntegerField()
    price_per_m2 = RateField(
        allow_null=True,
        help_text="Minor units per square metre. Null returns the floor to the building's rate.",
    )


# --- layouts ----------------------------------------------------------------


class LayoutRoomSerializer(serializers.ModelSerializer):
    class Meta:
        model = LayoutRoom
        fields = ["id", "name", "kind", "area"]
        read_only_fields = fields


class LayoutSerializer(serializers.ModelSerializer):
    rooms = LayoutRoomSerializer(many=True, read_only=True)
    units_count = serializers.IntegerField(read_only=True)
    is_archived = serializers.BooleanField(read_only=True)

    class Meta:
        model = Layout
        fields = [
            "id",
            "name",
            "rooms_count",
            "area",
            "note",
            "rooms",
            "units_count",
            "is_archived",
            "archived_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class LayoutRoomWriteSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=80)
    kind = serializers.ChoiceField(choices=RoomKind.choices, required=False)
    area = serializers.DecimalField(
        **_AREA, min_value=Decimal("0.01"), required=False, allow_null=True
    )


class LayoutWriteSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=120)
    area = serializers.DecimalField(**_AREA, min_value=Decimal("0.01"))
    rooms_count = serializers.IntegerField(min_value=0, required=False)
    note = serializers.CharField(required=False, allow_blank=True)
    rooms = LayoutRoomWriteSerializer(
        many=True, required=False, help_text="Replaces the whole list when given."
    )


class LayoutPatchSerializer(LayoutWriteSerializer):
    name = serializers.CharField(max_length=120, required=False)
    area = serializers.DecimalField(**_AREA, min_value=Decimal("0.01"), required=False)


# --- homes ------------------------------------------------------------------


class UnitSerializer(serializers.ModelSerializer):
    """One home. ``status``, ``effective_rate`` and ``list_price`` are derived."""

    building = serializers.SerializerMethodField()
    layout = serializers.SerializerMethodField()
    price_per_m2 = MinorUnitsField(
        allow_null=True, help_text="This home's own rate, if it overrides the floor's."
    )
    effective_rate = MinorUnitsField(help_text="The rate a sale today would use.")
    list_price = serializers.SerializerMethodField()
    currency = serializers.SerializerMethodField()
    status = serializers.ChoiceField(choices=UnitStatus.choices, read_only=True)
    is_archived = serializers.BooleanField(read_only=True)

    class Meta:
        model = Unit
        fields = [
            "id",
            "building",
            "floor",
            "position",
            "number",
            "kind",
            "layout",
            "rooms_count",
            "area",
            "price_per_m2",
            "effective_rate",
            "list_price",
            "currency",
            "status",
            "withheld",
            "note",
            "is_archived",
            "archived_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    @extend_schema_field(_REF)
    def get_building(self, obj) -> dict:
        return _ref(obj.building)

    @extend_schema_field({**_REF, "nullable": True})
    def get_layout(self, obj) -> dict | None:
        return _ref(obj.layout)

    @extend_schema_field(MinorUnitsField())
    def get_list_price(self, obj) -> int:
        return list_price(obj.area, obj.effective_rate or 0)

    def get_currency(self, obj) -> str:
        return obj.building.currency


class UnitPatchSerializer(serializers.Serializer):
    floor = serializers.IntegerField(required=False)
    position = serializers.IntegerField(min_value=0, required=False)
    number = serializers.CharField(max_length=20, required=False)
    kind = serializers.ChoiceField(choices=UnitKind.choices, required=False)
    layout_id = serializers.UUIDField(required=False, allow_null=True)
    area = serializers.DecimalField(**_AREA, min_value=Decimal("0.01"), required=False)
    rooms_count = serializers.IntegerField(min_value=0, required=False)
    price_per_m2 = RateField(required=False, allow_null=True)
    withheld = serializers.BooleanField(required=False)
    note = serializers.CharField(required=False, allow_blank=True)


class UnitWriteSerializer(UnitPatchSerializer):
    building_id = serializers.UUIDField()
    floor = serializers.IntegerField()
    number = serializers.CharField(max_length=20)


class GenerateUnitsSerializer(serializers.Serializer):
    floor_from = serializers.IntegerField()
    floor_to = serializers.IntegerField()
    layout_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=50,
        help_text="One floor read left to right: one layout per home on the floor.",
    )
    numbering = serializers.ChoiceField(
        choices=[("sequential", "1, 2, 3 … up the building"), ("by_floor", "101, 102 … 901")],
        required=False,
    )
    start_number = serializers.IntegerField(min_value=1, required=False)
    kind = serializers.ChoiceField(choices=UnitKind.choices, required=False)


class GenerateUnitsResultSerializer(serializers.Serializer):
    created = serializers.IntegerField()
    units = UnitSerializer(many=True)


# --- the chessboard and the summary -----------------------------------------


class ChessUnitSerializer(serializers.Serializer):
    id = serializers.UUIDField(source="unit.pk")
    number = serializers.CharField(source="unit.number")
    position = serializers.IntegerField(source="unit.position")
    kind = serializers.ChoiceField(choices=UnitKind.choices, source="unit.kind")
    layout = serializers.SerializerMethodField()
    rooms_count = serializers.IntegerField(source="unit.rooms_count")
    area = serializers.DecimalField(**_AREA, source="unit.area")
    status = serializers.ChoiceField(choices=UnitStatus.choices, source="unit.status")
    effective_rate = MinorUnitsField(source="unit.effective_rate")
    list_price = MinorUnitsField()
    buyer = serializers.SerializerMethodField(
        help_text="Who holds or bought it. Null unless the caller may see sales."
    )

    @extend_schema_field({**_REF, "nullable": True})
    def get_layout(self, row) -> dict | None:
        return _ref(row["unit"].layout)

    @extend_schema_field({**_REF, "nullable": True})
    def get_buyer(self, row) -> dict | None:
        return row["buyer"]


class ChessFloorSerializer(serializers.Serializer):
    floor = serializers.IntegerField()
    units = ChessUnitSerializer(many=True)


class ChessboardSerializer(serializers.Serializer):
    building = serializers.SerializerMethodField()
    currency = serializers.CharField(source="building.currency")
    floors = ChessFloorSerializer(many=True)

    @extend_schema_field(_REF)
    def get_building(self, board) -> dict:
        return _ref(board["building"])


class StatusCountSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=UnitStatus.choices)
    count = serializers.IntegerField()
    area = serializers.DecimalField(max_digits=14, decimal_places=AREA_PLACES)


class SalesMoneySerializer(serializers.Serializer):
    """One currency's contracts. Never added to another's."""

    currency = serializers.CharField()
    sales = serializers.IntegerField()
    contracted = MinorUnitsField()
    collected = MinorUnitsField(help_text="Paid against the contracts' instalments.")
    outstanding = MinorUnitsField()
    overdue = MinorUnitsField()


class BuildingSummarySerializer(serializers.Serializer):
    units = serializers.IntegerField()
    by_status = StatusCountSerializer(many=True)
    money = SalesMoneySerializer(many=True, help_text="Empty unless the caller may see sales.")


# --- selling ----------------------------------------------------------------


class ReserveSerializer(serializers.Serializer):
    client_id = serializers.UUIDField()
    reserved_until = serializers.DateField(help_text="The last day the home is held, inclusive.")
    note = serializers.CharField(max_length=255, required=False, allow_blank=True)


class ReservationSerializer(serializers.ModelSerializer):
    unit = serializers.SerializerMethodField()
    client = serializers.SerializerMethodField()
    is_active = serializers.SerializerMethodField()
    created_by = UserSerializer(read_only=True)

    class Meta:
        model = Reservation
        fields = [
            "id",
            "unit",
            "client",
            "reserved_until",
            "note",
            "is_active",
            "sale",
            "cancelled_at",
            "created_by",
            "created_at",
        ]
        read_only_fields = fields

    @extend_schema_field(_UNIT_REF)
    def get_unit(self, obj) -> dict:
        return _unit_ref(obj.unit)

    @extend_schema_field(_REF)
    def get_client(self, obj) -> dict:
        return _ref(obj.client)

    def get_is_active(self, obj) -> bool:
        return obj.is_active()


class SellSerializer(serializers.Serializer):
    client_id = serializers.UUIDField()
    signed_on = serializers.DateField(required=False)
    discount = serializers.IntegerField(min_value=0, required=False, help_text="Minor units.")
    down_payment = serializers.IntegerField(
        min_value=0, required=False, help_text="Minor units, due on the day of signing."
    )
    months = serializers.IntegerField(
        min_value=0,
        max_value=240,
        required=False,
        help_text="Monthly instalments after the down payment. 0 = paid whole on signing.",
    )
    first_due_on = serializers.DateField(
        required=False, help_text="First monthly instalment. Defaults to a month after signing."
    )
    number = serializers.CharField(max_length=40, required=False, allow_blank=True)
    note = serializers.CharField(required=False, allow_blank=True)


class SaleSerializer(serializers.ModelSerializer):
    unit = serializers.SerializerMethodField()
    client = serializers.SerializerMethodField()
    price_per_m2 = MinorUnitsField()
    list_price = MinorUnitsField()
    discount = MinorUnitsField()
    price = MinorUnitsField()
    down_payment = MinorUnitsField()
    is_cancelled = serializers.BooleanField(read_only=True)
    created_by = UserSerializer(read_only=True)
    collected = serializers.SerializerMethodField()
    outstanding = serializers.SerializerMethodField()

    class Meta:
        model = Sale
        fields = [
            "id",
            "unit",
            "client",
            "number",
            "signed_on",
            "area",
            "price_per_m2",
            "list_price",
            "discount",
            "price",
            "currency",
            "down_payment",
            "collected",
            "outstanding",
            "months",
            "schedule",
            "note",
            "is_cancelled",
            "cancelled_at",
            "cancel_reason",
            "created_by",
            "created_at",
        ]
        read_only_fields = fields

    @extend_schema_field(_UNIT_REF)
    def get_unit(self, obj) -> dict:
        return _unit_ref(obj.unit)

    @extend_schema_field(_REF)
    def get_client(self, obj) -> dict:
        return _ref(obj.client)

    def _collected(self, obj) -> int:
        # A list passes every row's figure in at once (two queries a page);
        # a single contract — its detail, its signing, its cancelling — asks
        # for its own.
        known = self.context.get("collected")
        if known is None:
            known = collected_by_sale([obj])
        return known.get(obj.pk, 0)

    @extend_schema_field(OpenApiTypes.INT)
    def get_collected(self, obj) -> int:
        """Minor units paid against this contract's instalments."""
        return self._collected(obj)

    @extend_schema_field(OpenApiTypes.INT)
    def get_outstanding(self, obj) -> int:
        """Minor units of the price not yet paid against its instalments."""
        return max(obj.price - self._collected(obj), 0)


class CancelSaleSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=255, required=False, allow_blank=True)


# --- materials --------------------------------------------------------------


class NormSerializer(serializers.ModelSerializer):
    product = serializers.SerializerMethodField()

    class Meta:
        model = MaterialNorm
        fields = ["id", "product", "quantity", "note", "updated_at"]
        read_only_fields = fields

    @extend_schema_field(_PRODUCT_REF)
    def get_product(self, obj) -> dict:
        return _product(obj.product)


class NormWriteSerializer(serializers.Serializer):
    product_id = serializers.UUIDField()
    quantity = serializers.DecimalField(
        **_QUANTITY, min_value=Decimal("0"), help_text="0 removes the line."
    )
    note = serializers.CharField(max_length=255, required=False, allow_blank=True)


class MaterialRowSerializer(serializers.Serializer):
    product = serializers.SerializerMethodField()
    planned = serializers.DecimalField(**_QUANTITY)
    used = serializers.DecimalField(**_QUANTITY)
    remaining = serializers.DecimalField(**_QUANTITY)
    in_stock = serializers.DecimalField(**_QUANTITY, help_text="In every yard of the team.")
    on_site = serializers.DecimalField(
        **_QUANTITY, allow_null=True, help_text="In the building's own warehouse, if it has one."
    )
    to_buy = serializers.DecimalField(**_QUANTITY)
    estimated_cost = MinorUnitsField(help_text="Planned quantity at today's list price.")
    currency = serializers.CharField()

    @extend_schema_field(_PRODUCT_REF)
    def get_product(self, row) -> dict:
        return _product(row["product"])


class CurrencyAmountSerializer(serializers.Serializer):
    currency = serializers.CharField()
    amount = MinorUnitsField()


class MaterialPlanSerializer(serializers.Serializer):
    rows = MaterialRowSerializer(many=True)
    estimated_cost = CurrencyAmountSerializer(many=True)


def _product(product) -> dict:
    return {
        "id": str(product.pk),
        "name": product.name,
        "code": product.code,
        "unit": product.unit,
    }
