"""Supplier serializers.

Reads and writes are separate classes, as everywhere else in this codebase:
the read shape carries what a screen shows, the write shape only what a caller
may set. Phones go through ``PhoneField``, so the API and the service agree on
what ``90 123 45 67`` is.
"""

from __future__ import annotations

from decimal import Decimal

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.billing.money import format_minor
from apps.core.serializers import PhoneField
from apps.crm.models import Currency
from apps.crm.serializers import AmountField, MinorUnitsField
from apps.users.serializers import UserSerializer

from .models import Supplier, SupplierEntry, SupplierEntryKind


class SupplierBalanceSerializer(serializers.Serializer):
    """What the team owes one supplier in one currency. Never added to another."""

    currency = serializers.CharField()
    balance = MinorUnitsField(help_text="Positive means the team owes this much.")
    balance_display = serializers.CharField()


#: The annotation the list puts on each row, one per currency.
BALANCE_ANNOTATION = "owed_{currency}"


class SupplierSerializer(serializers.ModelSerializer):
    """One supplier, as the list shows it.

    ``balances`` is filled only for a caller who may see what the team owes —
    the view annotates it for them and not for anyone else — and is null
    otherwise, so a member reading the directory never receives the figures.
    """

    created_by = UserSerializer(read_only=True)
    is_archived = serializers.BooleanField(read_only=True)
    balances = serializers.SerializerMethodField()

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
            "balances",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    @extend_schema_field(SupplierBalanceSerializer(many=True, allow_null=True))
    def get_balances(self, obj) -> list[dict] | None:
        """Every currency that is not zero, read off the list's annotation."""
        if not self.context.get("with_balances"):
            return None
        rows = []
        for currency in Currency.values:
            total = getattr(obj, BALANCE_ANNOTATION.format(currency=currency), None) or 0
            if total:
                rows.append(
                    {
                        "currency": currency,
                        "balance": total,
                        "balance_display": format_minor(total, currency),
                    }
                )
        return rows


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


# --- the payables book ------------------------------------------------------


class SupplierEntryLineSerializer(serializers.Serializer):
    """One product on an invoice, as the statement shows it."""

    product = serializers.SerializerMethodField()
    warehouse = serializers.SerializerMethodField()
    # Signed like the stock book: a return's lines are negative.
    quantity = serializers.DecimalField(max_digits=14, decimal_places=3)
    unit_price = MinorUnitsField(allow_null=True)
    cost = MinorUnitsField(allow_null=True)

    @extend_schema_field(
        {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "unit": {"type": "string"},
            },
        }
    )
    def get_product(self, obj) -> dict:
        return {"id": str(obj.product_id), "name": obj.product.name, "unit": obj.product.unit}

    @extend_schema_field(
        {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
    )
    def get_warehouse(self, obj) -> dict:
        return {"id": str(obj.warehouse_id), "name": obj.warehouse.name}


class SupplierEntrySerializer(serializers.ModelSerializer):
    amount_display = serializers.CharField(source="display_amount", read_only=True)
    created_by = UserSerializer(read_only=True)
    is_reversed = serializers.BooleanField(read_only=True)
    cashbox = serializers.SerializerMethodField()
    # The goods an invoice listed, empty for one that was an amount alone.
    lines = SupplierEntryLineSerializer(source="stock_movements", many=True, read_only=True)

    class Meta:
        model = SupplierEntry
        fields = [
            "id",
            "supplier",
            "kind",
            # Signed: positive means the team owes more. The sign belongs to
            # the book, not to the caller — see the write serializer.
            "amount",
            "amount_display",
            "currency",
            "occurred_on",
            "description",
            "reference",
            "cashbox",
            "lines",
            "reverses",
            "reversal_reason",
            "is_reversed",
            "created_by",
            "created_at",
        ]
        read_only_fields = fields

    @extend_schema_field(
        {
            "type": "object",
            "nullable": True,
            "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
        }
    )
    def get_cashbox(self, obj) -> dict | None:
        """The box a payment left, so the statement can say where the money went."""
        if obj.cashbox_entry is None:
            return None
        box = obj.cashbox_entry.cashbox
        return {"id": str(box.pk), "name": box.name}


class SupplierEntryLineWriteSerializer(serializers.Serializer):
    """One product on an invoice: how much, and what one unit cost."""

    product_id = serializers.UUIDField()
    quantity = serializers.DecimalField(
        max_digits=14,
        decimal_places=3,
        min_value=Decimal("0.001"),
        help_text="How many of the product's unit. Up to three decimal places.",
    )
    unit_price = serializers.IntegerField(
        min_value=0, help_text="What one unit cost, in minor units of the entry's currency."
    )


class SupplierEntryWriteSerializer(serializers.Serializer):
    """Record a purchase, payment or return. ``amount`` is positive.

    A purchase or a return may list its goods in ``lines`` instead, with the
    ``warehouse_id`` they arrive in or leave from; the amount is then their
    total, and may be left out.
    """

    kind = serializers.ChoiceField(
        # A reversal is never typed in; it is posted against an existing row.
        choices=[
            (choice, label)
            for choice, label in SupplierEntryKind.choices
            if choice != SupplierEntryKind.REVERSAL
        ],
    )
    amount = AmountField(required=False)
    currency = serializers.ChoiceField(choices=Currency.choices, default=Currency.UZS)
    occurred_on = serializers.DateField(
        required=False, help_text="The day it happened. Defaults to today."
    )
    description = serializers.CharField(max_length=255, required=False, allow_blank=True)
    reference = serializers.CharField(max_length=64, required=False, allow_blank=True)
    warehouse_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="With `lines`: the warehouse the goods arrive in or leave from.",
    )
    lines = SupplierEntryLineWriteSerializer(many=True, required=False)
    cashbox_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Payments only: the cashbox the money leaves. Omit to record the debt alone.",
    )
    cashbox_reason = serializers.SlugField(
        max_length=48,
        required=False,
        allow_blank=True,
        help_text="With `cashbox_id`: the team's reason code the expense is filed under.",
    )

    def validate(self, attrs):
        if attrs.get("amount") is None and not attrs.get("lines"):
            raise serializers.ValidationError(
                {"amount": "Give an amount, or list the goods and let them add up."}
            )
        return attrs


class ReverseSupplierEntrySerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=255, required=False, allow_blank=True)
    occurred_on = serializers.DateField(required=False)


class SupplierStatementRowSerializer(serializers.Serializer):
    entry = SupplierEntrySerializer()
    balance = MinorUnitsField(help_text="Running balance after this entry.")
    balance_display = serializers.CharField()
