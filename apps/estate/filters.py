"""Estate filters.

Each list hides archived rows unless ``archived`` asks about them, decided here
rather than in the view, as the warehouse and supplier lists do it.
"""

from __future__ import annotations

from django.utils import timezone
from django_filters import rest_framework as filters

from .models import (
    Building,
    BuildingStage,
    Layout,
    Reservation,
    Sale,
    Site,
    Unit,
    UnitKind,
    UnitStatus,
)


class _ArchiveFilter(filters.FilterSet):
    archived = filters.BooleanFilter(method="_archived", label="Show archived rows only")

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        if self.form.cleaned_data.get("archived") is None:
            queryset = queryset.live()
        return queryset

    def _archived(self, queryset, name, value):
        return queryset.archived() if value else queryset.live()


class SiteFilter(_ArchiveFilter):
    class Meta:
        model = Site
        fields = []


class BuildingFilter(_ArchiveFilter):
    site = filters.UUIDFilter(field_name="site_id")
    stage = filters.ChoiceFilter(choices=BuildingStage.choices)

    class Meta:
        model = Building
        fields = []


class LayoutFilter(_ArchiveFilter):
    rooms = filters.NumberFilter(field_name="rooms_count")

    class Meta:
        model = Layout
        fields = []


class UnitFilter(_ArchiveFilter):
    building = filters.UUIDFilter(field_name="building_id")
    site = filters.UUIDFilter(field_name="building__site_id")
    floor = filters.NumberFilter()
    layout = filters.UUIDFilter(field_name="layout_id")
    kind = filters.ChoiceFilter(choices=UnitKind.choices)
    # An annotation, not a column: see UnitQuerySet.with_status.
    status = filters.ChoiceFilter(choices=UnitStatus.choices)
    rooms = filters.NumberFilter(field_name="rooms_count")
    area_min = filters.NumberFilter(field_name="area", lookup_expr="gte")
    area_max = filters.NumberFilter(field_name="area", lookup_expr="lte")

    class Meta:
        model = Unit
        fields = []


class ReservationFilter(filters.FilterSet):
    unit = filters.UUIDFilter(field_name="unit_id")
    client = filters.UUIDFilter(field_name="client_id")
    building = filters.UUIDFilter(field_name="unit__building_id")
    active = filters.BooleanFilter(method="_active", label="Only holds still in force")

    class Meta:
        model = Reservation
        fields = []

    def _active(self, queryset, name, value):
        live = queryset.open().filter(reserved_until__gte=timezone.localdate())
        return live if value else queryset.exclude(pk__in=live.values("pk"))


class SaleFilter(filters.FilterSet):
    unit = filters.UUIDFilter(field_name="unit_id")
    client = filters.UUIDFilter(field_name="client_id")
    building = filters.UUIDFilter(field_name="unit__building_id")
    cancelled = filters.BooleanFilter(field_name="cancelled_at", lookup_expr="isnull", exclude=True)
    signed_after = filters.DateFilter(field_name="signed_on", lookup_expr="gte")
    signed_before = filters.DateFilter(field_name="signed_on", lookup_expr="lte")

    class Meta:
        model = Sale
        fields = []
