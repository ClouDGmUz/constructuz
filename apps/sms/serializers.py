"""Request bodies and response shapes for the team's SMS settings and log."""

from __future__ import annotations

from rest_framework import serializers

from .models import SmsMessage


class ProviderInstallSerializer(serializers.Serializer):
    """Credentials for one provider, keyed by the provider's own field keys."""

    credentials = serializers.DictField(
        child=serializers.CharField(allow_blank=True, trim_whitespace=False)
    )
    #: ``None`` means "make it the default if the team has none yet".
    is_default = serializers.BooleanField(required=False, default=None, allow_null=True)


class ProviderUpdateSerializer(serializers.Serializer):
    is_enabled = serializers.BooleanField(required=False)
    is_default = serializers.BooleanField(required=False)


class SmsMessageSerializer(serializers.ModelSerializer):
    """One message in the log. The body is a snapshot, never re-rendered."""

    template_code = serializers.SerializerMethodField()

    class Meta:
        model = SmsMessage
        fields = [
            "id",
            "to_phone",
            "body",
            "template_code",
            "status",
            "provider",
            "provider_status",
            "attempts",
            "parts_count",
            "cost",
            "cost_currency",
            "error",
            "sent_at",
            "delivered_at",
            "failed_at",
            "created_at",
        ]

    def get_template_code(self, obj: SmsMessage) -> str:
        return obj.template.code if obj.template_id else ""
