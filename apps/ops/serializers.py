"""Serializers for the operator console.

Deliberately separate from the customer-facing billing serializers. These show
things a customer never sees — which team, who leads it, how much of what they
bought is going unused — and keeping the two apart means a field added for an
operator can never leak into a tenant's response by accident.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from rest_framework import serializers

from apps.billing.models import Invoice, Payment, Plan, Subscription, WebhookEvent
from apps.billing.money import format_minor
from apps.core.serializers import PhoneField
from apps.onboarding.models import AccessRequest
from apps.teams.models import Membership, Team
from apps.teams.roles import ASSIGNABLE_ROLES, Role
from apps.users.serializers import UserSerializer

User = get_user_model()


class MoneySerializer(serializers.Serializer):
    """One amount in one currency. Never summed across currencies."""

    currency = serializers.CharField(read_only=True)
    amount = serializers.IntegerField(read_only=True, help_text="Minor units.")
    display = serializers.SerializerMethodField()

    def get_display(self, obj: dict) -> str:
        return format_minor(obj["amount"], obj["currency"])


class TeamStubSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)


class OpsSubscriptionSerializer(serializers.ModelSerializer):
    """One customer's licence, as the operator needs to see it."""

    team = serializers.SerializerMethodField()
    leader_phone = serializers.SerializerMethodField()
    plan_code = serializers.CharField(source="plan.code", read_only=True)
    plan_name = serializers.CharField(source="plan.name", read_only=True)
    currency = serializers.CharField(source="plan.currency", read_only=True)
    is_usable = serializers.BooleanField(read_only=True)
    seats_used = serializers.IntegerField(read_only=True)
    seats_idle = serializers.SerializerMethodField()
    monthly_value = serializers.SerializerMethodField()
    expires_at = serializers.DateTimeField(source="effective_end", read_only=True)
    days_remaining = serializers.IntegerField(read_only=True, allow_null=True)
    open_invoice_count = serializers.IntegerField(read_only=True, required=False)

    class Meta:
        model = Subscription
        fields = [
            "id",
            "team",
            "leader_phone",
            "plan_code",
            "plan_name",
            "currency",
            "status",
            "is_usable",
            "seats",
            "seats_used",
            "seats_idle",
            "monthly_value",
            "current_period_end",
            "trial_end",
            "expires_at",
            "days_remaining",
            "cancel_at_period_end",
            "open_invoice_count",
            "created_at",
        ]
        read_only_fields = fields

    def get_team(self, obj: Subscription) -> dict:
        return {"id": str(obj.team_id), "name": obj.team.name}

    def get_leader_phone(self, obj: Subscription) -> str | None:
        """Prefers the rows the list view prefetched; `Team.leader` is a query."""
        rows = getattr(obj.team, "_leader_rows", None)
        if rows is not None:
            return rows[0].user.phone if rows else None
        leader = obj.team.leader
        return leader.phone if leader else None

    def get_seats_idle(self, obj: Subscription) -> int:
        """Paid for and not used. The number that predicts a downgrade."""
        return max(0, obj.seats - obj.seats_used)

    def get_monthly_value(self, obj: Subscription) -> int:
        from .metrics import monthly_value

        return monthly_value(obj)


class OpsInvoiceSerializer(serializers.ModelSerializer):
    team = serializers.SerializerMethodField()
    plan_code = serializers.CharField(source="plan.code", read_only=True, allow_null=True)
    total_display = serializers.SerializerMethodField()
    amount_paid = serializers.SerializerMethodField()
    is_overdue = serializers.BooleanField(read_only=True)
    settled_by = serializers.SerializerMethodField()

    class Meta:
        model = Invoice
        fields = [
            "id",
            "number",
            "team",
            "plan_code",
            "kind",
            "status",
            "currency",
            "total",
            "total_display",
            "amount_paid",
            "seats_delta",
            "period_months",
            "grants_lifetime",
            "due_at",
            "is_overdue",
            "paid_at",
            "applied_at",
            "settled_by",
            "created_at",
        ]
        read_only_fields = fields

    def get_team(self, obj: Invoice) -> dict:
        team = obj.subscription.team
        return {"id": str(team.id), "name": team.name}

    def get_total_display(self, obj: Invoice) -> str:
        return format_minor(obj.total, obj.currency)

    def _paid(self, obj: Invoice) -> list[Payment]:
        """Settled payments, from the prefetch when the list view supplied one."""
        rows = getattr(obj, "_paid_rows", None)
        if rows is not None:
            return rows
        return list(obj.payments.filter(status=Payment.Status.PAID))

    def get_amount_paid(self, obj: Invoice) -> int:
        return sum(payment.amount for payment in self._paid(obj))

    def get_settled_by(self, obj: Invoice) -> str | None:
        """Which gateway confirmed it — or whether a human did.

        Worth surfacing: an invoice settled by hand and one confirmed by a
        provider are the same to the domain but very different to whoever is
        reconciling a bank statement.
        """
        paid = self._paid(obj)
        return paid[0].gateway if paid else None


class OpsPlanSerializer(serializers.ModelSerializer):
    subscriber_count = serializers.IntegerField(read_only=True, required=False)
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
            "is_active",
            "is_default",
            "sort_order",
            "subscriber_count",
        ]
        # `code`, `currency` and `period` are what existing invoices were
        # priced against. Changing them would silently reinterpret history, so
        # a new plan is the way to change them.
        read_only_fields = ["id", "code", "currency", "period", "subscriber_count"]

    def get_price_display(self, obj: Plan) -> str:
        return format_minor(obj.price, obj.currency)

    def get_seat_price_display(self, obj: Plan) -> str:
        return format_minor(obj.seat_price, obj.currency)


class OpsWebhookEventSerializer(serializers.ModelSerializer):
    invoice_number = serializers.CharField(
        source="payment.invoice.number", read_only=True, allow_null=True
    )

    class Meta:
        model = WebhookEvent
        fields = [
            "id",
            "gateway",
            "event_id",
            "event_type",
            "status",
            "error",
            "invoice_number",
            "processed_at",
            "created_at",
        ]
        read_only_fields = fields


class OpsAccessRequestSerializer(serializers.ModelSerializer):
    """An application from a number that is not on the product yet."""

    full_name = serializers.CharField(read_only=True)

    class Meta:
        model = AccessRequest
        fields = [
            "id",
            "phone",
            "company_name",
            "first_name",
            "last_name",
            "full_name",
            "email",
            "note",
            "status",
            "telegram_id",
            "created_at",
            "reviewed_at",
        ]
        read_only_fields = fields


class ApproveAccessRequestSerializer(serializers.Serializer):
    """What an operator may correct before provisioning an application.

    Every field is optional: the applicant's own answers are the defaults, and
    an operator only sends what they changed. The phone is never editable — it
    is the number Telegram proved.
    """

    company_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    description = serializers.CharField(max_length=500, required=False, allow_blank=True)


# --- responses that are not a model ----------------------------------------


class MoneyBucketSerializer(serializers.Serializer):
    month = serializers.CharField(read_only=True)
    collected = MoneySerializer(many=True, read_only=True)


class AttentionSerializer(serializers.Serializer):
    overdue_invoices = serializers.IntegerField(read_only=True)
    past_due_subscriptions = serializers.IntegerField(read_only=True)
    expiring_within_7_days = serializers.IntegerField(read_only=True)
    trials_ending_within_7_days = serializers.IntegerField(read_only=True)
    failed_webhooks = serializers.IntegerField(read_only=True)


class OverviewSerializer(serializers.Serializer):
    """The landing screen. Every money field is a list, one entry per currency."""

    generated_at = serializers.DateTimeField(read_only=True)
    mrr = MoneySerializer(many=True, read_only=True)
    outstanding = MoneySerializer(many=True, read_only=True)
    collected_this_month = MoneySerializer(many=True, read_only=True)
    subscriptions = serializers.DictField(read_only=True)
    seats = serializers.DictField(read_only=True)
    teams = serializers.DictField(read_only=True)
    attention = AttentionSerializer(read_only=True)


class SettleInvoiceSerializer(serializers.Serializer):
    """Confirming money that arrived somewhere this API cannot see."""

    reference = serializers.CharField(
        max_length=120,
        required=False,
        allow_blank=True,
        help_text="The bank reference or receipt number, for reconciliation.",
    )
    note = serializers.CharField(max_length=500, required=False, allow_blank=True)


# --- licence changes --------------------------------------------------------


class ChangePlanSerializer(serializers.Serializer):
    """Move a team onto another plan, by code."""

    plan = serializers.CharField(max_length=50)


class SetSeatsSerializer(serializers.Serializer):
    """Set the seat quota directly, without raising an invoice."""

    seats = serializers.IntegerField(min_value=0)


class ExtendPeriodSerializer(serializers.Serializer):
    """Grant access by pushing the paid-up date out."""

    months = serializers.IntegerField(min_value=1, max_value=120)


# --- provisioning ----------------------------------------------------------


class ProvisionAccountSerializer(serializers.Serializer):
    """What the supplier types to put a new customer on the product.

    Two fields carry the whole thing: the number the person signs in with, and
    the name of the company they run. Everything else about them arrives when
    they first confirm that number in Telegram.
    """

    phone = PhoneField(max_length=20, help_text="The leader's own number, in any format.")
    company_name = serializers.CharField(max_length=120)
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    description = serializers.CharField(required=False, allow_blank=True)


class ProvisionedAccountSerializer(serializers.Serializer):
    """What was created, so the operator can read it back and pass it on."""

    user = UserSerializer(read_only=True)
    team = TeamStubSerializer(read_only=True)
    #: False when the account already existed and was only given a team.
    user_created = serializers.BooleanField(read_only=True)


class OpsUserSerializer(UserSerializer):
    """An account as the console lists it, with the teams it belongs to.

    Extends the customer-facing serializer rather than redefining it: an
    operator sees the profile fields plus the memberships, and the memberships
    are what answer "whose account is this". Staff and active flags are already
    on the customer serializer, so nothing here needs to be trusted — they are
    read-only upstream too.
    """

    teams = serializers.SerializerMethodField()

    class Meta(UserSerializer.Meta):
        fields = [*UserSerializer.Meta.fields, "teams"]

    def get_teams(self, obj) -> list[dict]:
        # Prefetched by the list view; this is a query per row without it.
        return [
            {
                "id": str(membership.team_id),
                "name": membership.team.name,
                "role": membership.role,
            }
            for membership in obj.memberships.all()
        ]


class OpsUserUpdateSerializer(serializers.ModelSerializer):
    """What an operator may change about an account.

    Name, email, and whether it is active. Phone is the account's identity and
    is not editable here, and `is_staff` is deliberately absent: granting
    operator access stays in the Django admin, where it is recorded. Editing a
    customer's name is support; handing out the console is not.
    """

    class Meta:
        model = User
        fields = ["first_name", "last_name", "email", "is_active"]


class OpsUserCreateSerializer(serializers.Serializer):
    """What an operator types to add an account by hand.

    No company and no team: an account and a company are different things, and
    adding somebody so a call can find them should not require inventing one.
    No password either — the login is Telegram. `is_staff` is absent for the
    same reason it is everywhere else here: the console is granted in the Django
    admin, where it is recorded.
    """

    phone = PhoneField(max_length=20, help_text="The number they sign in with, in any format.")
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)

    def validate_email(self, value):
        # An empty box means "no address", not an address of "".
        return value or None


class OpsUserTeamSerializer(serializers.Serializer):
    """What an operator types to put an account on a team from its own page.

    Two shapes, one endpoint, because from the operator's side it is one
    question — which company does this person work for? Either they name a team
    that exists (``team_id``, and the account joins as a member) or they name a
    new one (``team_name``, and the account leads it, exactly as provisioning
    would have made it).
    """

    team_id = serializers.UUIDField(required=False)
    team_name = serializers.CharField(max_length=120, required=False)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    role = serializers.ChoiceField(choices=ASSIGNABLE_ROLES, default=Role.MEMBER)

    def validate(self, attrs):
        if bool(attrs.get("team_id")) == bool(attrs.get("team_name")):
            raise serializers.ValidationError(
                "Send either team_id, to join a team that exists, or team_name, to create one."
            )
        return attrs


class OpsMembershipSerializer(serializers.ModelSerializer):
    """One place on one team, answered back after linking."""

    team = TeamStubSerializer(read_only=True)

    class Meta:
        model = Membership
        fields = ["id", "team", "role", "joined_at"]
        read_only_fields = fields


class OpsTeamSerializer(serializers.ModelSerializer):
    """A team as the console's team picker lists it.

    Enough to tell two crews with similar names apart — who leads it and how
    many people are on it — and nothing more; the licence lives on the
    subscription screens, which is where an operator goes to change it.
    """

    member_count = serializers.IntegerField(read_only=True)
    leader_phone = serializers.SerializerMethodField()
    leader_name = serializers.SerializerMethodField()

    class Meta:
        model = Team
        fields = [
            "id",
            "name",
            "description",
            "is_active",
            "member_count",
            "leader_phone",
            "leader_name",
            "created_at",
        ]
        read_only_fields = fields

    def _leader(self, obj: Team):
        # Prefetched by the list view; `Team.leader` is a query per row.
        rows = getattr(obj, "_leader_rows", None)
        if rows is not None:
            return rows[0].user if rows else None
        return obj.leader

    def get_leader_phone(self, obj: Team) -> str | None:
        leader = self._leader(obj)
        return leader.phone if leader else None

    def get_leader_name(self, obj: Team) -> str:
        leader = self._leader(obj)
        return leader.full_name if leader else ""
