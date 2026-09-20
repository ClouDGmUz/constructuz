"""Phone-login orchestration, kept out of the views so it stays testable."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework_simplejwt.tokens import RefreshToken

from apps.core.qr import svg_data_uri
from apps.telegram.client import TelegramError, get_bot

from .models import PhoneLoginSession

logger = logging.getLogger(__name__)
User = get_user_model()

CODE_MESSAGE = (
    "Your sign-in code is <b>{code}</b>.\n"
    "It expires in {minutes} minutes. If you didn't request it, ignore this message."
)


class PhoneLoginError(Exception):
    """Login could not be started; ``code`` is the machine-readable reason."""

    def __init__(self, message: str, code: str = "phone_login_failed"):
        super().__init__(message)
        self.code = code


@dataclass
class StartResult:
    session: PhoneLoginSession
    deep_link: str | None = None
    qr_svg: str | None = None

    def as_payload(self) -> dict:
        payload = {
            "session_id": str(self.session.id),
            "mode": self.session.mode,
            "expires_at": self.session.expires_at,
        }
        if self.session.mode == PhoneLoginSession.Mode.LINK:
            payload |= {
                "deep_link": self.deep_link,
                "qr_svg": self.qr_svg,
                "bot_username": settings.TELEGRAM_BOT_USERNAME,
            }
        return payload


def start_login(phone: str, ip: str | None = None) -> StartResult:
    """Open a login session for ``phone``.

    A phone already bound to a Telegram account gets a code by direct message;
    anyone else gets a deep link that walks them through sharing their contact.
    """
    _enforce_rate_limit(phone)
    _expire_open_sessions(phone)

    user = User.objects.filter(phone=phone, telegram_id__isnull=False, is_active=True).first()
    if user is not None:
        return _start_code_login(phone, user, ip)
    return _start_link_login(phone, ip)


def _start_link_login(phone: str, ip: str | None) -> StartResult:
    if not settings.TELEGRAM_BOT_USERNAME:
        raise PhoneLoginError(
            "TELEGRAM_BOT_USERNAME is not configured.", code="telegram_not_configured"
        )

    session = PhoneLoginSession.objects.create(
        phone=phone,
        mode=PhoneLoginSession.Mode.LINK,
        nonce=PhoneLoginSession.new_nonce(),
        created_ip=ip,
        expires_at=timezone.now() + timedelta(seconds=settings.PHONE_LOGIN_LINK_TTL),
    )
    deep_link = f"https://t.me/{settings.TELEGRAM_BOT_USERNAME}?start={session.nonce}"
    return StartResult(session=session, deep_link=deep_link, qr_svg=svg_data_uri(deep_link))


def _start_code_login(phone: str, user, ip: str | None) -> StartResult:
    session = PhoneLoginSession(
        phone=phone,
        mode=PhoneLoginSession.Mode.CODE,
        nonce=PhoneLoginSession.new_nonce(),
        user=user,
        telegram_id=user.telegram_id,
        telegram_chat_id=user.telegram_id,  # private chat id == user id
        created_ip=ip,
        expires_at=timezone.now() + timedelta(seconds=settings.PHONE_LOGIN_CODE_TTL),
    )
    code = PhoneLoginSession.issue_code()
    session.set_code(code)
    session.save()

    try:
        get_bot().send_message(
            user.telegram_id,
            CODE_MESSAGE.format(code=code, minutes=settings.PHONE_LOGIN_CODE_TTL // 60),
        )
    except TelegramError as exc:
        session.fail()
        logger.warning("Could not deliver login code to %s: %s", phone, exc)
        raise PhoneLoginError(
            "Could not reach you on Telegram. Open the bot and press Start, then try again.",
            code="telegram_unreachable",
        ) from exc

    return StartResult(session=session)


def verify_code(session: PhoneLoginSession, code: str) -> bool:
    """Check ``code`` against the session, counting the attempt either way."""
    if not session.is_open or session.mode != PhoneLoginSession.Mode.CODE:
        return False
    if not session.check_code(code):
        session.register_attempt()
        return False
    session.confirm(user=session.user, telegram_id=session.telegram_id)
    return True


def issue_tokens(session: PhoneLoginSession) -> dict:
    """Mint a token pair for a confirmed session and spend the session."""
    user = session.user
    refresh = RefreshToken.for_user(user)
    session.consume()
    user.last_login = timezone.now()
    user.save(update_fields=["last_login"])
    return {"access": str(refresh.access_token), "refresh": str(refresh)}


def _expire_open_sessions(phone: str) -> None:
    """Only one login attempt per phone may be outstanding at a time."""
    PhoneLoginSession.objects.filter(phone=phone, status=PhoneLoginSession.Status.PENDING).update(
        status=PhoneLoginSession.Status.FAILED
    )


def _enforce_rate_limit(phone: str) -> None:
    window_start = timezone.now() - timedelta(seconds=settings.PHONE_LOGIN_RATE_WINDOW)
    recent = PhoneLoginSession.objects.filter(phone=phone, created_at__gte=window_start).count()
    if recent >= settings.PHONE_LOGIN_RATE_MAX:
        raise PhoneLoginError(
            "Too many login attempts for this number. Try again later.",
            code="too_many_requests",
        )
