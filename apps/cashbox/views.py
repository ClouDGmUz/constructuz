"""Cashbox endpoints.

Nested under a team — ``/teams/<team_pk>/cashboxes/`` — so the scoping in
:class:`~apps.teams.viewsets.TeamScopedViewSet` applies unchanged: a team the
caller is not on is a 404, and the capability table decides the rest. Cash is
leader-only by default — ``cashbox.view`` and ``cashbox.manage``.

The entries offer no PUT, PATCH or DELETE. That is not an omission: a row that
can be edited is not a book, and the one correction on offer is
``POST .../reverse/``, which writes the opposite entry and leaves both visible.
"""

from __future__ import annotations

from django.db.models import Count, Sum
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing.money import Money
from apps.billing.permissions import HasActiveSubscription
from apps.crm.models import LedgerEntry
from apps.teams.models import Team
from apps.teams.permissions import HasTeamCapability, IsTeamMember
from apps.teams.roles import CASHBOX_MANAGE, CASHBOX_VIEW
from apps.teams.viewsets import TeamScopedViewSet

from . import services as cashbox_service
from .models import Cashbox, CashboxEntry, CashboxEntryKind, CashboxReason
from .serializers import (
    BankPaymentSerializer,
    CashboxEntrySerializer,
    CashboxEntryWriteSerializer,
    CashboxPatchSerializer,
    CashboxReasonPatchSerializer,
    CashboxReasonSerializer,
    CashboxReasonWriteSerializer,
    CashboxSerializer,
    CashboxSeriesSerializer,
    CashboxStatementSerializer,
    CashboxSummarySerializer,
    CashboxWriteSerializer,
    ReasonTotalSerializer,
    ReverseCashboxEntrySerializer,
)
from .services import CashboxError

CASH_CAPABILITIES = {
    "GET": CASHBOX_VIEW,
    "POST": CASHBOX_MANAGE,
    "PUT": CASHBOX_MANAGE,
    "PATCH": CASHBOX_MANAGE,
    "DELETE": CASHBOX_MANAGE,
}

# Reads stay outside the wall, for the same reason the client ledger's do: a
# team whose licence lapsed must still be able to see where its money went.
# Being unable to read your own books is not a payment lever worth having.
CASH_PAYWALL = frozenset({"POST", "PUT", "PATCH"})


def _error(exc: CashboxError, http_status: int = status.HTTP_400_BAD_REQUEST) -> Response:
    return Response(
        {"error": {"code": exc.code, "message": str(exc), "details": {}}},
        status=http_status,
    )


def _status_for(exc: CashboxError) -> int:
    """A refusal about state is a conflict; a refusal about input is a 400."""
    conflicts = {
        "already_banked",
        "already_closed",
        "already_open",
        "already_reversal",
        "already_reversed",
        "cashbox_closed",
        "reverse_at_source",
        "cashbox_not_empty",
        "payment_reversed",
        "duplicate_name",
        "duplicate_reason",
    }
    return status.HTTP_409_CONFLICT if exc.code in conflicts else status.HTTP_400_BAD_REQUEST


@extend_schema(tags=["cashbox"])
class CashboxViewSet(TeamScopedViewSet):
    """A team's cashboxes: the drawer, the bank account, the card."""

    serializer_class = CashboxSerializer
    filterset_fields = ["currency", "kind"]
    search_fields = ["name", "note"]
    ordering_fields = ["name", "created_at"]
    ordering = ["name"]
    capability_map = CASH_CAPABILITIES
    paywall_methods = CASH_PAYWALL

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Cashbox.objects.none()

        boxes = Cashbox.objects.for_team(self.get_team())
        # Closed boxes are out of the list by default and still reachable by
        # id, so the screen that reopens one can find it.
        if self.action == "list" and not _truthy(self.request.query_params.get("include_closed")):
            boxes = boxes.open()

        return boxes.select_related("created_by").annotate(
            # The position, computed rather than kept: a stored balance is one
            # write away from disagreeing with its own rows.
            total=Sum("entries__amount"),
            movements=Count("entries"),
        )

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "include_closed",
                bool,
                description="Include boxes taken out of use. Off by default.",
            ),
        ],
        responses={200: CashboxSerializer(many=True)},
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(request=CashboxWriteSerializer, responses={201: CashboxSerializer})
    def create(self, request, *args, **kwargs):
        team = self.get_team()
        serializer = CashboxWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            cashbox = cashbox_service.create_cashbox(
                team=team, actor=request.user, **serializer.validated_data
            )
        except CashboxError as exc:
            return _error(exc, _status_for(exc))
        return Response(self._read(cashbox), status=status.HTTP_201_CREATED)

    @extend_schema(
        request=CashboxPatchSerializer,
        responses={200: CashboxSerializer},
        description=(
            "Rename a box or change its kind. The currency is fixed: every row "
            "underneath was counted in it."
        ),
    )
    def update(self, request, *args, **kwargs):
        cashbox = self.get_object()
        serializer = CashboxPatchSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)

        try:
            cashbox = cashbox_service.update_cashbox(cashbox=cashbox, **serializer.validated_data)
        except CashboxError as exc:
            return _error(exc, _status_for(exc))
        return Response(self._read(cashbox))

    @extend_schema(
        responses={204: OpenApiResponse(description="Closed, and reopenable.")},
        description=(
            "Take the box out of use. Its rows stay readable. A box still "
            "holding money is refused — move the balance out first."
        ),
    )
    def destroy(self, request, *args, **kwargs):
        cashbox = self.get_object()
        try:
            cashbox_service.close_cashbox(cashbox=cashbox, actor=request.user)
        except CashboxError as exc:
            return _error(exc, _status_for(exc))
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(responses={200: CashboxSerializer}, request=None)
    @action(detail=True, methods=["post"])
    def reopen(self, request, pk=None, team_pk=None):
        self.required_capability = CASHBOX_MANAGE
        cashbox = self.get_object()
        try:
            cashbox = cashbox_service.reopen_cashbox(cashbox=cashbox)
        except CashboxError as exc:
            return _error(exc, _status_for(exc))
        return Response(self._read(cashbox))

    @extend_schema(
        parameters=[
            OpenApiParameter("since", str, description="ISO date; entries from this day on."),
            OpenApiParameter("until", str, description="ISO date; entries up to this day."),
        ],
        responses={200: CashboxStatementSerializer},
        description=(
            "Every movement in this box, oldest first, with a running balance. "
            "`opening` is what the box held the day before `since`, so a page "
            "starts where the previous one ended."
        ),
    )
    @action(detail=True, methods=["get"])
    def statement(self, request, pk=None, team_pk=None):
        self.required_capability = CASHBOX_VIEW
        cashbox = self.get_object()
        try:
            since = _date_param(request, "since")
            until = _date_param(request, "until")
        except CashboxError as exc:
            return _error(exc)

        rows = cashbox_service.statement(cashbox, since=since, until=until)
        opening = (
            cashbox_service.opening_balance(cashbox, since) if since else Money(0, cashbox.currency)
        )
        closing = rows[-1]["balance"] if rows else opening

        return Response(
            CashboxStatementSerializer(
                {
                    "currency": cashbox.currency,
                    "opening": opening.amount,
                    "opening_display": str(opening),
                    "closing": closing.amount,
                    "closing_display": str(closing),
                    "rows": [
                        {
                            "entry": row["entry"],
                            "balance": row["balance"].amount,
                            "balance_display": str(row["balance"]),
                        }
                        for row in rows
                    ],
                }
            ).data
        )

    def _read(self, cashbox: Cashbox) -> dict:
        """Serialize one box the way the list does, balance included."""
        annotated = (
            Cashbox.objects.filter(pk=cashbox.pk)
            .select_related("created_by")
            .annotate(total=Sum("entries__amount"), movements=Count("entries"))
            .first()
        )
        return CashboxSerializer(annotated, context=self.get_serializer_context()).data


@extend_schema(tags=["cashbox"])
class CashboxReasonViewSet(TeamScopedViewSet):
    """A team's reasons catalogue: what its movements may be recorded against.

    Read by the movement form, which asks for one direction at a time, and by
    the screen that manages the list, which asks for all of it.

    **There is no delete.** ``PROTECT`` on the entry's side refuses to remove a
    reason any row has ever quoted, so a delete endpoint would work on a reason
    nobody used and fail on every reason that mattered. Retiring one —
    ``is_active: false`` — takes it out of the pickers and leaves the history
    that quotes it readable, which is the same shape as closing a box rather
    than deleting it.

    System rows are never listed and never editable: the code posts them, and a
    person who could rename one could move the opening balance into a bucket of
    their own.
    """

    serializer_class = CashboxReasonSerializer
    capability_map = CASH_CAPABILITIES
    paywall_methods = CASH_PAYWALL
    http_method_names = ["get", "post", "patch", "head", "options"]

    # A bare list, not a page. A catalogue is a dozen or so rows and its first
    # caller is a picker on a form: a movement form that had to fetch page two
    # to offer "Utilities" would be a worse form for no gain.
    pagination_class = None

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return CashboxReason.objects.none()

        catalogue = CashboxReason.objects.for_team(self.get_team()).filter(is_system=False)

        # A detail lookup finds a retired row: the endpoint that brings one
        # back has to be able to reach it.
        if self.action != "list":
            return catalogue

        if not _truthy(self.request.query_params.get("include_retired")):
            catalogue = catalogue.active()

        # `in` and `out` are the two buttons on the movement form; the kind
        # each posts is what a direction is actually matched against, so the
        # filter is expressed in kinds rather than repeating the mapping.
        direction = self.request.query_params.get("direction")
        if direction == "in":
            catalogue = catalogue.for_kind(CashboxEntryKind.INCOME)
        elif direction == "out":
            catalogue = catalogue.for_kind(CashboxEntryKind.EXPENSE)

        return catalogue.order_by("sort_order", "name")

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="direction",
                description=(
                    "Narrow to the reasons money may move this way under: `in` "
                    "or `out`. Reasons that run both ways are in both answers. "
                    "Omit for the whole catalogue."
                ),
                required=False,
                type=str,
                enum=["in", "out"],
            ),
            OpenApiParameter(
                name="include_retired",
                description="Include reasons taken out of use. Off by default.",
                required=False,
                type=bool,
            ),
        ],
        responses={200: CashboxReasonSerializer(many=True)},
        description=(
            "This team's reasons. System reasons such as the opening balance "
            "are never offered: the code picks those itself."
        ),
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(
        request=CashboxReasonWriteSerializer,
        responses={201: CashboxReasonSerializer},
        description=(
            "Add a reason. The code is derived from the name unless one is "
            "given, and a name this team already uses is a 409."
        ),
    )
    def create(self, request, *args, **kwargs):
        team = self.get_team()
        serializer = CashboxReasonWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            reason = cashbox_service.create_reason(team=team, **serializer.validated_data)
        except CashboxError as exc:
            return _error(exc, _status_for(exc))
        return Response(CashboxReasonSerializer(reason).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=CashboxReasonPatchSerializer,
        responses={200: CashboxReasonSerializer},
        description=(
            "Rename, redirect, reorder or retire one reason. The code cannot "
            "be changed: rows already quote it and a report groups by it."
        ),
    )
    def partial_update(self, request, *args, **kwargs):
        reason = self.get_object()
        serializer = CashboxReasonPatchSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)

        try:
            reason = cashbox_service.update_reason(reason=reason, **serializer.validated_data)
        except CashboxError as exc:
            return _error(exc, _status_for(exc))
        return Response(CashboxReasonSerializer(reason).data)


@extend_schema(tags=["cashbox"])
class CashboxEntryViewSet(TeamScopedViewSet):
    """The movements in one box. Append-only.

    There is no edit and no delete, by design — ``reverse`` corrects a row by
    posting its opposite, so the history keeps both.
    """

    serializer_class = CashboxEntrySerializer
    filterset_fields = {"kind": ["exact"], "reason__code": ["exact"]}
    search_fields = ["description", "counterparty", "reference"]
    ordering_fields = ["occurred_on", "created_at", "amount"]
    ordering = ["-occurred_on", "-created_at"]
    http_method_names = ["get", "post", "head", "options"]

    capability_map = {"GET": CASHBOX_VIEW, "POST": CASHBOX_MANAGE}
    paywall_methods = frozenset({"POST"})

    def get_cashbox(self) -> Cashbox:
        team = self.get_team()
        return get_object_or_404(Cashbox.objects.for_team(team), pk=self.kwargs["cashbox_pk"])

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return CashboxEntry.objects.none()
        return (
            CashboxEntry.objects.for_cashbox(self.get_cashbox())
            # `reversal` is a reverse OneToOne `is_reversed` reads on every
            # row; without the join the page costs one query per movement.
            # `reason` is read for its code and name on every row too.
            .select_related(
                "created_by", "cashbox", "reason", "reversal", "supplier_entry"
            ).order_by("-occurred_on", "-created_at")
        )

    @extend_schema(
        request=CashboxEntryWriteSerializer,
        responses={201: CashboxEntrySerializer},
        description=(
            "Record a movement. `amount` is always positive; `kind` decides "
            "which way the balance goes. `opening` is only accepted while the "
            "box is still empty."
        ),
    )
    def create(self, request, *args, **kwargs):
        cashbox = self.get_cashbox()
        serializer = CashboxEntryWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = dict(serializer.validated_data)

        try:
            entry = cashbox_service.record_entry(cashbox=cashbox, actor=request.user, **data)
        except CashboxError as exc:
            return _error(exc, _status_for(exc))
        return Response(CashboxEntrySerializer(entry).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=BankPaymentSerializer,
        responses={201: CashboxEntrySerializer},
        description=(
            "Put a client payment that is already on the ledger into this box. "
            "The ledger keeps a payment negative — the client owes less — and "
            "the cashbox keeps it positive: the team is holding more."
        ),
    )
    @action(detail=False, methods=["post"], url_path="bank-payment")
    def bank_payment(self, request, cashbox_pk=None, team_pk=None):
        self.required_capability = CASHBOX_MANAGE
        cashbox = self.get_cashbox()

        serializer = BankPaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)

        ledger_entry = get_object_or_404(
            LedgerEntry.objects.filter(client__team=cashbox.team).select_related("client"),
            pk=data.pop("ledger_entry_id"),
        )

        try:
            entry = cashbox_service.bank_client_payment(
                cashbox=cashbox, ledger_entry=ledger_entry, actor=request.user, **data
            )
        except CashboxError as exc:
            return _error(exc, _status_for(exc))
        return Response(CashboxEntrySerializer(entry).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=ReverseCashboxEntrySerializer,
        responses={201: CashboxEntrySerializer},
        description="Undo an entry by posting its opposite. Both stay visible.",
    )
    @action(detail=True, methods=["post"])
    def reverse(self, request, pk=None, cashbox_pk=None, team_pk=None):
        self.required_capability = CASHBOX_MANAGE
        entry = self.get_object()

        serializer = ReverseCashboxEntrySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            reversal = cashbox_service.reverse_entry(
                entry=entry, actor=request.user, **serializer.validated_data
            )
        except CashboxError as exc:
            return _error(exc, _status_for(exc))
        return Response(CashboxEntrySerializer(reversal).data, status=status.HTTP_201_CREATED)


class TeamCashView(APIView):
    """Base for the read-only cash screens that span a team's boxes."""

    permission_classes = [
        IsAuthenticated,
        IsTeamMember,
        HasTeamCapability,
        HasActiveSubscription,
    ]
    required_capability = CASHBOX_VIEW

    def get_team(self, request, team_pk) -> Team:
        team = get_object_or_404(
            Team.objects.filter(memberships__user=request.user).distinct(), pk=team_pk
        )
        self.check_object_permissions(request, team)
        return team


@extend_schema(tags=["cashbox"])
class CashSummaryView(TeamCashView):
    """What the team is holding: per currency, then per box."""

    @extend_schema(
        parameters=[
            OpenApiParameter("include_closed", bool, description="Include boxes taken out of use."),
        ],
        responses={200: CashboxSummarySerializer},
        description=(
            "One row per currency, always. UZS and USD are reported side by "
            "side and never added together: there is no exchange rate in this "
            "system, and inventing one would turn a balance into a guess."
        ),
    )
    def get(self, request, team_pk=None):
        team = self.get_team(request, team_pk)
        include_closed = _truthy(request.query_params.get("include_closed"))

        holdings = [
            {
                "currency": currency,
                "balance": money.amount,
                "balance_display": str(money),
            }
            for currency, money in cashbox_service.team_balances(team).items()
        ]
        positions = [
            {
                "id": row["cashbox"].pk,
                "name": row["cashbox"].name,
                "kind": row["cashbox"].kind,
                "currency": row["cashbox"].currency,
                "balance": row["balance"].amount,
                "balance_display": str(row["balance"]),
                "movements": row["movements"],
                "is_closed": row["cashbox"].is_closed,
            }
            for row in cashbox_service.cashbox_positions(team, include_closed=include_closed)
        ]
        return Response(
            CashboxSummarySerializer({"holdings": holdings, "cashboxes": positions}).data
        )


@extend_schema(tags=["cashbox"])
class CashReasonReportView(TeamCashView):
    """What the money went on, grouped by reason, in one currency."""

    @extend_schema(
        parameters=[
            OpenApiParameter("currency", str, description="UZS or USD. Defaults to UZS."),
            OpenApiParameter("since", str, description="ISO date; entries from this day on."),
            OpenApiParameter("until", str, description="ISO date; entries up to this day."),
            OpenApiParameter("cashbox", str, description="Narrow to one box."),
        ],
        responses={200: ReasonTotalSerializer(many=True)},
        description=(
            "In and out are separate figures for the same reason rather than "
            "netted: a reason that took 10 000 000 in and paid 10 000 000 "
            "out is not the same as one nothing happened in."
        ),
    )
    def get(self, request, team_pk=None):
        team = self.get_team(request, team_pk)
        currency = request.query_params.get("currency", "UZS")
        try:
            since = _date_param(request, "since")
            until = _date_param(request, "until")
        except CashboxError as exc:
            return _error(exc)

        cashbox = None
        cashbox_id = request.query_params.get("cashbox")
        if cashbox_id:
            cashbox = get_object_or_404(Cashbox.objects.for_team(team), pk=cashbox_id)

        try:
            rows = cashbox_service.reason_totals(
                team, currency=currency, since=since, until=until, cashbox=cashbox
            )
        except CashboxError as exc:
            return _error(exc)

        return Response(
            ReasonTotalSerializer(
                [
                    {
                        "reason": row["reason"],
                        "reason_name": row["reason_name"],
                        "currency": row["currency"],
                        "incoming": row["incoming"].amount,
                        "outgoing": row["outgoing"].amount,
                        "net": row["net"].amount,
                        "movements": row["movements"],
                    }
                    for row in rows
                ],
                many=True,
            ).data
        )


@extend_schema(tags=["cashbox"])
class CashSeriesView(TeamCashView):
    """What moved, and what the balance was, bucketed for a chart."""

    @extend_schema(
        parameters=[
            OpenApiParameter("currency", str, description="UZS or USD. Defaults to UZS."),
            OpenApiParameter("since", str, description="ISO date; buckets from this day on."),
            OpenApiParameter("until", str, description="ISO date; buckets up to this day."),
            OpenApiParameter(
                "interval",
                str,
                enum=["day", "week", "month"],
                description="Bucket width. Defaults to month.",
            ),
            OpenApiParameter("cashbox", str, description="Narrow to one box."),
        ],
        responses={200: CashboxSeriesSerializer},
        description=(
            "The same rows the reason report reads, grouped by time instead of "
            "by reason: money in, money out, and the running balance at the end "
            "of each bucket. Empty buckets are filled, so a quiet week is a flat "
            "point rather than a gap."
        ),
    )
    def get(self, request, team_pk=None):
        team = self.get_team(request, team_pk)
        currency = request.query_params.get("currency", "UZS")
        interval = request.query_params.get("interval", "month")
        try:
            since = _date_param(request, "since")
            until = _date_param(request, "until")
        except CashboxError as exc:
            return _error(exc)

        cashbox = None
        cashbox_id = request.query_params.get("cashbox")
        if cashbox_id:
            cashbox = get_object_or_404(Cashbox.objects.for_team(team), pk=cashbox_id)

        try:
            series = cashbox_service.balance_series(
                team,
                currency=currency,
                since=since,
                until=until,
                interval=interval,
                cashbox=cashbox,
            )
        except CashboxError as exc:
            return _error(exc)

        return Response(CashboxSeriesSerializer(series).data)


def _truthy(value) -> bool:
    return str(value).lower() in {"1", "true", "yes", "on"}


def _date_param(request, name: str):
    """An ISO date from the query string, or a 400 rather than a 500.

    ``parse_date`` returns None for a malformed value, which would otherwise
    read as "no filter given" and quietly widen the report to everything.
    """
    raw = request.query_params.get(name)
    if not raw:
        return None
    parsed = parse_date(raw)
    if parsed is None:
        raise CashboxError(f"'{name}' must be an ISO date (YYYY-MM-DD).", code="bad_date")
    return parsed
