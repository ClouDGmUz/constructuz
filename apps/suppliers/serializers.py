"""Supplier serializers.

Reads and writes are separate classes, as everywhere else in this codebase:
the read shape carries what a screen shows, the write shape only what a caller
may set. Phones go through ``PhoneField``, so the API and the service agree on
what ``90 123 45 67`` is.
"""

from __future__ import annotations

from rest_framework import serializers

from apps.core.serializers import PhoneField
from apps.users.serializers import UserSerializer

from .models import Supplier


class SupplierSerializer(serializers.ModelSerializer):
    """One supplier, as the list shows it."""

    created_by = UserSerializer(read_only=True)
    is_archived = serializers.BooleanField(read_only=True)

    class Meta:
        model = Supplier
        fields = [
            "id",
            "name",
            "contact_name",
            "phone",
            "address",
            "note",
            "is_active",
            "is_archived",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class SupplierWriteSerializer(serializers.Serializer):
    """Add a supplier. Only the name is required."""

    name = serializers.CharField(max_length=160)
    contact_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    phone = PhoneField(max_length=20, required=False, allow_blank=True)
    address = serializers.CharField(max_length=255, required=False, allow_blank=True)
    note = serializers.CharField(required=False, allow_blank=True)


class SupplierPatchSerializer(serializers.Serializer):
    """Change what the list says about a supplier.

    ``is_active`` is not offered: archiving is ``DELETE`` and bringing one back
    is ``POST .../restore/``, so there is exactly one way across that line.
    """

    name = serializers.CharField(max_length=160, required=False)
    contact_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    phone = PhoneField(max_length=20, required=False, allow_blank=True)
    address = serializers.CharField(max_length=255, required=False, allow_blank=True)
    note = serializers.CharField(required=False, allow_blank=True)
