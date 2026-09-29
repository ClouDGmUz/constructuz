"""Warehouse filters.

The free-text box is DRF's ``SearchFilter`` (``?search=``), as on the supplier
list and the price list.
"""

from __future__ import annotations

from django_filters import rest_framework as filters

from .models import StockMovement, StockMovementKind, Warehouse


class WarehouseFilter(filters.FilterSet):
    archived = filters.BooleanFilter(method="_archived", label="Show archived warehouses only")

    class Meta:
        model = Warehouse
        fields = []

    def filter_queryset(self, queryset):
        """Hide archived warehouses unless the caller asked about them.

        Here rather than in the view, so which side of the archive line a list
        is on is decided in one place — as the supplier list does it.
        """
        queryset = super().filter_queryset(queryset)
        if self.form.cleaned_data.get("archived") is None:
            queryset = queryset.live()
        return queryset

    def _archived(self, queryset, name, value):
        return queryset.archived() if value else queryset.live()


class StockMovementFilter(filters.FilterSet):
    warehouse = filters.UUIDFilter(field_name="warehouse_id")
    product = filters.UUIDFilter(field_name="product_id")
    building = filters.UUIDFilter(field_name="building_id")
    kind = filters.ChoiceFilter(choices=StockMovementKind.choices)
    occurred_after = filters.DateFilter(field_name="occurred_on", lookup_expr="gte")
    occurred_before = filters.DateFilter(field_name="occurred_on", lookup_expr="lte")

    class Meta:
        model = StockMovement
        fields = []
