"""Payment reminders: turning a due date into a text message.

The worker never talks to a gateway. For each reminder offset that falls today
it finds the instalments due that day, records a :class:`~apps.crm.models.PaymentReminder`
decision and enqueues an SMS. The ``sms_send`` worker does the sending, so a
slow provider or an outage is a queue-depth problem here rather than a slow
command.

Everything is idempotent twice over: ``(installment, offset_days)`` is unique,
and the outbox message carries a matching ``idempotency_key``. Running the
command twice, or two copies at once, still produces one message per offset.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from django.conf import settings
from django.db.models import Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.billing.money import format_minor
from apps.sms.providers.base import SmsError
from apps.sms.services import send_template

from .models import LedgerEntryKind, PaymentReminder, ScheduledPayment

logger = logging.getLogger(__name__)


def reminder_offsets() -> list[tuple[int, str]]:
    """The ladder as ``(days from due, template code)``.

    Negative is before the due date, 0 is the day itself, positive is after it.
    """
    templates = settings.CRM_REMINDER_TEMPLATES
    ladder: list[tuple[int, str]] = []
    ladder += [
        (-int(days), templates["before"])
        for days in settings.CRM_REMINDER_BEFORE_OFFSETS
        if int(days) > 0
    ]
    if settings.CRM_REMINDER_ON_DUE:
        ladder.append((0, templates["due"]))
    ladder += [
        (int(days), templates["overdue"])
        for days in settings.CRM_REMINDER_OVERDUE_OFFSETS
        if int(days) > 0
    ]
    return ladder


def _candidates(due_on: date):
    """Instalments due on ``due_on`` that could be reminded, with what is paid.

    Settled ones are filtered in Python by ``remaining``; the query cannot
    express it without a correlated subquery, and the daily slice is small.
    """
    paid = Coalesce(
        Sum("entries__amount", filter=~Q(entries__kind=LedgerEntryKind.CHARGE)),
        Value(0),
    )
    return (
        ScheduledPayment.objects.filter(
            due_on=due_on,
            cancelled_at__isnull=True,
            schedule__cancelled_at__isnull=True,
            schedule__client__archived_at__isnull=True,
            schedule__client__phone__gt="",
            # A team with no SMS account would only fail closed downstream.
            schedule__client__team__sms_providers__is_enabled=True,
        )
        .select_related("schedule", "schedule__client", "schedule__client__team")
        .annotate(paid=paid)
        .distinct()
    )


def _context(installment, remaining: int, offset_days: int) -> dict:
    return {
        "client_name": installment.schedule.client.name,
        "amount": format_minor(remaining, installment.currency),
        "due_date": installment.due_on.strftime("%d.%m.%Y"),
        "days_left": str(-offset_days),
        "days_overdue": str(offset_days),
    }


def run_payment_reminders(*, today: date | None = None, dry_run: bool = False) -> dict:
    """Send every reminder that falls today, and return what happened."""
    today = today or timezone.localdate()
    summary = {"queued": 0, "skipped": 0, "settled": 0, "duplicate": 0}

    for offset_days, template_code in reminder_offsets():
        due_on = today - timedelta(days=offset_days)
        for installment in _candidates(due_on):
            remaining = installment.amount + (installment.paid or 0)
            if remaining <= 0:
                summary["settled"] += 1
                continue

            key = f"crm-reminder:{installment.pk}:{offset_days}"

            if dry_run:
                existing = PaymentReminder.objects.filter(
                    installment=installment, offset_days=offset_days
                ).first()
                if existing is not None and existing.status == PaymentReminder.Status.QUEUED:
                    summary["duplicate"] += 1
                else:
                    summary["queued"] += 1
                continue

            reminder, created = PaymentReminder.objects.get_or_create(
                installment=installment,
                offset_days=offset_days,
                defaults={"due_on": installment.due_on, "template_code": template_code},
            )
            if not created and reminder.status == PaymentReminder.Status.QUEUED:
                summary["duplicate"] += 1
                continue

            try:
                message = send_template(
                    template_code,
                    installment.schedule.client.phone,
                    _context(installment, remaining, offset_days),
                    team=installment.schedule.client.team,
                    idempotency_key=key,
                )
            except SmsError as exc:
                # Missing template, no provider, an unusable number: record why
                # and let the next run in this window try again.
                reminder.status = PaymentReminder.Status.SKIPPED
                reminder.reason = str(exc)[:255]
                reminder.template_code = template_code
                reminder.save(update_fields=["status", "reason", "template_code", "updated_at"])
                summary["skipped"] += 1
                continue

            reminder.status = PaymentReminder.Status.QUEUED
            reminder.reason = ""
            reminder.template_code = template_code
            reminder.sms_message = message
            reminder.save(
                update_fields=["status", "reason", "template_code", "sms_message", "updated_at"]
            )
            summary["queued"] += 1

    return summary
