"""Schedule and ledger endpoints.

Nested under a client, which is nested under a team, so the scoping in
:class:`~apps.crm.views.TeamScopedViewSet` applies unchanged: a team the caller
is not on is a 404, and the capability table decides the rest. Money is
leader-only by default — ``ledger.view`` and ``ledger.manage``.

The ledger itself offers no PUT, PATCH or DELETE. That is not an omission: a
row that can be edited is not a ledger, and the one correction on offer is
``POST .../reverse/``, which writes the opposite entry and leaves both visible.
"""

from __future__ import annotations

from django.db.models import Count, Prefetch, Q, Sum
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing.permissions import HasActiveSubscription
from apps.cashbox.models import Cashbox, CashboxEntry
from apps.teams.permissions import HasTeamCapability, IsTeamMember
from apps.teams.roles import CASHBOX_MANAGE, LEDGER_MANAGE, LEDGER_VIEW

from . import ledger as ledger_service
from .models import Client, LedgerEntry, PaymentSchedule, ScheduledPayment
from .serializers import (
    CurrencyBalanceSerializer,
    GenerateInstallmentsSerializer,
    LedgerEntrySerializer,
    LedgerEntryWriteSerializer,
    PaymentSchedulePatchSerializer,
    PaymentScheduleSerializer,
    PaymentScheduleWriteSerializer,
    ReverseEntrySerializer,
    ScheduledPaymentPatchSerializer,
    ScheduledPaymentSerializer,
    ScheduledPaymentWriteSerializer,
    StatementRowSerializer,
)
from .services import CrmError
from .views import ClientChildViewSet, _error

MONEY_CAPABILITIES = {
    "GET": LEDGER_VIEW,
    "POST": LEDGER_MANAGE,
    "PUT": LEDGER_MANAGE,
    "PATCH": LEDGER_MANAGE,
    "DELETE": LEDGER_MANAGE,
}

# Reads and cancellations stay outside the wall, for the same reason the client
# list does: a team whose licence lapsed must still be able to see what its
# customers owe it, and being unable to collect is not a payment lever worth
# having.
MONEY_PAYWALL = frozenset({"POST", "PUT", "PATCH"})


def _status_for(exc: CrmError) -> int:
    """A refusal about state is a conflict; a refusal about input is a 400."""
    conflicts = {
        "already_posted",
        "already_reversed",
        "already_cancelled",
        "already_reversal",
        "schedule_cancelled",
        "installment_cancelled",
        "duplicate_due_date",
        "schedule_not_empty",
        "range_excludes_installments",
        # Reversing a payment banked in a box that has since been closed.
        "cashbox_closed",
    }
    return status.HTTP_409_CONFLICT if exc.code in conflicts else status.HTTP_400_BAD_REQUEST


@extend_schema(tags=["crm-money"])
class PaymentScheduleViewSet(ClientChildViewSet):
    """A client's agreed payment plans."""

    serializer_class = PaymentScheduleSerializer
    filterset_fields = ["currency"]
    ordering_fields = ["starts_on", "ends_on", "created_at"]
    ordering = ["-starts_on"]
    capability_map = MONEY_CAPABILITIES
    paywall_methods = MONEY_PAYWALL

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return PaymentSchedule.objects.none()
        return (
            PaymentSchedule.objects.filter(client=self.get_client())
            .annotate(
                # The plan's size, computed rather than kept: a stored total is
                # one edit away from disagreeing with its own instalments.
                installment_count=Count(
                    "installments", filter=Q(installments__cancelled_at__isnull=True)
                ),
                scheduled_total=Sum(
                    "installments__amount",
                    filter=Q(installments__cancelled_at__isnull=True),
                ),
            )
            .order_by("-starts_on")
        )

    @extend_schema(
        request=PaymentScheduleWriteSerializer, responses={201: PaymentScheduleSerializer}
    )
    def create(self, request, *args, **kwargs):
        client = self.get_client()
        serializer = PaymentScheduleWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            schedule = ledger_service.create_schedule(
                client=client, actor=request.user, **serializer.validated_data
            )
        except CrmError as exc:
            return _error(exc, _status_for(exc))
        return Response(PaymentScheduleSerializer(schedule).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=PaymentSchedulePatchSerializer, responses={200: PaymentScheduleSerializer}
    )
    def update(self, request, *args, **kwargs):
        schedule = self.get_object()
        serializer = PaymentSchedulePatchSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)

        try:
            schedule = ledger_service.update_schedule(
                schedule=schedule, **serializer.validated_data
            )
        except CrmError as exc:
            return _error(exc, _status_for(exc))
        return Response(PaymentScheduleSerializer(schedule).data)

    @extend_schema(
        responses={204: OpenApiResponse(description="Cancelled.")},
        description=(
            "Call off the rest of the plan. Instalments already posted stay on "
            "the ledger — they are money the client was billed."
        ),
    )
    def destroy(self, request, *args, **kwargs):
        schedule = self.get_object()
        try:
            ledger_service.cancel_schedule(schedule=schedule, actor=request.user)
        except CrmError as exc:
            return _error(exc, _status_for(exc))
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=GenerateInstallmentsSerializer,
        responses={201: ScheduledPaymentSerializer(many=True)},
        description=(
            "Spread a total across the range. The last instalment absorbs the "
            "rounding, so the parts add back to exactly the total."
        ),
    )
    @action(detail=True, methods=["post"])
    def generate(self, request, pk=None, client_pk=None, team_pk=None):
        self.required_capability = LEDGER_MANAGE
        schedule = self.get_object()

        serializer = GenerateInstallmentsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            installments = ledger_service.generate_installments(
                schedule=schedule, **serializer.validated_data
            )
        except CrmError as exc:
            return _error(exc, _status_for(exc))
        return Response(
            ScheduledPaymentSerializer(installments, many=True).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        responses={200: ScheduledPaymentSerializer(many=True)},
        description="Every instalment with what has been paid against it.",
    )
    @action(detail=True, methods=["get"])
    def progress(self, request, pk=None, client_pk=None, team_pk=None):
        schedule = self.get_object()
        rows = ledger_service.schedule_progress(schedule)
        progress = {row["installment"].pk: row for row in rows}
        return Response(
            ScheduledPaymentSerializer(
                [row["installment"] for row in rows],
                many=True,
                context={"progress": progress},
            ).data
        )


@extend_schema(tags=["crm-money"])
class ScheduledPaymentViewSet(ClientChildViewSet):
    """The dates inside one schedule, and the amount against each."""

    serializer_class = ScheduledPaymentSerializer
    ordering_fields = ["due_on", "amount"]
    ordering = ["due_on"]
    capability_map = MONEY_CAPABILITIES
    paywall_methods = MONEY_PAYWALL

    def get_schedule(self) -> PaymentSchedule:
        return get_object_or_404(
            PaymentSchedule.objects.filter(client=self.get_client()),
            pk=self.kwargs["schedule_pk"],
        )

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ScheduledPayment.objects.none()
        return ScheduledPayment.objects.filter(schedule=self.get_schedule()).select_related(
            "schedule"
        )

    def _with_progress(self, installment: ScheduledPayment) -> dict:
        rows = ledger_service.schedule_progress(installment.schedule)
        progress = {row["installment"].pk: row for row in rows}
        return ScheduledPaymentSerializer(installment, context={"progress": progress}).data

    @extend_schema(
        request=ScheduledPaymentWriteSerializer, responses={201: ScheduledPaymentSerializer}
    )
    def create(self, request, *args, **kwargs):
        schedule = self.get_schedule()
        serializer = ScheduledPaymentWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            installment = ledger_service.add_installment(
                schedule=schedule, **serializer.validated_data
            )
        except CrmError as exc:
            return _error(exc, _status_for(exc))
        return Response(
            ScheduledPaymentSerializer(installment).data, status=status.HTTP_201_CREATED
        )

    @extend_schema(
        request=ScheduledPaymentPatchSerializer, responses={200: ScheduledPaymentSerializer}
    )
    def update(self, request, *args, **kwargs):
        installment = self.get_object()
        serializer = ScheduledPaymentPatchSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)

        try:
            installment = ledger_service.update_installment(
                installment=installment, **serializer.validated_data
            )
        except CrmError as exc:
            return _error(exc, _status_for(exc))
        return Response(ScheduledPaymentSerializer(installment).data)

    @extend_schema(responses={204: OpenApiResponse(description="Cancelled.")})
    def destroy(self, request, *args, **kwargs):
        installment = self.get_object()
        try:
            ledger_service.cancel_installment(installment=installment)
        except CrmError as exc:
            return _error(exc, _status_for(exc))
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=None,
        responses={201: LedgerEntrySerializer},
        description=(
            "Post this instalment to the ledger as a charge. Idempotent by "
            "construction: an instalment carries at most one posted entry."
        ),
    )
    @action(detail=True, methods=["post"])
    def post_to_ledger(self, request, pk=None, schedule_pk=None, client_pk=None, team_pk=None):
        self.required_capability = LEDGER_MANAGE
        installment = self.get_object()
        try:
            entry = ledger_service.post_installment(installment=installment, actor=request.user)
        except CrmError as exc:
            return _error(exc, _status_for(exc))
        return Response(LedgerEntrySerializer(entry).data, status=status.HTTP_201_CREATED)


@extend_schema(tags=["crm-money"])
class LedgerViewSet(ClientChildViewSet):
    """The client's ledger: every movement, and the only source of a balance.

    Append-only. There is no edit and no delete, by design — ``reverse``
    corrects a row by posting its opposite, so the history keeps both.
    """

    serializer_class = LedgerEntrySerializer
    filterset_fields = ["currency", "kind", "method"]
    search_fields = ["description", "reference"]
    ordering_fields = ["occurred_on", "created_at", "amount"]
    ordering = ["-occurred_on", "-created_at"]
    http_method_names = ["get", "post", "head", "options"]

    capability_map = {"GET": LEDGER_VIEW, "POST": LEDGER_MANAGE}
    paywall_methods = frozenset({"POST"})

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return LedgerEntry.objects.none()
        return (
            LedgerEntry.objects.for_client(self.get_client())
            .select_related("created_by")
            # The serializer reads both on every row — `is_banked` walks the
            # cashbox rows banking the entry and whether each was reversed,
            # `is_reversed` whether a reversal points at it. Without these each
            # row costs its own queries, which is invisible on a page of three
            # and linear on a page of two hundred.
            .select_related("reversal")
            .prefetch_related(
                Prefetch(
                    "cashbox_entries",
                    queryset=CashboxEntry.objects.select_related("reversal"),
                )
            )
            .order_by("-occurred_on", "-created_at")
        )

    @extend_schema(
        request=LedgerEntryWriteSerializer,
        responses={201: LedgerEntrySerializer},
        description=(
            "Record a movement. `amount` is always positive; `kind` decides "
            "which way the balance goes. Naming an instalment posts its charge "
            "first if it is still only a plan."
        ),
    )
    def create(self, request, *args, **kwargs):
        client = self.get_client()
        serializer = LedgerEntryWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = dict(serializer.validated_data)
        installment = self._installment(client, data.pop("installment_id", None))
        cashbox = self._cashbox(client.team, data.pop("cashbox_id", None))

        try:
            entry = ledger_service.record_entry(
                client=client,
                actor=request.user,
                installment=installment,
                cashbox=cashbox,
                **data,
            )
        except CrmError as exc:
            return _error(exc, _status_for(exc))
        return Response(LedgerEntrySerializer(entry).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=ReverseEntrySerializer,
        responses={201: LedgerEntrySerializer},
        description="Undo an entry by posting its opposite. Both stay visible.",
    )
    @action(detail=True, methods=["post"])
    def reverse(self, request, pk=None, client_pk=None, team_pk=None):
        self.required_capability = LEDGER_MANAGE
        entry = self.get_object()

        serializer = ReverseEntrySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            reversal = ledger_service.reverse_entry(
                entry=entry, actor=request.user, **serializer.validated_data
            )
        except CrmError as exc:
            return _error(exc, _status_for(exc))
        return Response(LedgerEntrySerializer(reversal).data, status=status.HTTP_201_CREATED)

    def _installment(self, client: Client, installment_id):
        if installment_id is None:
            return None
        return get_object_or_404(
            ScheduledPayment.objects.filter(schedule__client=client), pk=installment_id
        )

    def _cashbox(self, team, cashbox_id):
        """A box of this team the caller may put money into, or none.

        Recording that a client paid and filling the drawer are two
        capabilities, as they are on the cashbox's own `bank-payment`. Every
        role holding one holds the other today; the check keeps that from
        being an accident when they part.
        """
        if cashbox_id is None:
            return None
        cashbox = get_object_or_404(Cashbox.objects.filter(team=team), pk=cashbox_id)
        membership = team.membership_for(self.request.user)
        if membership is None or not membership.can(CASHBOX_MANAGE):
            raise PermissionDenied("Your role on this team does not allow moving cash.")
        return cashbox


class ClientMoneyView(APIView):
    """Base for the two read-only money screens on one client."""

    permission_classes = [
        IsAuthenticated,
        IsTeamMember,
        HasTeamCapability,
        HasActiveSubscription,
    ]
    required_capability = LEDGER_VIEW

    def get_client(self, request, team_pk, client_pk) -> Client:
        client = get_object_or_404(
            Client.objects.filter(team__memberships__user=request.user).distinct(),
            pk=client_pk,
            team_id=team_pk,
        )
        self.check_object_permissions(request, client)
        return client


@extend_schema(tags=["crm-money"])
class ClientBalanceView(ClientMoneyView):
    """What this client owes, per currency, from the ledger alone."""

    @extend_schema(
        responses={200: CurrencyBalanceSerializer(many=True)},
        description=(
            "One row per currency, always. UZS and USD are reported side by "
            "side and never added together: there is no exchange rate in this "
            "system, and inventing one would turn a balance into a guess."
        ),
    )
    def get(self, request, team_pk=None, client_pk=None):
        client = self.get_client(request, team_pk, client_pk)
        summary = ledger_service.client_summary(client)

        rows = []
        for currency, figures in summary.items():
            rows.append(
                {
                    "currency": currency,
                    "balance": figures["balance"].amount,
                    "balance_display": str(figures["balance"]),
                    "charged": figures["charged"].amount,
                    "paid": figures["paid"].amount,
                    "scheduled_total": figures["scheduled_total"].amount,
                    "scheduled_remaining": figures["scheduled_remaining"].amount,
                    "overdue": figures["overdue"].amount,
                    "next_due_on": figures["next_due_on"],
                    "next_due_amount": (
                        figures["next_due_amount"].amount
                        if figures["next_due_amount"] is not None
                        else None
                    ),
                }
            )
        return Response(CurrencyBalanceSerializer(rows, many=True).data)


@extend_schema(tags=["crm-money"])
class ClientStatementView(ClientMoneyView):
    """Every movement in one currency, oldest first, with a running balance."""

    @extend_schema(
        parameters=[
            OpenApiParameter("currency", str, description="UZS or USD. Defaults to UZS."),
            OpenApiParameter("since", str, description="ISO date; entries from this day on."),
        ],
        responses={200: StatementRowSerializer(many=True)},
    )
    def get(self, request, team_pk=None, client_pk=None):
        client = self.get_client(request, team_pk, client_pk)
        currency = request.query_params.get("currency", "UZS")
        since = request.query_params.get("since") or None

        try:
            rows = ledger_service.statement(client, currency, since=since)
        except CrmError as exc:
            return _error(exc)

        return Response(
            StatementRowSerializer(
                [
                    {
                        "entry": row["entry"],
                        "balance": row["balance"].amount,
                        "balance_display": str(row["balance"]),
                    }
                    for row in rows
                ],
                many=True,
            ).data
        )
