"""Per-team SMS provider settings.

Nested under a team — ``/teams/<team_pk>/sms/providers/`` — and leader-only
(``sms.manage``), because connecting a gateway means holding its credentials and
spending its balance. A team the caller is not on is a 404; a member is a 403.

Credentials go in, never out: the API returns whether a provider is connected,
its sender and its health, and nothing that could be replayed.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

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
from .models import SmsProviderConfig
from .providers import build_provider, catalog
from .providers.base import SmsAuthError, SmsError
from .serializers import (
    ProviderInstallSerializer,
    ProviderUpdateSerializer,
    SmsMessageSerializer,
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


def _catalog_entry(code: str) -> dict | None:
    return next((entry for entry in catalog() if entry["code"] == code), None)


def _config_payload(config: SmsProviderConfig) -> dict:
    return {
        "code": config.provider,
        "is_enabled": config.is_enabled,
        "is_default": config.is_default,
        "status": config.status,
        "sender": config.sender,
        "last_checked_at": config.last_checked_at,
        "last_error": config.last_error,
    }


def _verify(config: SmsProviderConfig, code: str) -> Decimal | None:
    """Prove the stored credentials work and record the verdict on the row."""
    config.last_checked_at = timezone.now()
    try:
        balance = build_provider(code, config.get_credentials()).balance()
    except SmsAuthError as exc:
        config.status = SmsProviderConfig.Status.ERROR
        config.last_error = str(exc)
        config.save()
        return None
    except SmsError as exc:
        config.status = SmsProviderConfig.Status.UNKNOWN
        config.last_error = str(exc)
        config.save()
        return None
    config.status = SmsProviderConfig.Status.CONNECTED
    config.last_error = ""
    config.save()
    return balance


@extend_schema(
    tags=["sms"],
    request=None,
    responses={200: OpenApiResponse(description="The provider catalogue.")},
)
class SmsProviderListView(APIView):
    """The installable catalogue, merged with what this team has connected."""

    permission_classes = [IsAuthenticated]

    def get(self, request, team_pk: str):
        team = _team_for(request, team_pk)
        installed = {config.provider: config for config in team.sms_providers.all()}

        providers = []
        for entry in catalog():
            config = installed.get(entry["code"])
            providers.append(
                {
                    **entry,
                    "installed": config is not None,
                    "config": _config_payload(config) if config is not None else None,
                }
            )
        return Response({"providers": providers})


@extend_schema(
    tags=["sms"],
    request=ProviderInstallSerializer,
    responses={
        200: OpenApiResponse(description="Credentials replaced."),
        201: OpenApiResponse(description="Provider connected."),
    },
)
class SmsProviderInstallView(APIView):
    """Connect a gateway, or replace the credentials of one already connected."""

    permission_classes = [IsAuthenticated]

    def post(self, request, team_pk: str, code: str):
        team = _team_for(request, team_pk)
        entry = _catalog_entry(code)
        if entry is None:
            return _error(
                "unknown_sms_provider",
                f"No installable SMS provider named '{code}'.",
                status.HTTP_404_NOT_FOUND,
            )

        serializer = ProviderInstallSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        credentials = serializer.validated_data["credentials"]

        missing = [
            field["key"]
            for field in entry["fields"]
            if field["required"] and not credentials.get(field["key"])
        ]
        if missing:
            return _error(
                "sms_credentials_incomplete",
                f"Missing: {', '.join(missing)}.",
                status.HTTP_400_BAD_REQUEST,
            )

        config, created = SmsProviderConfig.objects.get_or_create(
            team=team, provider=code, defaults={"created_by": request.user}
        )
        config.set_credentials(credentials)
        config.is_enabled = True

        make_default = serializer.validated_data.get("is_default")
        if make_default is None:
            make_default = not (
                team.sms_providers.exclude(pk=config.pk).filter(is_default=True).exists()
            )
        if make_default:
            team.sms_providers.exclude(pk=config.pk).update(is_default=False)
        config.is_default = bool(make_default)
        config.save()

        _verify(config, code)
        return Response(
            _config_payload(config),
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


@extend_schema(
    tags=["sms"],
    request=ProviderUpdateSerializer,
    responses={200: OpenApiResponse(description="The provider's new state.")},
)
class SmsProviderDetailView(APIView):
    """Turn a connection on or off, move the default, or remove it."""

    permission_classes = [IsAuthenticated]

    def patch(self, request, team_pk: str, code: str):
        team = _team_for(request, team_pk)
        config = get_object_or_404(SmsProviderConfig, team=team, provider=code)
        serializer = ProviderUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        if serializer.validated_data.get("is_default") is True:
            team.sms_providers.exclude(pk=config.pk).update(is_default=False)
            config.is_default = True
        elif serializer.validated_data.get("is_default") is False:
            config.is_default = False

        if "is_enabled" in serializer.validated_data:
            config.is_enabled = serializer.validated_data["is_enabled"]

        config.save()
        return Response(_config_payload(config))

    def delete(self, request, team_pk: str, code: str):
        team = _team_for(request, team_pk)
        config = get_object_or_404(SmsProviderConfig, team=team, provider=code)
        was_default = config.is_default
        config.delete()

        if was_default:
            successor = team.sms_providers.filter(is_enabled=True).order_by("provider").first()
            if successor is not None:
                successor.is_default = True
                successor.save(update_fields=["is_default", "updated_at"])
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(
    tags=["sms"],
    request=None,
    responses={200: OpenApiResponse(description="Whether the connection works.")},
)
class SmsProviderTestView(APIView):
    """Re-check a connection without changing it."""

    permission_classes = [IsAuthenticated]

    def post(self, request, team_pk: str, code: str):
        team = _team_for(request, team_pk)
        config = get_object_or_404(SmsProviderConfig, team=team, provider=code)
        balance = _verify(config, code)
        return Response(
            {
                "ok": config.status == SmsProviderConfig.Status.CONNECTED,
                "status": config.status,
                "message": config.last_error,
                "balance": str(balance) if balance is not None else None,
            }
        )


# --- the log ---------------------------------------------------------------


def _message_filters(request) -> dict:
    """The filters the log and its export share, straight off the query string."""
    params = request.query_params
    return {
        "status": params.get("status", ""),
        "template": params.get("template", ""),
        "provider": params.get("provider", ""),
        "phone": params.get("phone", ""),
        "date_from": reports.parse_date(params.get("from")),
        "date_to": reports.parse_date(params.get("to")),
    }


@extend_schema(
    tags=["sms"],
    request=None,
    responses={200: SmsMessageSerializer(many=True)},
)
class SmsMessageListView(APIView):
    """One team's messages, newest first, filtered and paged."""

    permission_classes = [IsAuthenticated]

    def get(self, request, team_pk: str):
        team = _team_for(request, team_pk)
        messages = reports.message_queryset(team, **_message_filters(request))

        paginator = PageNumberPagination()
        paginator.page_size = 50
        page = paginator.paginate_queryset(messages, request, view=self)
        return paginator.get_paginated_response(SmsMessageSerializer(page, many=True).data)


@extend_schema(
    tags=["sms"],
    request=None,
    responses={200: OpenApiResponse(description="Counts, delivery rate and cost.")},
)
class SmsSummaryView(APIView):
    """What the log adds up to over a date range, defaulting to the last 30 days."""

    permission_classes = [IsAuthenticated]

    def get(self, request, team_pk: str):
        team = _team_for(request, team_pk)
        today = timezone.localdate()
        until = reports.parse_date(request.query_params.get("to"), today)
        since = reports.parse_date(request.query_params.get("from"), until - timedelta(days=30))
        return Response(reports.message_summary(team, since=since, until=until))


@extend_schema(
    tags=["sms"],
    request=None,
    responses={(200, "text/csv"): bytes},
)
class SmsMessageExportView(APIView):
    """The filtered log as a streamed CSV; the same filters as the list."""

    permission_classes = [IsAuthenticated]

    def get(self, request, team_pk: str):
        team = _team_for(request, team_pk)
        messages = reports.message_queryset(team, **_message_filters(request))
        response = StreamingHttpResponse(
            reports.iter_messages_csv(messages), content_type="text/csv"
        )
        response["Content-Disposition"] = (
            f'attachment; filename="sms-{timezone.now():%Y-%m-%d}.csv"'
        )
        return response
