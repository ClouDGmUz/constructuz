"""Serializers for access requests."""

from __future__ import annotations

from rest_framework import serializers

from .models import AccessRequest


class AccessRequestCreateSerializer(serializers.Serializer):
    """What an applicant fills in, after the bot has proved their number.

    ``session_id`` is the refused link session, and it carries the phone. The
    form never gets to choose which number it applies for, so the row can only
    ever be about the number its owner just confirmed in Telegram.
    """

    session_id = serializers.UUIDField()
    company_name = serializers.CharField(max_length=120)
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True)
    note = serializers.CharField(max_length=2000, required=False, allow_blank=True)


class AccessRequestSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(read_only=True)

    class Meta:
        model = AccessRequest
        fields = [
            "id",
            "phone",
            "company_name",
            "first_name",
            "last_name",
            "full_name",
            "email",
            "note",
            "status",
            "created_at",
            "reviewed_at",
        ]
        read_only_fields = fields
