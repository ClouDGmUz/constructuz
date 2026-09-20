"""Queueing Telegram messages and draining them through a team's own bot.

Mirrors :mod:`apps.sms.services`: ``enqueue`` writes a row and the ``tg_send``
command drains it, claiming rows under ``skip_locked`` so several workers scale.
Nothing here touches a request cycle, and the bot token is only read at send
time from the team's encrypted config.
"""

from __future__ import annotations

import logging
from collections import defaultdict

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .client import TelegramBot, TelegramError
from .models import TelegramBotConfig, TelegramMessage

logger = logging.getLogger(__name__)


class TelegramOutboxError(Exception):
    """A message could not be queued, or its bot is unusable."""

    code = "telegram_error"


def config_for(team) -> TelegramBotConfig:
    """The team's enabled bot, or an error — sending never falls back silently."""
    config = getattr(team, "telegram_bot", None)
    if config is None or not config.is_enabled or not config.has_token:
        raise TelegramOutboxError("No Telegram bot is connected for this team.")
    return config


def enqueue(
    *,
    team,
    body: str,
    user=None,
    chat_id: int | None = None,
    idempotency_key: str = "",
    created_by=None,
    send_after=None,
    max_attempts: int | None = None,
) -> TelegramMessage:
    """Put one message in the outbox, addressed to a member or a raw chat id."""
    text = (body or "").strip()
    if not text:
        raise TelegramOutboxError("Message body is empty.")
    if user is None and chat_id is None:
        raise TelegramOutboxError("Choose someone to send to.")

    config = config_for(team)
    label = (user.full_name or user.phone) if user is not None else str(chat_id)
    fields = {
        "team": team,
        "bot": config,
        "recipient_user": user,
        "recipient_chat_id": chat_id,
        "recipient_label": label,
        "body": text,
        "max_attempts": max_attempts or settings.TELEGRAM_MAX_ATTEMPTS,
        "next_attempt_at": send_after or timezone.now(),
        "created_by": created_by,
    }
    if idempotency_key:
        message, _ = TelegramMessage.objects.get_or_create(
            idempotency_key=idempotency_key, defaults=fields
        )
        return message
    return TelegramMessage.objects.create(**fields)


def send_due(*, limit: int = 200, now=None) -> list[TelegramMessage]:
    """Send every queued message that is due, and return the ones attempted."""
    now = now or timezone.now()
    claimed = _claim(limit=limit, now=now)
    if not claimed:
        return []

    grouped: dict[object, list[TelegramMessage]] = defaultdict(list)
    for message in claimed:
        grouped[message.bot_id].append(message)

    attempted: list[TelegramMessage] = []
    for messages in grouped.values():
        attempted.extend(_deliver(messages))
    return attempted


def _claim(*, limit: int, now) -> list[TelegramMessage]:
    with transaction.atomic():
        rows = list(
            TelegramMessage.objects.select_for_update(skip_locked=True)
            .filter(status=TelegramMessage.Status.QUEUED, next_attempt_at__lte=now)
            .order_by("next_attempt_at", "created_at")[:limit]
        )
        if rows:
            TelegramMessage.objects.filter(id__in=[row.id for row in rows]).update(
                status=TelegramMessage.Status.SENDING, updated_at=now
            )
            for row in rows:
                row.status = TelegramMessage.Status.SENDING
        return rows


def _bot_for(message: TelegramMessage) -> TelegramBot:
    config = message.bot
    if config is None:
        raise TelegramOutboxError("The bot this message used has been removed.")
    token = config.get_token()
    if not token:
        raise TelegramOutboxError("The bot's token could not be read; re-enter it.")
    return TelegramBot(token)


def _deliver(messages: list[TelegramMessage]) -> list[TelegramMessage]:
    try:
        bot = _bot_for(messages[0])
    except TelegramOutboxError as exc:
        # Nothing about this group can be sent.
        for message in messages:
            message.mark_failed(str(exc))
        return list(messages)

    attempted: list[TelegramMessage] = []
    for message in messages:
        chat_id = message.chat_id
        if chat_id is None:
            message.mark_failed("This recipient has no Telegram chat.")
            attempted.append(message)
            continue
        try:
            result = bot.send_message(int(chat_id), message.body)
        except TelegramError as exc:
            _reschedule(message, str(exc))
            attempted.append(message)
            continue
        message_id = result.get("message_id") if isinstance(result, dict) else None
        message.mark_sent(int(message_id) if message_id is not None else None)
        attempted.append(message)
    return attempted


def deliver_message(message: TelegramMessage) -> TelegramMessage:
    """Send one message now; used by the admin's "Send now"."""
    if message.status == TelegramMessage.Status.SENT:
        return message
    message.status = TelegramMessage.Status.SENDING
    message.save(update_fields=["status", "updated_at"])
    _deliver([message])
    message.refresh_from_db()
    return message


def _reschedule(message: TelegramMessage, error: str) -> None:
    if message.attempts + 1 >= message.max_attempts:
        message.mark_failed(error)
    else:
        message.mark_retry(error, delay_seconds=_backoff(message.attempts + 1))


def _backoff(attempt: int) -> int:
    base = settings.TELEGRAM_RETRY_BASE_SECONDS
    cap = settings.TELEGRAM_RETRY_MAX_SECONDS
    return min(base * (2 ** max(0, attempt - 1)), cap)


def verify(config: TelegramBotConfig, token: str | None = None) -> dict | None:
    """Check a token with ``getMe`` and record the verdict on the config."""
    config.last_checked_at = timezone.now()
    candidate = token if token is not None else config.get_token()
    if not candidate:
        config.status = TelegramBotConfig.Status.ERROR
        config.last_error = "No token was given."
        config.save()
        return None

    try:
        me = TelegramBot(candidate).get_me()
    except TelegramError as exc:
        config.status = TelegramBotConfig.Status.ERROR
        config.last_error = str(exc)
        config.save()
        return None

    config.status = TelegramBotConfig.Status.CONNECTED
    config.bot_username = str(me.get("username") or "")
    config.last_error = ""
    config.save()
    return me
