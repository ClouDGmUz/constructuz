"""Supplier filters.

The free-text box is DRF's ``SearchFilter`` (``?search=``), as on the price
list and the client list.
"""

from __future__ import annotations

from django_filters import rest_framework as filters

from .models import Supplier


class SupplierFilter(filters.FilterSet):
    archived = filters.BooleanFilter(method="_archived", label="Show archived suppliers only")

    class Meta:
        model = Supplier
        fields = []

    def filter_queryset(self, queryset):
        """Hide archived suppliers unless the caller asked about them.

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
