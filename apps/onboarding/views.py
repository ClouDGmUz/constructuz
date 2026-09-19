"""The public endpoint an unregistered number applies through."""

from __future__ import annotations

from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from apps.users.models import PhoneLoginSession

from .models import AccessRequest
from .serializers import AccessRequestCreateSerializer, AccessRequestSerializer


class AccessRequestThrottle(AnonRateThrottle):
    scope = "access_request"


def _client_ip(request) -> str | None:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


@extend_schema(
    tags=["onboarding"],
    request=AccessRequestCreateSerializer,
    responses={
        201: AccessRequestSerializer,
        200: OpenApiResponse(description="An open application already existed; it was updated."),
        403: OpenApiResponse(description="The login session did not prove this number."),
    },
    description=(
        "Apply for access after the bot has refused a number. The session id is the "
        "refused link session: the phone comes from it, not from the request, so an "
        "application is always about a number its owner has confirmed."
    ),
)
class AccessRequestCreateView(APIView):
    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [AccessRequestThrottle]
    serializer_class = AccessRequestCreateSerializer

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        session = PhoneLoginSession.objects.filter(pk=data["session_id"]).first()
        if session is None or not session.can_apply:
            return Response(
                {
                    "error": {
                        "code": "not_eligible",
                        "message": (
                            "Start the sign-in again and share your number in Telegram "
                            "before applying."
                        ),
                        "details": {},
                    }
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        application, created = AccessRequest.objects.update_or_create(
            phone=session.phone,
            status=AccessRequest.Status.PENDING,
            defaults={
                "company_name": data["company_name"],
                "first_name": data.get("first_name", ""),
                "last_name": data.get("last_name", ""),
                "email": data.get("email") or None,
                "note": data.get("note", ""),
                "telegram_id": session.telegram_id,
                "created_ip": _client_ip(request),
            },
        )

        return Response(
            AccessRequestSerializer(application).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )
