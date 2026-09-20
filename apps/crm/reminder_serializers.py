"""Request and response shapes for the reminder settings and log."""

from __future__ import annotations

from rest_framework import serializers

from apps.sms.templating import extract_variables

from .models import ALLOWED_REMINDER_VARIABLES, PaymentReminder, ReminderSettings


def _clean_offsets(value):
    if not isinstance(value, list) or not all(
        isinstance(item, int) and not isinstance(item, bool) and 0 < item <= 365 for item in value
    ):
        raise serializers.ValidationError("Use positive whole numbers of days.")
    return sorted(set(value))


class ReminderSettingsSerializer(serializers.ModelSerializer):
    before_offsets = serializers.ListField(child=serializers.IntegerField(), required=False)
    overdue_offsets = serializers.ListField(child=serializers.IntegerField(), required=False)

    class Meta:
        model = ReminderSettings
        fields = [
            "is_enabled",
            "before_offsets",
            "on_due",
            "overdue_offsets",
            "before_body",
            "due_body",
            "overdue_body",
        ]

    def validate_before_offsets(self, value):
        return _clean_offsets(value)

    def validate_overdue_offsets(self, value):
        return _clean_offsets(value)

    def validate(self, attrs):
        for field in ("before_body", "due_body", "overdue_body"):
            body = attrs.get(field, getattr(self.instance, field, "") if self.instance else "")
            unknown = set(extract_variables(body or "")) - ALLOWED_REMINDER_VARIABLES
            if unknown:
                raise serializers.ValidationError(
                    {field: f"Unknown variables: {', '.join(sorted(unknown))}."}
                )
        return attrs


class PaymentReminderSerializer(serializers.ModelSerializer):
    installment_due_on = serializers.DateField(source="installment.due_on", read_only=True)
    amount = serializers.IntegerField(source="installment.amount", read_only=True)
    currency = serializers.CharField(source="installment.currency", read_only=True)

    class Meta:
        model = PaymentReminder
        fields = [
            "id",
            "installment",
            "installment_due_on",
            "amount",
            "currency",
            "offset_days",
            "is_manual",
            "due_on",
            "template_code",
            "status",
            "reason",
            "created_at",
        ]
