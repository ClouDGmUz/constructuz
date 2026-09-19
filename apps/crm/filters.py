"""Client list filters.

Every filter here narrows an index in :class:`~apps.crm.models.Client.Meta`.
The free-text box is DRF's ``SearchFilter`` (``?search=``) rather than a filter
field, because it spans several columns and is the one query that cannot be
served from an index.
"""

from __future__ import annotations

from django_filters import rest_framework as filters

from .models import Client, ClientKind, ClientSource, ClientStatus


class ClientFilter(filters.FilterSet):
    status = filters.MultipleChoiceFilter(choices=ClientStatus.choices)
    kind = filters.ChoiceFilter(choices=ClientKind.choices)
    source = filters.MultipleChoiceFilter(choices=ClientSource.choices)

    owner = filters.UUIDFilter(field_name="owner_id")
    unassigned = filters.BooleanFilter(
        field_name="owner", lookup_expr="isnull", label="Only clients with no owner"
    )

    region = filters.CharFilter(lookup_expr="iexact")
    district = filters.CharFilter(lookup_expr="iexact")
    city = filters.CharFilter(lookup_expr="iexact")
    country = filters.CharFilter(lookup_expr="iexact")

    has_phone = filters.BooleanFilter(method="_has_phone", label="Has a phone number")
    has_email = filters.BooleanFilter(method="_has_email", label="Has an email address")
    has_coordinates = filters.BooleanFilter(
        field_name="latitude", lookup_expr="isnull", exclude=True, label="Has coordinates"
    )

    created_after = filters.DateTimeFilter(field_name="created_at", lookup_expr="gte")
    created_before = filters.DateTimeFilter(field_name="created_at", lookup_expr="lte")

    archived = filters.BooleanFilter(method="_archived", label="Show archived clients only")

    class Meta:
        model = Client
        fields = ["status", "kind", "source", "owner", "region", "district", "city", "country"]

    def filter_queryset(self, queryset):
        """Hide archived clients unless the caller asked about them.

        The default lives here rather than in the view so that "which side of
        the archive line is this list on" is decided in exactly one place, and
        an unfiltered queryset reaching this class still comes out scoped.
        """
        queryset = super().filter_queryset(queryset)
        if self.form.cleaned_data.get("archived") is None:
            queryset = queryset.live()
        return queryset

    def _has_phone(self, queryset, name, value):
        return queryset.exclude(phone="") if value else queryset.filter(phone="")

    def _has_email(self, queryset, name, value):
        return queryset.exclude(email="") if value else queryset.filter(email="")

    def _archived(self, queryset, name, value):
        """``?archived=true`` swaps the list over to the archive."""
        return queryset.archived() if value else queryset.live()
