"""Report serializers. Read-only: a report is a question, not a row to write.

Money is integer minor units beside its currency, areas and quantities are
decimal strings, as everywhere else in the API.
"""

from __future__ import annotations

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.crm.serializers import MinorUnitsField
from apps.estate.serializers import CurrencyAmountSerializer

_REF = {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
_AREA = {"max_digits": 14, "decimal_places": 2}
_QUANTITY = {"max_digits": 16, "decimal_places": 3}


class AgingBucketsMixin(serializers.Serializer):
    current = MinorUnitsField(help_text="Owed but not yet late.")
    d1_30 = MinorUnitsField(help_text="1–30 days late.")
    d31_60 = MinorUnitsField(help_text="31–60 days late.")
    d61_90 = MinorUnitsField(help_text="61–90 days late.")
    d90 = MinorUnitsField(help_text="More than 90 days late.")


class ReceivableRowSerializer(AgingBucketsMixin):
    client = serializers.SerializerMethodField()
    currency = serializers.CharField()
    owed = MinorUnitsField()
    overdue = MinorUnitsField()
    oldest_due_on = serializers.DateField(allow_null=True)

    @extend_schema_field(_REF)
    def get_client(self, row) -> dict:
        return row["client"]


class ReceivableTotalSerializer(AgingBucketsMixin):
    currency = serializers.CharField()
    clients = serializers.IntegerField()
    owed = MinorUnitsField()


class ReceivablesSerializer(serializers.Serializer):
    as_of = serializers.DateField()
    totals = ReceivableTotalSerializer(many=True)
    rows = ReceivableRowSerializer(many=True)


class CollectionMonthSerializer(serializers.Serializer):
    month = serializers.DateField(help_text="First day of the month.")
    currency = serializers.CharField()
    past = serializers.BooleanField()
    current = serializers.BooleanField()
    due = MinorUnitsField(help_text="Instalments dated in the month.")
    collected = MinorUnitsField(help_text="Payments recorded in the month, net of reversals.")
    outstanding = MinorUnitsField(help_text="Still unpaid of the month's instalments, today.")


class CollectionsSerializer(serializers.Serializer):
    as_of = serializers.DateField()
    rows = CollectionMonthSerializer(many=True)


class SalesMonthSerializer(serializers.Serializer):
    month = serializers.DateField()
    currency = serializers.CharField()
    sold = serializers.IntegerField()
    area = serializers.DecimalField(**_AREA)
    value = MinorUnitsField()
    price_per_m2 = MinorUnitsField()
    cancelled = serializers.IntegerField()


class StockCountsSerializer(serializers.Serializer):
    open = serializers.IntegerField()
    reserved = serializers.IntegerField()
    sold = serializers.IntegerField()
    withheld = serializers.IntegerField()


class BuildingStockSerializer(serializers.Serializer):
    building = serializers.SerializerMethodField()
    currency = serializers.CharField()
    counts = StockCountsSerializer()
    unsold_area = serializers.DecimalField(**_AREA)
    unsold_value = MinorUnitsField(help_text="Open and held homes at today's list price.")
    sold_area = serializers.DecimalField(**_AREA)

    @extend_schema_field({**_REF, "properties": {**_REF["properties"], "site": {"type": "string"}}})
    def get_building(self, row) -> dict:
        building = row["building"]
        return {"id": str(building.pk), "name": building.name, "site": building.site.name}


class SalesReportSerializer(serializers.Serializer):
    since = serializers.DateField()
    until = serializers.DateField()
    months = SalesMonthSerializer(many=True)
    buildings = BuildingStockSerializer(many=True)


class PayableRowSerializer(serializers.Serializer):
    supplier = serializers.SerializerMethodField()
    currency = serializers.CharField()
    owed = MinorUnitsField(help_text="Balance today, over every row ever.")
    bought = MinorUnitsField(help_text="Purchases in the window, net of reversals.")
    paid = MinorUnitsField(help_text="Payments in the window, net of reversals.")
    last_purchase_on = serializers.DateField(allow_null=True)

    @extend_schema_field(_REF)
    def get_supplier(self, row) -> dict:
        return row["supplier"]


class PayableTotalSerializer(serializers.Serializer):
    currency = serializers.CharField()
    owed = MinorUnitsField()
    bought = MinorUnitsField()
    paid = MinorUnitsField()


class PayablesSerializer(serializers.Serializer):
    since = serializers.DateField()
    until = serializers.DateField()
    totals = PayableTotalSerializer(many=True)
    rows = PayableRowSerializer(many=True)


class ProcurementBuildingSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    remaining = serializers.DecimalField(**_QUANTITY)


class ProcurementRowSerializer(serializers.Serializer):
    product = serializers.SerializerMethodField()
    planned = serializers.DecimalField(**_QUANTITY)
    used = serializers.DecimalField(**_QUANTITY)
    remaining = serializers.DecimalField(**_QUANTITY)
    in_stock = serializers.DecimalField(**_QUANTITY)
    to_buy = serializers.DecimalField(**_QUANTITY)
    to_buy_cost = MinorUnitsField(help_text="What is to buy, at today's list price.")
    currency = serializers.CharField()
    buildings = ProcurementBuildingSerializer(many=True)

    @extend_schema_field(
        {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "code": {"type": "string"},
                "unit": {"type": "string"},
            },
        }
    )
    def get_product(self, row) -> dict:
        product = row["product"]
        return {
            "id": str(product.pk),
            "name": product.name,
            "code": product.code,
            "unit": product.unit,
        }


class ProcurementSerializer(serializers.Serializer):
    buildings = serializers.IntegerField(help_text="Live buildings not yet completed.")
    rows = ProcurementRowSerializer(many=True)
    to_buy_cost = CurrencyAmountSerializer(many=True)
