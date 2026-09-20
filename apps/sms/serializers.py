"""Request bodies for the team's SMS provider settings."""

from __future__ import annotations

from rest_framework import serializers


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
