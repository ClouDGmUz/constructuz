"""Report endpoints, under ``/teams/<team_pk>/reports/``.

Every report is a GET behind the capability for the book it reads — the
receivables and the collections are the client ledger's (``ledger.view``),
sales are ``sale.view``, payables ``payable.view``, and procurement is the
material plan's (``estate.view``). Reads are outside the paywall, as
everywhere: a lapsed team can still see who owes it money.

``?export=xlsx`` answers the same report as a workbook.
"""

from __future__ import annotations

from datetime import timedelta

from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing.models import add_months
from apps.billing.permissions import HasActiveSubscription
from apps.crm.excel import XLSX_CONTENT_TYPE
from apps.teams.models import Team
from apps.teams.permissions import HasTeamCapability, IsTeamMember
from apps.teams.roles import ESTATE_VIEW, LEDGER_VIEW, PAYABLE_VIEW, SALE_VIEW

from . import queries
from .excel import Column, money, workbook
from .serializers import (
    CollectionsSerializer,
    PayablesSerializer,
    ProcurementSerializer,
    ReceivablesSerializer,
    SalesReportSerializer,
)

EXPORT = OpenApiParameter(
    "export", str, enum=["xlsx"], description="`xlsx` answers the report as a workbook."
)
WINDOW = [
    OpenApiParameter("since", str, description="ISO date. Defaults to a year before `until`."),
    OpenApiParameter("until", str, description="ISO date. Defaults to today."),
]


class ReportView(APIView):
    permission_classes = [IsAuthenticated, IsTeamMember, HasTeamCapability, HasActiveSubscription]
    required_capability: str = ""

    def get_team(self, request, team_pk) -> Team:
        team = get_object_or_404(
            Team.objects.filter(memberships__user=request.user).distinct(), pk=team_pk
        )
        self.check_object_permissions(request, team)
        return team

    def window(self, request) -> queries.Window:
        """The ``since``/``until`` range: a malformed date is a 400, never "no filter"."""
        values = {}
        for name in ("since", "until"):
            raw = request.query_params.get(name)
            if raw:
                parsed = parse_date(raw)
                if parsed is None:
                    raise queries.ReportError(
                        f"'{name}' must be an ISO date (YYYY-MM-DD).", code="bad_date"
                    )
                values[name] = parsed
        until = values.get("until") or timezone.localdate()
        since = values.get("since") or add_months(until, -12) + timedelta(days=1)
        if since > until:
            raise queries.ReportError("'since' is after 'until'.", code="bad_window")
        if (until - since).days > 366 * 5:
            raise queries.ReportError("A report covers at most five years.", code="bad_window")
        return queries.Window(since, until)

    @staticmethod
    def exporting(request) -> bool:
        return request.query_params.get("export") == "xlsx"

    @staticmethod
    def error(exc: queries.ReportError) -> Response:
        return Response(
            {"error": {"code": exc.code, "message": str(exc), "details": {}}},
            status=status.HTTP_400_BAD_REQUEST,
        )


@extend_schema(tags=["reports"])
class ReceivablesView(ReportView):
    """Who owes the team, and how late."""

    required_capability = LEDGER_VIEW

    @extend_schema(
        parameters=[EXPORT],
        responses={200: ReceivablesSerializer, (200, XLSX_CONTENT_TYPE): bytes},
        description=(
            "Every client who owes, per currency, with the debt aged into current, "
            "1–30, 31–60, 61–90 and 90+ days late. An unposted instalment already "
            "due still counts. Unallocated payments pay the oldest debt first."
        ),
    )
    def get(self, request, team_pk=None):
        report = queries.receivables(self.get_team(request, team_pk))
        if self.exporting(request):
            return workbook(
                "receivables",
                "Receivables",
                [
                    Column("Client", lambda r: r["client"]["name"], width=32),
                    Column("Currency", lambda r: r["currency"], width=9),
                    money("owed", "Owed"),
                    money("current", "Current"),
                    money("d1_30", "1–30 days"),
                    money("d31_60", "31–60 days"),
                    money("d61_90", "61–90 days"),
                    money("d90", "90+ days"),
                    Column("Oldest due", lambda r: r["oldest_due_on"], width=12),
                ],
                report["rows"],
            )
        return Response(ReceivablesSerializer(report).data)


@extend_schema(tags=["reports"])
class CollectionsView(ReportView):
    """What fell due and came in, month by month, and what is scheduled next."""

    required_capability = LEDGER_VIEW

    @extend_schema(
        parameters=[
            OpenApiParameter("back", int, description="Months before this one. Default 6."),
            OpenApiParameter("ahead", int, description="Months after this one. Default 12."),
            EXPORT,
        ],
        responses={200: CollectionsSerializer, (200, XLSX_CONTENT_TYPE): bytes},
    )
    def get(self, request, team_pk=None):
        team = self.get_team(request, team_pk)
        try:
            back = int(request.query_params.get("back", 6))
            ahead = int(request.query_params.get("ahead", 12))
            report = queries.collections(team, back=back, ahead=ahead)
        except ValueError:
            return self.error(queries.ReportError("Months are whole numbers.", code="bad_window"))
        except queries.ReportError as exc:
            return self.error(exc)
        if self.exporting(request):
            return workbook(
                "collections",
                "Collections",
                [
                    Column("Month", lambda r: r["month"], width=12),
                    Column("Currency", lambda r: r["currency"], width=9),
                    money("due", "Due"),
                    money("collected", "Collected"),
                    money("outstanding", "Outstanding"),
                ],
                report["rows"],
            )
        return Response(CollectionsSerializer(report).data)


@extend_schema(tags=["reports"])
class SalesReportView(ReportView):
    """What sold, month by month, and what is left to sell per building."""

    required_capability = SALE_VIEW

    @extend_schema(
        parameters=[*WINDOW, EXPORT],
        responses={200: SalesReportSerializer, (200, XLSX_CONTENT_TYPE): bytes},
    )
    def get(self, request, team_pk=None):
        team = self.get_team(request, team_pk)
        try:
            report = queries.sales(team, self.window(request))
        except queries.ReportError as exc:
            return self.error(exc)
        if self.exporting(request):
            return workbook(
                "sales",
                "Sales",
                [
                    Column("Month", lambda r: r["month"], width=12),
                    Column("Currency", lambda r: r["currency"], width=9),
                    Column("Homes sold", lambda r: r["sold"], width=11),
                    Column("Area, m²", lambda r: r["area"], width=11),
                    money("value", "Contracted"),
                    money("price_per_m2", "Average per m²"),
                    Column("Cancelled", lambda r: r["cancelled"], width=10),
                ],
                report["months"],
            )
        return Response(SalesReportSerializer(report).data)


@extend_schema(tags=["reports"])
class PayablesReportView(ReportView):
    """What the team owes each supplier, and what it bought and paid."""

    required_capability = PAYABLE_VIEW

    @extend_schema(
        parameters=[*WINDOW, EXPORT],
        responses={200: PayablesSerializer, (200, XLSX_CONTENT_TYPE): bytes},
    )
    def get(self, request, team_pk=None):
        team = self.get_team(request, team_pk)
        try:
            report = queries.payables(team, self.window(request))
        except queries.ReportError as exc:
            return self.error(exc)
        if self.exporting(request):
            return workbook(
                "payables",
                "Payables",
                [
                    Column("Supplier", lambda r: r["supplier"]["name"], width=32),
                    Column("Currency", lambda r: r["currency"], width=9),
                    money("owed", "Owed today"),
                    money("bought", "Bought"),
                    money("paid", "Paid"),
                    Column("Last purchase", lambda r: r["last_purchase_on"], width=13),
                ],
                report["rows"],
            )
        return Response(PayablesSerializer(report).data)


@extend_schema(tags=["reports"])
class ProcurementView(ReportView):
    """Materials still to buy across every building being built."""

    required_capability = ESTATE_VIEW

    @extend_schema(
        parameters=[EXPORT],
        responses={200: ProcurementSerializer, (200, XLSX_CONTENT_TYPE): bytes},
    )
    def get(self, request, team_pk=None):
        report = queries.procurement(self.get_team(request, team_pk))
        if self.exporting(request):
            return workbook(
                "procurement",
                "Procurement",
                [
                    Column("Material", lambda r: r["product"].name, width=30),
                    Column("Unit", lambda r: r["product"].unit, width=7),
                    Column("Planned", lambda r: r["planned"]),
                    Column("Used", lambda r: r["used"]),
                    Column("Still to use", lambda r: r["remaining"]),
                    Column("In stock", lambda r: r["in_stock"]),
                    Column("To buy", lambda r: r["to_buy"]),
                    Column("Currency", lambda r: r["currency"], width=9),
                    money("to_buy_cost", "To buy at list price"),
                ],
                report["rows"],
            )
        return Response(ProcurementSerializer(report).data)
