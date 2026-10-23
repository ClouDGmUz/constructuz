"""Billing serializers.

Amounts go over the wire as integer minor units under their own field name,
alongside a pre-formatted display string. A client should never have to know
that UZS has two decimal places to render a price correctly, and it should
never do arithmetic on a float it parsed out of "12 000,50 so'm".
"""

from __future__ import annotations

from rest_framework import serializers

from .models import Invoice, InvoiceLine, Payment, Plan, Subscription
from .money import format_minor


class MoneyField(serializers.IntegerField):
    """Minor units in, minor units out. Documented, so nobody guesses."""

    def __init__(self, **kwargs):
        kwargs.setdefault("read_only", True)
        kwargs.setdefault(
            "help_text", "Integer amount in minor units of the accompanying currency."
        )
        super().__init__(**kwargs)


class PlanSerializer(serializers.ModelSerializer):
    price = MoneyField()
    seat_price = MoneyField()
    price_display = serializers.SerializerMethodField()
    seat_price_display = serializers.SerializerMethodField()

    class Meta:
        model = Plan
        fields = [
            "id",
            "code",
            "name",
            "description",
            "currency",
            "price",
            "price_display",
            "seat_price",
            "seat_price_display",
            "included_seats",
            "max_seats",
            "period",
            "trial_days",
            "is_default",
        ]
        read_only_fields = fields

    def get_price_display(self, obj: Plan) -> str:
        return format_minor(obj.price, obj.currency)

    def get_seat_price_display(self, obj: Plan) -> str:
        return format_minor(obj.seat_price, obj.currency)


class SubscriptionSerializer(serializers.ModelSerializer):
    plan = PlanSerializer(read_only=True)
    is_usable = serializers.BooleanField(read_only=True)
    seats_used = serializers.IntegerField(read_only=True)
    seats_available = serializers.IntegerField(read_only=True)
    days_remaining = serializers.IntegerField(read_only=True, allow_null=True)
    expires_at = serializers.DateTimeField(source="effective_end", read_only=True)

    class Meta:
        model = Subscription
        fields = [
            "id",
            "plan",
            "status",
            "is_usable",
            "seats",
            "seats_used",
            "seats_available",
            "current_period_start",
            "current_period_end",
            "trial_end",
            "expires_at",
            "days_remaining",
            "cancel_at_period_end",
            "canceled_at",
            "created_at",
        ]
        read_only_fields = fields


class InvoiceLineSerializer(serializers.ModelSerializer):
    unit_amount = MoneyField()
    amount = MoneyField()

    class Meta:
        model = InvoiceLine
        fields = ["kind", "description", "quantity", "unit_amount", "amount"]
        read_only_fields = fields


class PaymentSerializer(serializers.ModelSerializer):
    amount = MoneyField()

    class Meta:
        model = Payment
        fields = ["id", "gateway", "external_id", "amount", "currency", "status", "paid_at"]
        read_only_fields = fields


class InvoiceSerializer(serializers.ModelSerializer):
    lines = InvoiceLineSerializer(many=True, read_only=True)
    payments = PaymentSerializer(many=True, read_only=True)
    total = MoneyField()
    total_display = serializers.SerializerMethodField()

    class Meta:
        model = Invoice
        fields = [
            "id",
            "number",
            "kind",
            "status",
            "currency",
            "total",
            "total_display",
            "seats_delta",
            "period_months",
            "grants_lifetime",
            "due_at",
            "paid_at",
            "created_at",
            "lines",
            "payments",
        ]
        read_only_fields = fields

    def get_total_display(self, obj: Invoice) -> str:
        return format_minor(obj.total, obj.currency)


class CheckoutSerializer(serializers.Serializer):
    """How to pay one invoice, as returned by the chosen gateway."""

    gateway = serializers.CharField(read_only=True)
    invoice_number = serializers.CharField(read_only=True)
    amount = MoneyField()
    currency = serializers.CharField(read_only=True)
    url = serializers.CharField(read_only=True, allow_blank=True)
    method = serializers.CharField(read_only=True)
    external_id = serializers.CharField(read_only=True, allow_blank=True)
    instructions = serializers.CharField(read_only=True, allow_blank=True)
    details = serializers.DictField(read_only=True)


class InvoiceWithCheckoutSerializer(serializers.Serializer):
    """What every "buy something" endpoint answers with.

    The invoice says what is owed; the checkout says how to settle it. Both are
    returned together so a client never has to make a second call before it can
    show a payment screen.
    """

    invoice = InvoiceSerializer(read_only=True)
    checkout = CheckoutSerializer(read_only=True)
    subscription = SubscriptionSerializer(read_only=True)


class EntitlementSerializer(serializers.Serializer):
    """The paywall's own answer, for a client that only wants a yes or no."""

    source = serializers.ChoiceField(
        choices=["local", "hub"],
        read_only=True,
        help_text="Who decided: in-product billing or the vendor hub's licence.",
    )
    account_id = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Vendor hub payment id (CON-0001) to pay into; null under local billing.",
    )
    active = serializers.BooleanField(read_only=True)
    enforced = serializers.BooleanField(read_only=True)
    status = serializers.CharField(read_only=True)
    reason = serializers.CharField(read_only=True, allow_blank=True)
    plan = serializers.CharField(read_only=True, allow_null=True)
    # Null under the hub when the plan sets no seat limit.
    seats = serializers.IntegerField(read_only=True, allow_null=True)
    seats_used = serializers.IntegerField(read_only=True)
    seats_available = serializers.IntegerField(read_only=True, allow_null=True)
    expires_at = serializers.DateTimeField(read_only=True, allow_null=True)
    days_remaining = serializers.IntegerField(read_only=True, allow_null=True)


# --- request bodies --------------------------------------------------------


class SubscribeSerializer(serializers.Serializer):
    plan = serializers.SlugField(help_text="Plan code, from GET /billing/plans/.")
    seats = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="Total seats to buy, including the ones the licence covers. "
        "Defaults to the plan's included seats, or the team's current size.",
    )
    gateway = serializers.SlugField(required=False, help_text="Defaults to the configured one.")
    return_url = serializers.URLField(required=False, allow_blank=True)


class PurchaseSeatsSerializer(serializers.Serializer):
    additional = serializers.IntegerField(min_value=1, help_text="How many more seats to buy.")
    gateway = serializers.SlugField(required=False)
    return_url = serializers.URLField(required=False, allow_blank=True)


class RenewSerializer(serializers.Serializer):
    gateway = serializers.SlugField(required=False)
    return_url = serializers.URLField(required=False, allow_blank=True)


class CancelSerializer(serializers.Serializer):
    at_period_end = serializers.BooleanField(
        default=True,
        help_text="True keeps access until the paid period runs out; " "False ends it immediately.",
    )


class CheckoutRequestSerializer(serializers.Serializer):
    gateway = serializers.SlugField(required=False)
    return_url = serializers.URLField(required=False, allow_blank=True)
