"""Reading the SMS log: a summary, a filterable list, and a CSV stream.

Nothing here computes a status — it reports the rows the worker and the status
sync have already written, so opening the page never calls a gateway. Cost is in
minor units of ``cost_currency``, filled by ``sms_sync_status``; a message whose
cost the gateway has not reported yet simply has none.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Iterator
from datetime import date

from django.db.models import Count, QuerySet, Sum

from .models import SmsMessage

#: Columns of the exported CSV, in order.
CSV_HEADERS = (
    "created_at",
    "to_phone",
    "template",
    "status",
    "provider",
    "provider_status",
    "parts_count",
    "cost",
    "cost_currency",
    "body",
    "error",
)


def parse_date(value, default: date | None = None) -> date | None:
    """An ISO date from a query string, or ``default`` when absent or bad."""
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
    template: str = "",
    provider: str = "",
    phone: str = "",
    date_from: date | None = None,
    date_to: date | None = None,
) -> QuerySet[SmsMessage]:
    """One team's messages, narrowed by whatever filters were given."""
    messages = SmsMessage.objects.filter(team=team).select_related("template")
    if status:
        messages = messages.filter(status=status)
    if template:
        messages = messages.filter(template__code=template)
    if provider:
        messages = messages.filter(provider=provider)
    if phone:
        messages = messages.filter(to_phone__icontains=phone)
    if date_from:
        messages = messages.filter(created_at__date__gte=date_from)
    if date_to:
        messages = messages.filter(created_at__date__lte=date_to)
    return messages


def message_summary(team, *, since: date, until: date) -> dict:
    """Counts, delivery rate and cost for one team over a date range."""
    window = SmsMessage.objects.filter(
        team=team, created_at__date__gte=since, created_at__date__lte=until
    )
    counts = {row["status"]: row["n"] for row in window.values("status").annotate(n=Count("id"))}

    sent = counts.get(SmsMessage.Status.SENT, 0)
    delivered = window.filter(delivered_at__isnull=False).count()
    cost = window.aggregate(total=Sum("cost"))["total"] or 0
    currency = (
        window.exclude(cost_currency="").values_list("cost_currency", flat=True).first() or ""
    )
    by_template = [
        {"template": row["template__code"] or "", "count": row["n"]}
        for row in window.values("template__code").annotate(n=Count("id")).order_by("-n")
    ]

    return {
        "from": since.isoformat(),
        "to": until.isoformat(),
        "total": sum(counts.values()),
        "sent": sent,
        "delivered": delivered,
        "failed": counts.get(SmsMessage.Status.FAILED, 0),
        "queued": counts.get(SmsMessage.Status.QUEUED, 0)
        + counts.get(SmsMessage.Status.SENDING, 0),
        # Over what was accepted for delivery, which is the only denominator
        # that means anything — a queued message has not failed yet.
        "delivery_rate": round(delivered / sent * 100, 1) if sent else 0.0,
        "cost": cost,
        "cost_currency": currency,
        "by_template": by_template,
    }


def _csv_row(message: SmsMessage) -> list:
    return [
        message.created_at.isoformat(),
        message.to_phone,
        message.template.code if message.template_id else "",
        message.status,
        message.provider,
        message.provider_status,
        "" if message.parts_count is None else message.parts_count,
        "" if message.cost is None else message.cost,
        message.cost_currency,
        message.body,
        message.error,
    ]


def iter_messages_csv(messages: Iterable[SmsMessage]) -> Iterator[str]:
    """Stream a filtered log as CSV, a row at a time.

    The queryset is expected to be ordered and is iterated in chunks, so a team
    with a large log can download it without the whole table in memory.
    """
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
