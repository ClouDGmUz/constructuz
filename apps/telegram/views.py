"""Telegram webhook receiver."""

from __future__ import annotations

import hmac
import logging

from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from .handlers import handle_update

logger = logging.getLogger(__name__)

SECRET_HEADER = "HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN"


@extend_schema(exclude=True)
class TelegramWebhookView(APIView):
    """Receives updates from Telegram.

    Authenticated by the ``secret_token`` registered with ``setWebhook``, which
    Telegram echoes in the ``X-Telegram-Bot-Api-Secret-Token`` header. The URL
    also carries the secret so unauthenticated scanners never reach the handler.

    Always answers ``200``: a non-2xx makes Telegram redeliver the same update
    indefinitely, so processing errors are logged instead of surfaced.
    """

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes: list = []

    def post(self, request: Request, secret: str) -> Response:
        expected = settings.TELEGRAM_WEBHOOK_SECRET
        header = request.META.get(SECRET_HEADER, "")

        if not expected:
            logger.error("TELEGRAM_WEBHOOK_SECRET is unset; refusing webhook traffic")
            return Response(status=status.HTTP_403_FORBIDDEN)

        url_ok = hmac.compare_digest(secret, expected)
        header_ok = hmac.compare_digest(header, expected) if header else False

        if not (url_ok and (header_ok or not settings.TELEGRAM_REQUIRE_SECRET_HEADER)):
            logger.warning("Rejected Telegram webhook call with a bad secret")
            return Response(status=status.HTTP_403_FORBIDDEN)

        if not isinstance(request.data, dict):
            return Response({"ok": True})

        handle_update(request.data)
        return Response({"ok": True})
