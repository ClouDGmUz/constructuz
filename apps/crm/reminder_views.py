"""Per-team reminder settings, the per-client log, and manual sends.

Team-scoped — ``/teams/<team_pk>/reminders/`` — and leader-only
(``sms.manage``), since this decides what the team texts its customers. A team
the caller is not on is a 404; a member is a 403.
"""

from __future__ import annotations

from django.conf import settings
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.sms.models import SmsTemplate
from apps.teams.models import Team
from apps.teams.roles import SMS_MANAGE

from .models import (
    ALLOWED_REMINDER_VARIABLES,
    Client,
    PaymentReminder,
    ReminderSettings,
    ScheduledPayment,
)
from .reminder_serializers import PaymentReminderSerializer, ReminderSettingsSerializer
from .reminders import send_manual_reminder
from .services import CrmError

#: Values the settings screen drops into the message preview.
SAMPLE_CONTEXT = {
    "client_name": "Nurafshon Qurilish",
    "amount": "1 000 000 UZS",
    "due_date": "15.03.2026",
    "days_left": "3",
    "days_overdue": "3",
}
PLACEHOLDERS = sorted(ALLOWED_REMINDER_VARIABLES)

#: Codes the deployment uses when a team has set no body of its own.
TEMPLATE_CODES = settings.CRM_REMINDER_TEMPLATES


def _error(code: str, message: str, http_status: int) -> Response:
    return Response(
        {"error": {"code": code, "message": message, "details": {}}}, status=http_status
    )


def _team_for(request, team_pk: str) -> Team:
    team = get_object_or_404(
        Team.objects.filter(memberships__user=request.user).distinct(), pk=team_pk
    )
    membership = team.memberships.filter(user=request.user).first()
    if membership is None or not membership.can(SMS_MANAGE):
        raise PermissionDenied("Your role on this team does not allow that.")
    return team


def _effective(team: Team) -> dict:
    """The team's policy, or the deployment defaults when it has no row."""
    row = getattr(team, "reminder_settings", None)
    if row is None:
        return {
            "is_enabled": True,
            "before_offsets": list(settings.CRM_REMINDER_BEFORE_OFFSETS),
            "on_due": settings.CRM_REMINDER_ON_DUE,
            "overdue_offsets": list(settings.CRM_REMINDER_OVERDUE_OFFSETS),
            "before_body": "",
            "due_body": "",
            "overdue_body": "",
            "using_defaults": True,
        }
    data = ReminderSettingsSerializer(row).data
    data["using_defaults"] = False
    return data


def _default_bodies() -> dict:
    """The global template bodies, so the screen can preview what a blank uses."""
    found = {
        template.code: template.body
        for template in SmsTemplate.objects.filter(code__in=TEMPLATE_CODES.values())
    }
    return {slot: found.get(code, "") for slot, code in TEMPLATE_CODES.items()}


def _payload(team: Team) -> dict:
    return {
        **_effective(team),
        "template_codes": TEMPLATE_CODES,
        "default_bodies": _default_bodies(),
        "placeholders": PLACEHOLDERS,
        "sample": SAMPLE_CONTEXT,
    }


@extend_schema(
    tags=["crm-reminders"],
    request=ReminderSettingsSerializer,
    responses={200: OpenApiResponse(description="The team's reminder policy.")},
)
class ReminderSettingsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, team_pk: str):
        return Response(_payload(_team_for(request, team_pk)))

    def patch(self, request, team_pk: str):
        team = _team_for(request, team_pk)
        row = getattr(team, "reminder_settings", None)
        serializer = ReminderSettingsSerializer(row, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)

        if row is None:
            row = ReminderSettings(team=team)
        for field, value in serializer.validated_data.items():
            setattr(row, field, value)
        row.save()
        return Response(_payload(team))


@extend_schema(
    tags=["crm-reminders"],
    request=None,
    responses={200: OpenApiResponse(description="Every reminder for one client.")},
)
class ClientReminderListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, team_pk: str, client_pk: str):
        team = _team_for(request, team_pk)
        client = get_object_or_404(Client, pk=client_pk, team=team)
        rows = (
            PaymentReminder.objects.filter(installment__schedule__client=client)
            .select_related("installment")
            .order_by("-created_at")[:200]
        )
        return Response(PaymentReminderSerializer(rows, many=True).data)


@extend_schema(
    tags=["crm-reminders"],
    request=None,
    responses={
        201: OpenApiResponse(description="Queued."),
        409: OpenApiResponse(description="Nothing to remind: settled or cancelled."),
    },
)
class ManualReminderView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, team_pk: str, installment_pk: str):
        team = _team_for(request, team_pk)
        installment = get_object_or_404(
            ScheduledPayment, pk=installment_pk, schedule__client__team=team
        )
        try:
            reminder = send_manual_reminder(installment=installment, actor=request.user)
        except CrmError as exc:
            conflicts = {"settled", "cancelled"}
            http_status = (
                status.HTTP_409_CONFLICT if exc.code in conflicts else status.HTTP_400_BAD_REQUEST
            )
            return _error(exc.code, str(exc), http_status)
        return Response(PaymentReminderSerializer(reminder).data, status=status.HTTP_201_CREATED)
