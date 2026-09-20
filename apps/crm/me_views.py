"""Cross-team reads for the caller's own dashboard.

Every other client endpoint is nested under one team, because a client belongs
to one team and the team id in the path is what the query scopes to. A
dashboard is the exception: it answers "what am I working on", across every
team the person is on, and doing that from the client by fetching each team in
turn would be one request per team before the page could render.

So these two endpoints exist, and the scoping they would otherwise inherit from
the URL is done here instead: the queryset starts from the caller's own
memberships, and each team is included only if their role on *that* team grants
the capability. Somebody who leads one crew and labours on another sees the
clients of both and the money of one.
"""

from __future__ import annotations

from datetime import date, timedelta

from django.db.models import Count, Max, Prefetch, Sum
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.teams.models import Membership
from apps.teams.roles import CLIENT_VIEW, LEDGER_VIEW

from .filters import ClientFilter
from .ledger import installment_state
from .models import Client, ClientContact, LedgerEntry, LedgerEntryKind, ScheduledPayment
from .serializers import CalendarSerializer, MyClientSerializer

#: The widest window the calendar will answer for in one request.
MAX_CALENDAR_DAYS = 366


def teams_granting(user, capability: str) -> list:
    """Team ids where this person's role grants ``capability``.

    Read from the membership rows rather than asked per team, so the number of
    queries does not grow with the number of teams somebody belongs to.
    """
    memberships = Membership.objects.filter(user=user).only("team_id", "role")
    return [m.team_id for m in memberships if m.can(capability)]


@extend_schema(tags=["crm"])
class MyClientsView(generics.ListAPIView):
    """Clients across every team the caller may see clients on.

    Ordered by what was touched last, because a dashboard is a list of work in
    progress and not an address book: the client somebody spoke to this morning
    belongs above the one that has sat untouched since spring.
    """

    permission_classes = [IsAuthenticated]
    serializer_class = MyClientSerializer
    filterset_class = ClientFilter
    search_fields = ["name", "phone", "email", "address_line", "external_ref", "tax_id"]
    ordering_fields = ["name", "created_at", "updated_at", "status"]
    ordering = ["-updated_at"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Client.objects.none()

        team_ids = teams_granting(self.request.user, CLIENT_VIEW)
        return (
            Client.objects.filter(team_id__in=team_ids)
            .with_related()
            .annotate(
                contact_count=Count("contacts", distinct=True),
                note_count=Count("notes", distinct=True),
                last_note_at=Max("notes__occurred_at"),
            )
            .prefetch_related(
                Prefetch(
                    "contacts",
                    queryset=ClientContact.objects.filter(is_primary=True),
                )
            )
            .order_by("-updated_at")
        )


@extend_schema(tags=["crm-money"])
class MyCalendarView(APIView):
    """Payment dates across every team whose money the caller may see.

    What lands on the calendar is what was *agreed*: the dates from the
    schedules, with what is still owed against each. A charge that has already
    been raised keeps its date here — it is still the day the money is expected
    — and the state says whether it has been settled, so the month reads as a
    plan with the paid days crossed off rather than as a second ledger.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter("starts_on", str, description="ISO date. Defaults to today."),
            OpenApiParameter(
                "ends_on",
                str,
                description=f"ISO date, at most {MAX_CALENDAR_DAYS} days after the start.",
            ),
        ],
        responses={200: CalendarSerializer},
    )
    def get(self, request):
        start, end, error = _window(request)
        if error is not None:
            return error

        team_ids = teams_granting(request.user, LEDGER_VIEW)
        installments = list(
            ScheduledPayment.objects.filter(
                schedule__client__team_id__in=team_ids,
                # An archived client's plan is not work anybody is doing.
                schedule__client__archived_at__isnull=True,
                schedule__cancelled_at__isnull=True,
                cancelled_at__isnull=True,
                due_on__range=(start, end),
            )
            .select_related("schedule", "schedule__client", "schedule__client__team")
            .order_by("due_on")
        )

        # One query for every allocation in the window, rather than one per
        # date: a busy month is hundreds of dates, and this page is a landing
        # page. Charges are excluded because the charge *is* the instalment.
        allocations = dict(
            LedgerEntry.objects.filter(installment_id__in=[i.pk for i in installments])
            .exclude(kind=LedgerEntryKind.CHARGE)
            .values_list("installment_id")
            .annotate(total=Sum("amount"))
        )

        today = date.today()
        items = []
        totals: dict[str, dict[str, int]] = {}

        for installment in installments:
            schedule = installment.schedule
            client = schedule.client
            allocated = -(allocations.get(installment.pk) or 0)
            remaining = max(installment.amount - allocated, 0)
            state = installment_state(installment, allocated, remaining, today)

            items.append(
                {
                    "due_on": installment.due_on,
                    "installment_id": installment.id,
                    "schedule_id": schedule.id,
                    "schedule_title": schedule.title,
                    "client_id": client.id,
                    "client_name": client.name,
                    "team_id": client.team_id,
                    "team_name": client.team.name,
                    "currency": schedule.currency,
                    "amount": installment.amount,
                    "allocated": allocated,
                    "remaining": remaining,
                    "state": state,
                    "is_posted": installment.is_posted,
                }
            )

            bucket = totals.setdefault(
                schedule.currency, {"expected": 0, "remaining": 0, "overdue": 0}
            )
            bucket["expected"] += installment.amount
            bucket["remaining"] += remaining
            if state == "overdue":
                bucket["overdue"] += remaining

        payload = {
            "starts_on": start,
            "ends_on": end,
            "items": items,
            # Per currency, never summed across them — the same rule the rest of
            # the money code follows, for the same reason.
            "totals": [
                {"currency": currency, **figures} for currency, figures in sorted(totals.items())
            ],
        }
        return Response(CalendarSerializer(payload).data)


def _window(request) -> tuple[date, date, Response | None]:
    """The requested range, defaulting to the month ahead.

    A bad date is answered rather than guessed at, and the width is capped: the
    query is indexed, but an unbounded range on a landing page is a way to hand
    somebody the whole table by accident.
    """
    today = date.today()
    raw_start = request.query_params.get("starts_on")
    raw_end = request.query_params.get("ends_on")

    start = _parse(raw_start)
    end = _parse(raw_end)
    if (raw_start and start is None) or (raw_end and end is None):
        return today, today, _bad_date()

    start = start or today
    end = end or start + timedelta(days=30)

    if end < start:
        return (
            today,
            today,
            _error("bad_range", "The range has to end on or after the day it starts."),
        )
    if (end - start).days > MAX_CALENDAR_DAYS:
        end = start + timedelta(days=MAX_CALENDAR_DAYS)

    return start, end, None


def _parse(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _bad_date() -> Response:
    return _error("bad_date", "Dates are ISO, like 2026-03-01.")


def _error(code: str, message: str) -> Response:
    """The project's error envelope, built by hand for a non-exception refusal."""
    return Response({"error": {"code": code, "message": message, "details": {}}}, status=400)
