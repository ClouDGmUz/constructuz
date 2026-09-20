"""Per-team Telegram bot settings, a compose endpoint, and the message log.

Team-scoped — ``/teams/<team_pk>/telegram/`` — and leader-only (``sms.manage``,
the same capability that guards the SMS side), since connecting a bot spends the
team's identity. A team the caller is not on is a 404; a member is a 403.

The bot token goes in and never comes out: a read says only whether a token is
set, the bot's username, and its health.
"""

from __future__ import annotations

from datetime import timedelta

from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.teams.models import Team
from apps.teams.roles import SMS_MANAGE

from . import reports
from .models import TelegramBotConfig
from .outbox import TelegramOutboxError, enqueue, verify
from .serializers import (
    TelegramBotInstallSerializer,
    TelegramBotSerializer,
    TelegramMessageSerializer,
    TelegramSendSerializer,
)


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


def _bot_payload(team: Team) -> dict:
    config = getattr(team, "telegram_bot", None)
    if config is None:
        return {
            "bot_username": "",
            "is_enabled": False,
            "status": TelegramBotConfig.Status.UNKNOWN,
            "last_checked_at": None,
            "last_error": "",
            "has_token": False,
            "connected": False,
        }
    data = TelegramBotSerializer(config).data
    data["connected"] = True
    return data


@extend_schema(
    tags=["telegram"],
    request=None,
    responses={200: OpenApiResponse(description="The team's bot, or none.")},
)
class TelegramSettingsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, team_pk: str):
        return Response(_bot_payload(_team_for(request, team_pk)))


@extend_schema(
    tags=["telegram"],
    request=TelegramBotInstallSerializer,
    responses={200: OpenApiResponse(description="The bot after a getMe check.")},
)
class TelegramInstallView(APIView):
    """Connect a bot, or replace the token of one already connected."""

    permission_classes = [IsAuthenticated]

    def post(self, request, team_pk: str):
        team = _team_for(request, team_pk)
        serializer = TelegramBotInstallSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        config, _ = TelegramBotConfig.objects.get_or_create(
            team=team, defaults={"created_by": request.user}
        )
        config.set_token(serializer.validated_data["token"])
        config.is_enabled = True
        config.save()
        verify(config, serializer.validated_data["token"])
        return Response(_bot_payload(team))


@extend_schema(
    tags=["telegram"],
    request=None,
    responses={200: OpenApiResponse(description="Whether the bot responds.")},
)
class TelegramTestView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, team_pk: str):
        team = _team_for(request, team_pk)
        config = getattr(team, "telegram_bot", None)
        if config is None:
            return _error(
                "no_telegram_bot", "No Telegram bot is connected.", status.HTTP_404_NOT_FOUND
            )
        verify(config)
        return Response(
            {
                "ok": config.status == TelegramBotConfig.Status.CONNECTED,
                "status": config.status,
                "message": config.last_error,
                "username": config.bot_username,
            }
        )


@extend_schema(
    tags=["telegram"],
    request=None,
    responses={204: OpenApiResponse(description="Disconnected.")},
)
class TelegramConfigDeleteView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, team_pk: str):
        team = _team_for(request, team_pk)
        config = getattr(team, "telegram_bot", None)
        if config is not None:
            config.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


# --- compose and log -------------------------------------------------------


@extend_schema(
    tags=["telegram"],
    request=TelegramSendSerializer,
    responses={201: TelegramMessageSerializer},
)
class TelegramSendView(APIView):
    """Queue a message to a team member or a raw chat id."""

    permission_classes = [IsAuthenticated]

    def post(self, request, team_pk: str):
        team = _team_for(request, team_pk)
        serializer = TelegramSendSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = None
        user_id = serializer.validated_data.get("user")
        if user_id is not None:
            membership = team.memberships.select_related("user").filter(user_id=user_id).first()
            if membership is None:
                return _error(
                    "not_a_member",
                    "That account is not on this team.",
                    status.HTTP_400_BAD_REQUEST,
                )
            user = membership.user

        try:
            message = enqueue(
                team=team,
                body=serializer.validated_data["body"],
                user=user,
                chat_id=serializer.validated_data.get("chat_id"),
                created_by=request.user,
            )
        except TelegramOutboxError as exc:
            return _error(exc.code, str(exc), status.HTTP_400_BAD_REQUEST)

        return Response(TelegramMessageSerializer(message).data, status=status.HTTP_201_CREATED)


def _message_filters(request) -> dict:
    params = request.query_params
    return {
        "status": params.get("status", ""),
        "recipient": params.get("recipient", ""),
        "date_from": reports.parse_date(params.get("from")),
        "date_to": reports.parse_date(params.get("to")),
    }


@extend_schema(
    tags=["telegram"],
    request=None,
    responses={200: TelegramMessageSerializer(many=True)},
)
class TelegramMessageListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, team_pk: str):
        team = _team_for(request, team_pk)
        messages = reports.message_queryset(team, **_message_filters(request))
        paginator = PageNumberPagination()
        paginator.page_size = 50
        page = paginator.paginate_queryset(messages, request, view=self)
        return paginator.get_paginated_response(TelegramMessageSerializer(page, many=True).data)


@extend_schema(
    tags=["telegram"],
    request=None,
    responses={200: OpenApiResponse(description="Counts over a date range.")},
)
class TelegramSummaryView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, team_pk: str):
        team = _team_for(request, team_pk)
        today = timezone.localdate()
        until = reports.parse_date(request.query_params.get("to"), today)
        since = reports.parse_date(request.query_params.get("from"), until - timedelta(days=30))
        return Response(reports.message_summary(team, since=since, until=until))


@extend_schema(
    tags=["telegram"],
    request=None,
    responses={(200, "text/csv"): bytes},
)
class TelegramMessageExportView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, team_pk: str):
        team = _team_for(request, team_pk)
        messages = reports.message_queryset(team, **_message_filters(request))
        response = StreamingHttpResponse(
            reports.iter_messages_csv(messages), content_type="text/csv"
        )
        response["Content-Disposition"] = (
            f'attachment; filename="telegram-{timezone.now():%Y-%m-%d}.csv"'
        )
        return response
