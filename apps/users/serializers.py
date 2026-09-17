"""User, phone-login, and password serializers."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

from apps.core.phone import normalize_phone

User = get_user_model()


class PhoneField(serializers.CharField):
    """CharField that stores and returns E.164."""

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        try:
            return normalize_phone(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages[0]) from exc


class UserSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(read_only=True)
    has_telegram = serializers.BooleanField(read_only=True)

    class Meta:
        model = User
        fields = [
            "id",
            "phone",
            "is_phone_verified",
            "telegram_username",
            "has_telegram",
            "email",
            "first_name",
            "last_name",
            "full_name",
            "is_active",
            # Read-only, and only ever true for accounts a human granted it to.
            # The client uses it to decide whether to show the operator console
            # at all; the API re-checks it on every request there, so this is a
            # hint for the interface and never the control.
            "is_staff",
            "date_joined",
        ]
        read_only_fields = [
            "id",
            "phone",
            "is_phone_verified",
            "telegram_username",
            "is_active",
            "is_staff",
            "date_joined",
        ]


# --- Telegram phone login --------------------------------------------------


class PhoneLoginStartSerializer(serializers.Serializer):
    phone = PhoneField(max_length=20)


class PhoneLoginStartResponseSerializer(serializers.Serializer):
    session_id = serializers.UUIDField()
    mode = serializers.ChoiceField(choices=["link", "code"])
    expires_at = serializers.DateTimeField()
    deep_link = serializers.CharField(required=False, allow_null=True)
    qr_svg = serializers.CharField(required=False, allow_null=True)
    bot_username = serializers.CharField(required=False, allow_null=True)


class PhoneLoginPollSerializer(serializers.Serializer):
    session_id = serializers.UUIDField()


class PhoneLoginVerifySerializer(serializers.Serializer):
    session_id = serializers.UUIDField()
    code = serializers.RegexField(r"^\d{6}$", help_text="Six-digit code sent by the bot.")


class TokenPairSerializer(serializers.Serializer):
    access = serializers.CharField()
    refresh = serializers.CharField()
    user = UserSerializer()


class PhoneLoginStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["pending", "confirmed", "expired", "failed"])
    access = serializers.CharField(required=False)
    refresh = serializers.CharField(required=False)
    user = UserSerializer(required=False)


# --- password (optional path, mainly for staff) ----------------------------


class PhoneTokenObtainPairSerializer(TokenObtainPairSerializer):
    """Password login keyed by phone. Only works for accounts that set one."""

    username_field = User.USERNAME_FIELD

    def validate(self, attrs):
        if attrs.get(self.username_field):
            try:
                attrs[self.username_field] = normalize_phone(attrs[self.username_field])
            except DjangoValidationError as exc:
                raise serializers.ValidationError({self.username_field: exc.messages[0]}) from exc
        data = super().validate(attrs)
        data["user"] = UserSerializer(self.user).data
        return data

    @classmethod
    def get_token(cls, user):
        token = super().get_token(user)
        token["phone"] = user.phone
        return token


class SetPasswordSerializer(serializers.Serializer):
    """Sets or changes a password.

    ``current_password`` is required only when the account already has a usable
    one, so a Telegram-only user can add a password without knowing a secret
    they never had.
    """

    current_password = serializers.CharField(write_only=True, required=False, allow_blank=True)
    new_password = serializers.CharField(write_only=True, validators=[validate_password])

    def validate(self, attrs):
        user = self.context["request"].user
        if user.has_usable_password():
            current = attrs.get("current_password")
            if not current or not user.check_password(current):
                raise serializers.ValidationError(
                    {"current_password": "Current password is incorrect."}
                )
        return attrs

    def save(self, **kwargs):
        user = self.context["request"].user
        user.set_password(self.validated_data["new_password"])
        user.save(update_fields=["password"])
        return user
