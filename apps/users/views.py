"""Authentication and user endpoints (phone-first, Telegram-confirmed)."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import generics, status
from rest_framework.exceptions import Throttled
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView

from .models import PhoneLoginSession
from .serializers import (
    PhoneLoginPollSerializer,
    PhoneLoginStartResponseSerializer,
    PhoneLoginStartSerializer,
    PhoneLoginStatusSerializer,
    PhoneLoginVerifySerializer,
    PhoneTokenObtainPairSerializer,
    SetPasswordSerializer,
    TokenPairSerializer,
    UserSerializer,
)
from .services import PhoneLoginError, issue_tokens, start_login, verify_code

User = get_user_model()


class PhoneLoginThrottle(AnonRateThrottle):
    scope = "phone_login"


def _error(code: str, message: str, http_status: int, details: dict | None = None) -> Response:
    return Response(
        {"error": {"code": code, "message": message, "details": details or {}}},
        status=http_status,
    )


@extend_schema(
    tags=["auth"],
    request=PhoneLoginStartSerializer,
    responses={200: PhoneLoginStartResponseSerializer},
    description=(
        "Start a phone login. Unknown numbers get a Telegram deep link (`mode=link`) "
        "to open the bot and share their contact; numbers already bound to a Telegram "
        "account get a six-digit code by direct message (`mode=code`)."
    ),
)
class PhoneLoginStartView(APIView):
    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [PhoneLoginThrottle]
    serializer_class = PhoneLoginStartSerializer

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            result = start_login(phone=serializer.validated_data["phone"], ip=_client_ip(request))
        except PhoneLoginError as exc:
            if exc.code == "too_many_requests":
                raise Throttled(detail=str(exc)) from exc
            return _error(exc.code, str(exc), status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response(result.as_payload())


@extend_schema(
    tags=["auth"],
    request=PhoneLoginPollSerializer,
    responses={200: PhoneLoginStatusSerializer},
    description=(
        "Poll a `mode=link` session. Returns `pending` until the bot confirms the "
        "shared contact, then returns the token pair exactly once."
    ),
)
class PhoneLoginPollView(APIView):
    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [PhoneLoginThrottle]
    serializer_class = PhoneLoginPollSerializer

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        session = _get_session(serializer.validated_data["session_id"])
        if session is None:
            return _error("not_found", "Unknown login session.", status.HTTP_404_NOT_FOUND)

        if session.status == PhoneLoginSession.Status.CONFIRMED:
            tokens = issue_tokens(session)
            return Response(
                {"status": "confirmed", **tokens, "user": UserSerializer(session.user).data}
            )
        if session.status == PhoneLoginSession.Status.CONSUMED:
            return _error("already_used", "This session was already used.", status.HTTP_410_GONE)
        if session.status == PhoneLoginSession.Status.FAILED:
            # `reason` tells a refused-but-real number (not_provisioned) apart
            # from a mismatch, so the app can offer the application form.
            payload = {"status": "failed"}
            if session.failure_reason:
                payload["reason"] = session.failure_reason
            return Response(payload)
        if session.is_expired:
            return Response({"status": "expired"})
        return Response({"status": "pending"})


@extend_schema(
    tags=["auth"],
    request=PhoneLoginVerifySerializer,
    responses={200: TokenPairSerializer},
    description="Submit the six-digit code the bot sent for a `mode=code` session.",
)
class PhoneLoginVerifyView(APIView):
    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [PhoneLoginThrottle]
    serializer_class = PhoneLoginVerifySerializer

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        session = _get_session(serializer.validated_data["session_id"])
        if session is None:
            return _error("not_found", "Unknown login session.", status.HTTP_404_NOT_FOUND)
        if not session.is_open:
            return _error(
                "session_closed",
                "This login session has expired or been used.",
                status.HTTP_410_GONE,
            )
        if not verify_code(session, serializer.validated_data["code"]):
            return _error("invalid_code", "Incorrect code.", status.HTTP_400_BAD_REQUEST)

        tokens = issue_tokens(session)
        return Response({**tokens, "user": UserSerializer(session.user).data})


@extend_schema(tags=["auth"], description="Password login for accounts that have set one.")
class LoginView(TokenObtainPairView):
    serializer_class = PhoneTokenObtainPairSerializer
    permission_classes = [AllowAny]


@extend_schema(
    tags=["auth"],
    request=None,
    responses={205: OpenApiResponse(description="Refresh token blacklisted.")},
)
class LogoutView(APIView):
    """Blacklist the supplied refresh token."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        refresh = request.data.get("refresh")
        if not refresh:
            return _error("invalid", "refresh token required", status.HTTP_400_BAD_REQUEST)
        try:
            RefreshToken(refresh).blacklist()
        except TokenError:
            return _error("invalid", "token is invalid", status.HTTP_400_BAD_REQUEST)
        return Response(status=status.HTTP_205_RESET_CONTENT)


@extend_schema(tags=["users"])
class MeView(generics.RetrieveUpdateAPIView):
    """Read or update the profile of the authenticated account."""

    serializer_class = UserSerializer
    permission_classes = [IsAuthenticated]

    def get_object(self):
        return self.request.user


@extend_schema(
    tags=["users"],
    request=SetPasswordSerializer,
    responses={204: OpenApiResponse(description="Password set.")},
    description=(
        "Set or change the account password. `current_password` is required only "
        "if the account already has a usable password."
    ),
)
class SetPasswordView(APIView):
    serializer_class = SetPasswordSerializer
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = self.serializer_class(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(status=status.HTTP_204_NO_CONTENT)


def _get_session(session_id) -> PhoneLoginSession | None:
    return PhoneLoginSession.objects.filter(pk=session_id).select_related("user").first()


def _client_ip(request) -> str | None:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")
