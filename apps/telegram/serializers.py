"""Request and response shapes for the team's Telegram bot and log."""

from __future__ import annotations

from rest_framework import serializers

from .models import TelegramBotConfig, TelegramMessage


class TelegramBotSerializer(serializers.ModelSerializer):
    """The bot's state. The token never appears — only whether one is set."""

    has_token = serializers.BooleanField(read_only=True)

    class Meta:
        model = TelegramBotConfig
        fields = [
            "bot_username",
            "is_enabled",
            "status",
            "last_checked_at",
            "last_error",
            "has_token",
        ]


class TelegramBotInstallSerializer(serializers.Serializer):
    token = serializers.CharField(trim_whitespace=True)


class TelegramMessageSerializer(serializers.ModelSerializer):
    class Meta:
        model = TelegramMessage
        fields = [
            "id",
            "recipient_user",
            "recipient_chat_id",
            "recipient_label",
            "body",
            "status",
            "attempts",
            "provider_message_id",
            "error",
            "sent_at",
            "failed_at",
            "created_at",
        ]


class TelegramSendSerializer(serializers.Serializer):
    body = serializers.CharField()
    #: Exactly one of these: a team member, or a raw chat id.
    user = serializers.UUIDField(required=False, allow_null=True)
    chat_id = serializers.IntegerField(required=False, allow_null=True)

    def validate(self, attrs):
        if not attrs.get("user") and attrs.get("chat_id") is None:
            raise serializers.ValidationError("Choose someone to send to.")
        return attrs
