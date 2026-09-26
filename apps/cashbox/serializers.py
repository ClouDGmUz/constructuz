"""Cashbox serializers.

Reads and writes are separate classes, as in the CRM: the read shape carries
derived values a screen needs — a balance, a formatted amount, the person who
entered it — and the write shape carries only what a caller may set.

Amounts go over the wire as integer minor units under their own field name,
alongside a pre-formatted display string. A client should never have to know
that UZS has two decimal places to render a figure, and it should never do
arithmetic on a float it parsed out of "12 000,50 so'm".

On the way in, an amount is **always positive**. Which way it moves the balance
is the entry kind's business, not the caller's — see
:mod:`apps.cashbox.services`.
"""

from __future__ import annotations

from django.db.models import Sum
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.billing.money import format_minor
from apps.crm.models import Currency
from apps.users.serializers import UserSerializer

from .models import (
    Cashbox,
    CashboxEntry,
    CashboxEntryKind,
    CashboxKind,
    CashboxReason,
    CashboxReasonDirection,
)


class MinorUnitsField(serializers.IntegerField):
    """Read side: whatever the database holds, in minor units."""

    def __init__(self, **kwargs):
        kwargs.setdefault("read_only", True)
        kwargs.setdefault(
            "help_text", "Integer amount in minor units of the accompanying currency."
        )
        super().__init__(**kwargs)


class AmountField(serializers.IntegerField):
    """Write side: always positive. The kind decides which way it moves."""

    def __init__(self, **kwargs):
        kwargs.setdefault("min_value", 1)
        kwargs.setdefault(
            "help_text",
            "Positive integer in minor units (1500000 = 15000.00). The entry "
            "kind decides whether it raises or lowers the balance.",
        )
        super().__init__(**kwargs)


class CashboxSerializer(serializers.ModelSerializer):
    """One box, with what it holds.

    ``balance`` comes from an annotation the viewset adds, so a list of thirty
    boxes is still one query. It is never a stored column: see the module
    docstring in :mod:`apps.cashbox.models`.
    """

    is_closed = serializers.BooleanField(read_only=True)
    balance = serializers.SerializerMethodField()
    balance_display = serializers.SerializerMethodField()
    movements = serializers.IntegerField(read_only=True)
    created_by = UserSerializer(read_only=True)

    class Meta:
        model = Cashbox
        fields = [
            "id",
            "name",
            "kind",
            "currency",
            "note",
            "balance",
            "balance_display",
            "movements",
            "is_closed",
            "closed_at",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    @staticmethod
    def _total(obj) -> int:
        annotated = getattr(obj, "total", None)
        if annotated is not None:
            return annotated
        # A box serialized outside the annotated queryset — the create
        # response, for one — still has to answer the question honestly.
        return obj.entries.aggregate(total=Sum("amount"))["total"] or 0

    def get_balance(self, obj) -> int:
        return self._total(obj)

    def get_balance_display(self, obj) -> str:
        return format_minor(self._total(obj), obj.currency)


class CashboxWriteSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=120)
    kind = serializers.ChoiceField(choices=CashboxKind.choices, default=CashboxKind.CASH)
    currency = serializers.ChoiceField(
        choices=Currency.choices,
        default=Currency.UZS,
        help_text="Fixed once the box exists: every row under it was counted in it.",
    )
    note = serializers.CharField(required=False, allow_blank=True)


class CashboxPatchSerializer(serializers.Serializer):
    """Everything optional, and the currency deliberately absent."""

    name = serializers.CharField(max_length=120, required=False)
    kind = serializers.ChoiceField(choices=CashboxKind.choices, required=False)
    note = serializers.CharField(required=False, allow_blank=True)


class CashboxEntrySerializer(serializers.ModelSerializer):
    amount_display = serializers.CharField(source="display_amount", read_only=True)
    currency = serializers.CharField(read_only=True)
    direction = serializers.CharField(read_only=True)
    is_reversed = serializers.BooleanField(read_only=True)
    reason = serializers.SlugRelatedField(slug_field="code", read_only=True)
    reason_name = serializers.CharField(source="reason.name", read_only=True)
    created_by = UserSerializer(read_only=True)
    is_supplier_payment = serializers.SerializerMethodField()

    class Meta:
        model = CashboxEntry
        fields = [
            "id",
            "cashbox",
            "kind",
            "reason",
            "reason_name",
            # Signed: positive means the team holds more — the opposite of the
            # client ledger's convention, for the reason given in models.py.
            "amount",
            "amount_display",
            "currency",
            "direction",
            "occurred_on",
            "description",
            "counterparty",
            "reference",
            "source_ledger_entry",
            "reverses",
            "reversal_reason",
            "is_reversed",
            "is_supplier_payment",
            "created_by",
            "created_at",
        ]
        read_only_fields = fields

    @extend_schema_field(serializers.BooleanField)
    def get_is_supplier_payment(self, obj) -> bool:
        """Whether this row is one side of a supplier payment.

        Such a row is reversed from the supplier's book, which puts the money
        back and lowers nothing twice; offering "reverse" on the cashbox side
        would be offering a button that answers 409.
        """
        return hasattr(obj, "supplier_entry")


class CashboxEntryWriteSerializer(serializers.Serializer):
    """Record a movement. ``amount`` is positive; ``kind`` decides the sign."""

    kind = serializers.ChoiceField(
        # A reversal is never typed in; it is posted against an existing row.
        choices=[
            (choice, label)
            for choice, label in CashboxEntryKind.choices
            if choice != CashboxEntryKind.REVERSAL
        ],
        default=CashboxEntryKind.EXPENSE,
    )
    amount = AmountField()
    # A code, not a related object. The catalogue is per team, so two teams
    # both holding a row called "fuel" is the normal case and resolving a bare
    # code against every team's rows would be ambiguous by construction. The
    # service looks it up inside the team that owns the box, which is also
    # where the direction is checked.
    reason = serializers.SlugField(
        max_length=48,
        required=False,
        allow_blank=True,
        help_text=(
            "What the money was for, by reason code, from this team's "
            "catalogue. Required for income and expense; an opening balance is "
            "posted under the system reason."
        ),
    )
    occurred_on = serializers.DateField(
        required=False, help_text="The day the money moved. Defaults to today."
    )
    description = serializers.CharField(max_length=255, required=False, allow_blank=True)
    counterparty = serializers.CharField(max_length=160, required=False, allow_blank=True)
    reference = serializers.CharField(max_length=64, required=False, allow_blank=True)


class CashboxReasonSerializer(serializers.ModelSerializer):
    """One entry in a team's reasons catalogue, as a form lists it.

    ``direction`` is carried so a movement form can offer the reasons that
    apply to the button that was pressed, rather than the whole list twice.
    """

    class Meta:
        model = CashboxReason
        fields = ["id", "code", "name", "direction", "sort_order", "is_active"]
        read_only_fields = fields


class CashboxReasonWriteSerializer(serializers.Serializer):
    """Add a reason to this team's catalogue.

    ``code`` is optional and derived from the name when it is left out: it is a
    reporting key, not something anybody wants to invent twice. ``is_system``
    is absent on purpose — those rows are the code's to post, and an API that
    let one be created would let a person hide a row from every picker.
    """

    name = serializers.CharField(max_length=120)
    direction = serializers.ChoiceField(choices=CashboxReasonDirection.choices)
    code = serializers.SlugField(
        max_length=48,
        required=False,
        allow_blank=True,
        help_text="Defaults to the name, slugified.",
    )
    sort_order = serializers.IntegerField(min_value=0, required=False)


class CashboxReasonPatchSerializer(serializers.Serializer):
    """Rename, redirect, reorder or retire one reason.

    The code is not offered. A report groups by it and rows already quote it,
    so changing it would move history into a bucket of a new name.

    ``is_active`` is how a reason is retired: it leaves the pickers and every
    row that quotes it stays readable. There is no delete, because ``PROTECT``
    would refuse one on any reason that has ever been used and a button that
    works only sometimes is worse than no button.
    """

    name = serializers.CharField(max_length=120, required=False)
    direction = serializers.ChoiceField(choices=CashboxReasonDirection.choices, required=False)
    sort_order = serializers.IntegerField(min_value=0, required=False)
    is_active = serializers.BooleanField(required=False)


class BankPaymentSerializer(serializers.Serializer):
    """Put a client payment that is already on the ledger into this box."""

    ledger_entry_id = serializers.UUIDField(
        help_text="A crm payment entry belonging to this team, not yet banked."
    )
    occurred_on = serializers.DateField(
        required=False, help_text="Defaults to the day the payment was received."
    )
    description = serializers.CharField(max_length=255, required=False, allow_blank=True)
    reference = serializers.CharField(max_length=64, required=False, allow_blank=True)


class ReverseCashboxEntrySerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=255, required=False, allow_blank=True)
    occurred_on = serializers.DateField(required=False)


class CashboxPositionSerializer(serializers.Serializer):
    """One box's position, for the team summary."""

    id = serializers.UUIDField()
    name = serializers.CharField()
    kind = serializers.CharField()
    currency = serializers.CharField()
    balance = MinorUnitsField()
    balance_display = serializers.CharField()
    movements = serializers.IntegerField()
    is_closed = serializers.BooleanField()


class CurrencyHoldingSerializer(serializers.Serializer):
    """One currency's total across every box. Never added to another's."""

    currency = serializers.CharField()
    balance = MinorUnitsField(help_text="Positive means the team is holding this much.")
    balance_display = serializers.CharField()


class CashboxSummarySerializer(serializers.Serializer):
    """The dashboard read: per currency, then per box."""

    holdings = CurrencyHoldingSerializer(many=True)
    cashboxes = CashboxPositionSerializer(many=True)


class CashboxStatementRowSerializer(serializers.Serializer):
    entry = CashboxEntrySerializer()
    balance = MinorUnitsField(help_text="Running balance after this entry.")
    balance_display = serializers.CharField()


class CashboxStatementSerializer(serializers.Serializer):
    """A page of a box's history, with the figure it opened on.

    ``opening`` is the balance on the day before ``since``, so a month's page
    starts where the previous one ended rather than at zero.
    """

    currency = serializers.CharField()
    opening = MinorUnitsField()
    opening_display = serializers.CharField()
    closing = MinorUnitsField()
    closing_display = serializers.CharField()
    rows = CashboxStatementRowSerializer(many=True)


class ReasonTotalSerializer(serializers.Serializer):
    """What one reason took in and paid out, reported side by side.

    Never netted into a single figure: a reason that took 10 000 000 in and
    paid 10 000 000 out is not the same as one nothing happened in.
    """

    reason = serializers.CharField()
    reason_name = serializers.CharField()
    currency = serializers.CharField()
    incoming = MinorUnitsField()
    outgoing = MinorUnitsField()
    net = MinorUnitsField()
    movements = serializers.IntegerField()


class SeriesBucketSerializer(serializers.Serializer):
    """One point on the report's line: a day, a week or a month.

    ``balance`` is the running total at the end of the bucket, opening included,
    so the series carries the same figure the statement would show on that day.
    """

    period = serializers.CharField(help_text="YYYY-MM for a month, YYYY-MM-DD otherwise.")
    incoming = MinorUnitsField()
    outgoing = MinorUnitsField()
    net = MinorUnitsField()
    balance = MinorUnitsField(help_text="Running total at the end of this bucket.")
    movements = serializers.IntegerField()


class CashboxSeriesSerializer(serializers.Serializer):
    """A cash report over time: in, out and the balance, bucketed.

    ``opening`` is what the scope held the day before the first bucket, which is
    what makes the first ``balance`` a real figure and not just the first net.
    """

    currency = serializers.CharField()
    interval = serializers.CharField()
    opening = MinorUnitsField()
    buckets = SeriesBucketSerializer(many=True)
