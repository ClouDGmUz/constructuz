"""Reading the Telegram log: a summary, a filterable list, and a CSV stream.

Telegram has no delivery receipt or per-message cost, so the summary is just the
counts — what was sent, what failed, what is still queued.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Iterator
from datetime import date

from django.db.models import Count, QuerySet

from .models import TelegramMessage

CSV_HEADERS = (
    "created_at",
    "recipient",
    "chat_id",
    "status",
    "provider_message_id",
    "body",
    "error",
)


def parse_date(value, default: date | None = None) -> date | None:
    if not value:
        return default
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return default


def message_queryset(
    team,
    *,
    status: str = "",
    recipient: str = "",
    date_from: date | None = None,
    date_to: date | None = None,
) -> QuerySet[TelegramMessage]:
    messages = TelegramMessage.objects.filter(team=team)
    if status:
        messages = messages.filter(status=status)
    if recipient:
        messages = messages.filter(recipient_label__icontains=recipient)
    if date_from:
        messages = messages.filter(created_at__date__gte=date_from)
    if date_to:
        messages = messages.filter(created_at__date__lte=date_to)
    return messages


def message_summary(team, *, since: date, until: date) -> dict:
    window = TelegramMessage.objects.filter(
        team=team, created_at__date__gte=since, created_at__date__lte=until
    )
    counts = {row["status"]: row["n"] for row in window.values("status").annotate(n=Count("id"))}
    return {
        "from": since.isoformat(),
        "to": until.isoformat(),
        "total": sum(counts.values()),
        "sent": counts.get(TelegramMessage.Status.SENT, 0),
        "failed": counts.get(TelegramMessage.Status.FAILED, 0),
        "queued": counts.get(TelegramMessage.Status.QUEUED, 0)
        + counts.get(TelegramMessage.Status.SENDING, 0),
    }


def _csv_row(message: TelegramMessage) -> list:
    return [
        message.created_at.isoformat(),
        message.recipient_label,
        "" if message.recipient_chat_id is None else message.recipient_chat_id,
        message.status,
        "" if message.provider_message_id is None else message.provider_message_id,
        message.body,
        message.error,
    ]


def iter_messages_csv(messages: Iterable[TelegramMessage]) -> Iterator[str]:
    buffer = io.StringIO()
    writer = csv.writer(buffer)

    def drain() -> str:
        buffer.seek(0)
        value = buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)
        return value

    writer.writerow(CSV_HEADERS)
    yield drain()

    for message in messages.iterator(chunk_size=1000):
        writer.writerow(_csv_row(message))
        yield drain()
