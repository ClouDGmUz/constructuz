"""Price list filters.

The free-text box is DRF's ``SearchFilter`` (``?search=``) rather than a filter
field here, as in the CRM: it spans several columns and is the one query that
cannot be served from an index.
"""

from __future__ import annotations

from django_filters import rest_framework as filters

from apps.crm.models import Currency

from .models import Product, ProductUnit


class ProductFilter(filters.FilterSet):
    category = filters.UUIDFilter(field_name="category_id")
    uncategorised = filters.BooleanFilter(
        field_name="category", lookup_expr="isnull", label="Only products with no category"
    )

    unit = filters.MultipleChoiceFilter(choices=ProductUnit.choices)
    currency = filters.ChoiceFilter(choices=Currency.choices)

    price_min = filters.NumberFilter(field_name="price", lookup_expr="gte")
    price_max = filters.NumberFilter(field_name="price", lookup_expr="lte")

    created_after = filters.DateTimeFilter(field_name="created_at", lookup_expr="gte")
    created_before = filters.DateTimeFilter(field_name="created_at", lookup_expr="lte")

    archived = filters.BooleanFilter(method="_archived", label="Show archived products only")

    class Meta:
        model = Product
        fields = ["category", "unit", "currency"]

    def filter_queryset(self, queryset):
        """Hide archived products unless the caller asked about them.

        The default lives here rather than in the view so that "which side of
        the archive line is this list on" is decided in exactly one place.
        """
        queryset = super().filter_queryset(queryset)
        if self.form.cleaned_data.get("archived") is None:
            queryset = queryset.live()
        return queryset

    def _archived(self, queryset, name, value):
        """``?archived=true`` swaps the list over to the archive."""
        return queryset.archived() if value else queryset.live()
