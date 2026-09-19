"""Serializer fields shared across apps."""

from __future__ import annotations

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from .phone import normalize_phone


class PhoneField(serializers.CharField):
    """CharField that stores and returns E.164.

    One parser for every phone that enters the system, so the API, the bot and
    the CRM cannot disagree about what ``+998 90 123-45-67`` is. A blank value
    is only allowed through when the field itself allows blanks, and is then
    left blank rather than being sent to the parser.
    """

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if not value and self.allow_blank:
            return ""
        try:
            return normalize_phone(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages[0]) from exc
