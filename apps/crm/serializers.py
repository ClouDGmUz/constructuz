"""Client serializers.

Reads and writes are separate classes. The read shape carries derived values a
list screen needs — the owner as an object, counts, a joined-up address — and
the write shape carries only columns a caller may set, so a field can be added
to one without leaking into the other.
"""

from __future__ import annotations

from django.db.models import Sum
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.billing.money import format_minor
from apps.core.serializers import PhoneField
from apps.users.serializers import UserSerializer

from .models import (
    Client,
    ClientContact,
    ClientNote,
    Currency,
    LedgerEntry,
    LedgerEntryKind,
    NoteKind,
    PaymentMethod,
    PaymentSchedule,
    ScheduledPayment,
)


class ClientContactSerializer(serializers.ModelSerializer):
    phone = PhoneField(max_length=20, required=False, allow_blank=True)

    class Meta:
        model = ClientContact
        fields = [
            "id",
            "name",
            "position",
            "phone",
            "email",
            "is_primary",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class ClientNoteSerializer(serializers.ModelSerializer):
    author = UserSerializer(read_only=True)

    class Meta:
        model = ClientNote
        fields = ["id", "kind", "body", "author", "occurred_at", "created_at"]
        read_only_fields = ["id", "author", "created_at"]


class ClientNoteWriteSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=NoteKind.choices, default=NoteKind.NOTE)
    body = serializers.CharField()
    occurred_at = serializers.DateTimeField(
        required=False, help_text="When it happened. Defaults to now."
    )


class ClientSerializer(serializers.ModelSerializer):
    """A client as seen by a member of the team that owns it."""

    owner = UserSerializer(read_only=True)
    full_address = serializers.CharField(read_only=True)
    is_archived = serializers.BooleanField(read_only=True)
    primary_contact = serializers.SerializerMethodField()
    contact_count = serializers.SerializerMethodField()
    note_count = serializers.SerializerMethodField()
    last_note_at = serializers.SerializerMethodField()

    class Meta:
        model = Client
        fields = [
            "id",
            "team",
            "kind",
            "status",
            "source",
            "name",
            "phone",
            "email",
            "country",
            "region",
            "district",
            "city",
            "address_line",
            "postal_code",
            "latitude",
            "longitude",
            "full_address",
            "website",
            "tax_id",
            "external_ref",
            "owner",
            "primary_contact",
            "contact_count",
            "note_count",
            "last_note_at",
            "is_archived",
            "archived_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    # The three counts below read an annotation when the view supplied one and
    # fall back to a query otherwise, so a single object returned from a write
    # serializes the same as a row in a list.

    def get_contact_count(self, obj: Client) -> int:
        annotated = getattr(obj, "contact_count", None)
        return annotated if annotated is not None else obj.contacts.count()

    def get_note_count(self, obj: Client) -> int:
        annotated = getattr(obj, "note_count", None)
        return annotated if annotated is not None else obj.notes.count()

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_last_note_at(self, obj: Client):
        if hasattr(obj, "last_note_at"):
            return obj.last_note_at
        note = obj.notes.order_by("-occurred_at").first()
        return note.occurred_at if note else None

    def get_primary_contact(self, obj: Client) -> dict | None:
        contact = next((c for c in obj.contacts.all() if c.is_primary), None)
        return ClientContactSerializer(contact).data if contact else None


class ClientWriteSerializer(serializers.ModelSerializer):
    """What a caller may set. ``owner_id`` needs the assign capability."""

    phone = PhoneField(max_length=20, required=False, allow_blank=True)
    owner_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="A member of this team, or null to leave the client unassigned.",
    )

    class Meta:
        model = Client
        fields = [
            "kind",
            "status",
            "source",
            "name",
            "phone",
            "email",
            "country",
            "region",
            "district",
            "city",
            "address_line",
            "postal_code",
            "latitude",
            "longitude",
            "website",
            "tax_id",
            "external_ref",
            "owner_id",
        ]


class AssignOwnerSerializer(serializers.Serializer):
    owner_id = serializers.UUIDField(
        allow_null=True, help_text="A member of this team, or null to unassign."
    )


class ClientImportSerializer(serializers.Serializer):
    """The multipart body of an import: one .xlsx workbook."""

    file = serializers.FileField(
        help_text="An .xlsx workbook shaped like GET .../clients/template/."
    )


class ClientImportErrorSerializer(serializers.Serializer):
    row = serializers.IntegerField(help_text="The sheet row that was refused.")
    message = serializers.CharField()


class ClientImportRowSerializer(serializers.Serializer):
    """One row a preview would write, named so a person can recognise it."""

    row = serializers.IntegerField()
    action = serializers.ChoiceField(choices=["create", "update"])
    name = serializers.CharField()
    phone = serializers.CharField()
    external_ref = serializers.CharField()


class ClientImportResultSerializer(serializers.Serializer):
    """What an import did, with per-row refusals rather than one failure.

    On a `dry_run` the same counts describe what *would* happen, plus a sample
    of the rows in `preview`; nothing is written.
    """

    created = serializers.IntegerField()
    updated = serializers.IntegerField()
    skipped = serializers.IntegerField(
        help_text="Blank rows, which are neither written nor refused."
    )
    errors = ClientImportErrorSerializer(many=True)
    preview = ClientImportRowSerializer(
        many=True, required=False, help_text="Only present for a dry run."
    )
    truncated = serializers.BooleanField(
        required=False, help_text="True when the preview sample is not the whole file."
    )


# ---------------------------------------------------------------------------
# Money: schedules, instalments, and the ledger.
#
# Amounts cross the wire as integer minor units, next to a pre-formatted
# display string — the same contract apps/billing uses. A client should never
# have to know that UZS has two decimal places to render a figure, and should
# never do arithmetic on a float it parsed out of a localised amount string.
# ---------------------------------------------------------------------------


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


class ScheduledPaymentSerializer(serializers.ModelSerializer):
    amount_display = serializers.SerializerMethodField()
    currency = serializers.CharField(read_only=True)
    is_posted = serializers.BooleanField(read_only=True)
    is_cancelled = serializers.BooleanField(read_only=True)
    # Filled in by the views that ask apps.crm.ledger for progress; null on a
    # bare object, because working it out per row would be a query per row.
    allocated = serializers.SerializerMethodField()
    remaining = serializers.SerializerMethodField()
    state = serializers.SerializerMethodField()

    class Meta:
        model = ScheduledPayment
        fields = [
            "id",
            "due_on",
            "amount",
            "amount_display",
            "currency",
            "note",
            "is_posted",
            "is_cancelled",
            "posted_entry",
            "allocated",
            "remaining",
            "state",
            "created_at",
        ]
        read_only_fields = fields

    def get_amount_display(self, obj: ScheduledPayment) -> str:
        return format_minor(obj.amount, obj.currency)

    def _progress(self, obj: ScheduledPayment) -> dict | None:
        return (self.context.get("progress") or {}).get(obj.pk)

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_allocated(self, obj: ScheduledPayment):
        row = self._progress(obj)
        return row["allocated"].amount if row else None

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_remaining(self, obj: ScheduledPayment):
        row = self._progress(obj)
        return row["remaining"].amount if row else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_state(self, obj: ScheduledPayment):
        row = self._progress(obj)
        return row["state"] if row else None


class ScheduledPaymentWriteSerializer(serializers.Serializer):
    """One date, one amount. The date must fall inside the schedule's range."""

    due_on = serializers.DateField()
    amount = AmountField()
    note = serializers.CharField(max_length=200, required=False, allow_blank=True)


class ScheduledPaymentPatchSerializer(serializers.Serializer):
    due_on = serializers.DateField(required=False)
    amount = AmountField(required=False)
    note = serializers.CharField(max_length=200, required=False, allow_blank=True)


class PaymentScheduleSerializer(serializers.ModelSerializer):
    is_cancelled = serializers.BooleanField(read_only=True)
    installment_count = serializers.SerializerMethodField()
    total = serializers.SerializerMethodField()
    total_display = serializers.SerializerMethodField()

    class Meta:
        model = PaymentSchedule
        fields = [
            "id",
            "client",
            "title",
            "currency",
            "starts_on",
            "ends_on",
            "note",
            "installment_count",
            "total",
            "total_display",
            "is_cancelled",
            "cancelled_at",
            "created_at",
        ]
        read_only_fields = fields

    def get_installment_count(self, obj: PaymentSchedule) -> int:
        annotated = getattr(obj, "installment_count", None)
        if annotated is not None:
            return annotated
        return obj.installments.filter(cancelled_at__isnull=True).count()

    def get_total(self, obj: PaymentSchedule) -> int:
        """What the plan adds up to. Derived, never stored.

        A stored total is a total that disagrees with its own instalments the
        first time one of them is edited.
        """
        annotated = getattr(obj, "scheduled_total", None)
        if annotated is None:
            annotated = obj.installments.filter(cancelled_at__isnull=True).aggregate(
                total=Sum("amount")
            )["total"]
        return annotated or 0

    def get_total_display(self, obj: PaymentSchedule) -> str:
        return format_minor(self.get_total(obj), obj.currency)


class PaymentScheduleWriteSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=200, required=False, allow_blank=True)
    currency = serializers.ChoiceField(choices=Currency.choices, default=Currency.UZS)
    starts_on = serializers.DateField()
    ends_on = serializers.DateField()
    note = serializers.CharField(required=False, allow_blank=True)


class PaymentSchedulePatchSerializer(serializers.Serializer):
    """The currency is absent on purpose; see ``ledger.update_schedule``."""

    title = serializers.CharField(max_length=200, required=False, allow_blank=True)
    starts_on = serializers.DateField(required=False)
    ends_on = serializers.DateField(required=False)
    note = serializers.CharField(required=False, allow_blank=True)


class GenerateInstallmentsSerializer(serializers.Serializer):
    """Spread one total across the range instead of typing every date."""

    total = AmountField()
    cadence = serializers.ChoiceField(choices=["monthly", "biweekly", "weekly"], default="monthly")
    count = serializers.IntegerField(
        required=False, min_value=1, max_value=600, help_text="Defaults to whatever fits."
    )
    first_due_on = serializers.DateField(
        required=False, help_text="Defaults to the day the schedule starts."
    )


class LedgerEntrySerializer(serializers.ModelSerializer):
    amount_display = serializers.CharField(source="display_amount", read_only=True)
    created_by = UserSerializer(read_only=True)
    is_reversed = serializers.BooleanField(read_only=True)
    is_banked = serializers.SerializerMethodField()

    class Meta:
        model = LedgerEntry
        fields = [
            "id",
            "kind",
            # Signed: positive means the client owes more. The sign belongs to
            # the ledger, not to the caller — see the write serializer.
            "amount",
            "amount_display",
            "currency",
            "occurred_on",
            "description",
            "method",
            "reference",
            "installment",
            "reverses",
            "reversal_reason",
            "is_reversed",
            "is_banked",
            "created_by",
            "created_at",
        ]
        read_only_fields = fields

    @extend_schema_field(serializers.BooleanField)
    def get_is_banked(self, obj) -> bool:
        """Whether this payment has already been put in a cashbox.

        A payment sits in at most one box at a time, so an interface that
        offers "put it in the drawer" on a row that is already there is
        offering a button that answers 409. This is what lets it not be shown.
        A banking that was reversed does not count: the money came back out,
        and the button is how it goes into the right box.
        """
        return obj.banked_entry is not None


class LedgerEntryWriteSerializer(serializers.Serializer):
    """Record a movement. ``amount`` is positive; ``kind`` decides the sign."""

    kind = serializers.ChoiceField(
        # A reversal is never typed in; it is posted against an existing row.
        choices=[
            (choice, label)
            for choice, label in LedgerEntryKind.choices
            if choice != LedgerEntryKind.REVERSAL
        ],
        default=LedgerEntryKind.PAYMENT,
    )
    amount = AmountField()
    currency = serializers.ChoiceField(choices=Currency.choices, default=Currency.UZS)
    occurred_on = serializers.DateField(
        required=False, help_text="The day the money moved. Defaults to today."
    )
    description = serializers.CharField(max_length=255, required=False, allow_blank=True)
    method = serializers.ChoiceField(
        choices=PaymentMethod.choices, required=False, allow_blank=True
    )
    reference = serializers.CharField(max_length=64, required=False, allow_blank=True)
    installment_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text=(
            "The instalment this settles. Its charge is posted first if it has "
            "not been posted yet."
        ),
    )
    cashbox_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text=(
            "For a payment: the cashbox it went into, banked in the same "
            "transaction. Needs the cashbox capability as well as the ledger one."
        ),
    )

    def validate(self, attrs):
        if attrs.get("cashbox_id") and attrs.get("kind") != LedgerEntryKind.PAYMENT:
            raise serializers.ValidationError({"cashbox_id": "Only a payment goes into a cashbox."})
        return attrs


class ReverseEntrySerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=255, required=False, allow_blank=True)
    occurred_on = serializers.DateField(required=False)


class CurrencyBalanceSerializer(serializers.Serializer):
    """One currency's position. Never added to another's."""

    currency = serializers.CharField()
    balance = MinorUnitsField(help_text="Positive means the client owes this much.")
    balance_display = serializers.CharField()
    charged = MinorUnitsField()
    paid = MinorUnitsField()
    scheduled_total = MinorUnitsField()
    scheduled_remaining = MinorUnitsField()
    overdue = MinorUnitsField()
    next_due_on = serializers.DateField(allow_null=True)
    next_due_amount = MinorUnitsField(allow_null=True)


class StatementRowSerializer(serializers.Serializer):
    entry = LedgerEntrySerializer()
    balance = MinorUnitsField(help_text="Running balance after this entry.")
    balance_display = serializers.CharField()


# ---------------------------------------------------------------------------
# The caller's own dashboard, across every team they are on.
# ---------------------------------------------------------------------------


class MyClientSerializer(ClientSerializer):
    """A client with the team it belongs to named.

    The team-scoped endpoints leave the team implicit — it is in the URL — but
    a cross-team list has to say whose client each one is, or a person on two
    crews cannot tell the two Alisher Qurilish rows apart.
    """

    team_name = serializers.CharField(source="team.name", read_only=True)

    class Meta(ClientSerializer.Meta):
        fields = [*ClientSerializer.Meta.fields, "team_name"]
        read_only_fields = fields


class CalendarItemSerializer(serializers.Serializer):
    """One agreed payment date, flattened for a calendar cell."""

    due_on = serializers.DateField()
    installment_id = serializers.UUIDField()
    schedule_id = serializers.UUIDField()
    schedule_title = serializers.CharField()

    client_id = serializers.UUIDField()
    client_name = serializers.CharField()
    team_id = serializers.UUIDField()
    team_name = serializers.CharField()

    currency = serializers.CharField()
    amount = MinorUnitsField()
    allocated = MinorUnitsField()
    #: What is still owed on this date. Zero once it is settled.
    remaining = MinorUnitsField()
    state = serializers.CharField()
    is_posted = serializers.BooleanField()


class CalendarTotalSerializer(serializers.Serializer):
    """Per currency, and never across it."""

    currency = serializers.CharField()
    expected = MinorUnitsField()
    remaining = MinorUnitsField()
    overdue = MinorUnitsField()


class CalendarSerializer(serializers.Serializer):
    """The window, what falls in it, and what it comes to.

    Named ``starts_on``/``ends_on`` rather than ``from``/``to``: a schedule's
    range uses those words already, and ``from`` cannot be a field attribute in
    Python without a trick nobody should have to read.
    """

    starts_on = serializers.DateField()
    ends_on = serializers.DateField()
    items = CalendarItemSerializer(many=True)
    totals = CalendarTotalSerializer(many=True)
