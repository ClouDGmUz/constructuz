"""Delivery callbacks from an SMS gateway.

Unlike a payment webhook, nothing here grants anything, so the endpoint is not
signed by the provider and cannot be. Where ``SMS_CALLBACK_SECRET`` is set it is
required (as ``?secret=`` or the ``X-Sms-Secret`` header); where it is not, the
route accepts reports, because a delivery status that is missed only costs a
stale dashboard, never money.
"""

from __future__ import annotations

import hmac
import logging

from django.conf import settings
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .providers import UnknownProvider, get_provider
from .services import handle_delivery

logger = logging.getLogger(__name__)


@extend_schema(
    tags=["sms"],
    request=None,
    responses={
        200: OpenApiResponse(description="Recorded."),
        401: OpenApiResponse(description="The callback secret did not match."),
        404: OpenApiResponse(description="No such provider is configured."),
    },
    description=(
        "SMS delivery report. The URL segment names the provider. Nothing is "
        "granted here, so the endpoint is not signed by the gateway; where "
        "SMS_CALLBACK_SECRET is set it is required as ?secret= or the "
        "X-Sms-Secret header. A redelivered report is stored once and changes "
        "nothing."
    ),
)
class DeliveryCallbackView(APIView):
    """One endpoint, every provider, keyed by the registry code in the path."""

    permission_classes = [AllowAny]
    authentication_classes: list = []
    throttle_classes: list = []

    def post(self, request, provider: str):
        try:
            get_provider(provider)
        except UnknownProvider as exc:
            return Response(
                {"error": {"code": exc.code, "message": str(exc), "details": {}}},
                status=status.HTTP_404_NOT_FOUND,
            )

        secret = settings.SMS_CALLBACK_SECRET
        if secret:
            given = request.query_params.get("secret") or request.headers.get("X-Sms-Secret", "")
            if not hmac.compare_digest(secret, given):
                return Response(
                    {
                        "error": {
                            "code": "sms_callback_unauthenticated",
                            "message": "The callback secret did not match.",
                            "details": {},
                        }
                    },
                    status=status.HTTP_401_UNAUTHORIZED,
                )

        payload = request.data if isinstance(request.data, dict) else {"data": request.data}
        # A failure to record is a 500 on purpose, so the provider tries again.
        handle_delivery(provider, payload)
        return Response({"status": "success"})
