"""Payment reminders: turning a due date into a text message.

The worker never talks to a gateway. For each reminder offset that falls today
it finds the instalments due that day, records a
:class:`~apps.crm.models.PaymentReminder` decision and enqueues an SMS. The
``sms_send`` worker does the sending, so a slow provider or an outage is a
queue-depth problem here rather than a slow command.

A team's own policy (offsets, on/off, message wording) comes from
:class:`~apps.crm.models.ReminderSettings` when it has one, and the deployment
defaults otherwise. Everything is idempotent twice over: ``(installment,
offset_days)`` is unique, and the outbox message carries a matching
``idempotency_key``.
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
from apps.sms.services import enqueue, send_template
from apps.sms.templating import SmsTemplateError, render_body

from .models import (
    LedgerEntryKind,
    PaymentReminder,
    ReminderSettings,
    ScheduledPayment,
)
from .services import CrmError

logger = logging.getLogger(__name__)


# --- the ladder -------------------------------------------------------------


def global_ladder() -> list[tuple[int, str]]:
    """The deployment ladder as ``(days from due, slot)``."""
    ladder: list[tuple[int, str]] = [
        (-int(days), "before") for days in settings.CRM_REMINDER_BEFORE_OFFSETS if int(days) > 0
    ]
    if settings.CRM_REMINDER_ON_DUE:
        ladder.append((0, "due"))
    ladder += [
        (int(days), "overdue") for days in settings.CRM_REMINDER_OVERDUE_OFFSETS if int(days) > 0
    ]
    return ladder


def team_ladder(team) -> list[tuple[int, str]]:
    """The ladder this team actually runs: its own, or the deployment's."""
    row = getattr(team, "reminder_settings", None)
    if row is None:
        return global_ladder()
    if not row.is_enabled:
        return []
    ladder: list[tuple[int, str]] = [
        (-int(days), "before") for days in (row.before_offsets or []) if int(days) > 0
    ]
    if row.on_due:
        ladder.append((0, "due"))
    ladder += [(int(days), "overdue") for days in (row.overdue_offsets or []) if int(days) > 0]
    return ladder


def _all_offsets() -> list[int]:
    """Every offset any team could use, so the scan is one query per offset."""
    offsets = {offset for offset, _ in global_ladder()}
    for row in ReminderSettings.objects.filter(is_enabled=True):
        offsets |= {-int(d) for d in (row.before_offsets or []) if int(d) > 0}
        if row.on_due:
            offsets.add(0)
        offsets |= {int(d) for d in (row.overdue_offsets or []) if int(d) > 0}
    return sorted(offsets)


# --- finding who to remind --------------------------------------------------


def _candidates(due_on: date):
    """Instalments due on ``due_on`` that could be reminded, with what is paid."""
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
        .select_related("schedule", "schedule__client", "schedule__client__team__reminder_settings")
        .annotate(paid=paid)
        .distinct()
    )


def _remaining(installment) -> int:
    paid = (
        installment.entries.exclude(kind=LedgerEntryKind.CHARGE).aggregate(total=Sum("amount"))[
            "total"
        ]
        or 0
    )
    return installment.amount + paid


def _context(installment, remaining: int, offset_days: int) -> dict:
    return {
        "client_name": installment.schedule.client.name,
        "amount": format_minor(remaining, installment.currency),
        "due_date": installment.due_on.strftime("%d.%m.%Y"),
        "days_left": str(-offset_days),
        "days_overdue": str(offset_days),
    }


def _enqueue_reminder(*, installment, remaining, offset_days, slot, team, key, created_by=None):
    """Queue one reminder, using the team's own body when it set one."""
    client = installment.schedule.client
    context = _context(installment, remaining, offset_days)
    row = getattr(team, "reminder_settings", None)
    body = row.body_for(slot) if row is not None else ""
    if body.strip():
        try:
            text = render_body(body, context)
        except SmsTemplateError as exc:
            raise SmsError(str(exc)) from exc
        return enqueue(
            phone=client.phone,
            body=text,
            context=context,
            team=team,
            idempotency_key=key,
            created_by=created_by,
        )
    return send_template(
        settings.CRM_REMINDER_TEMPLATES[slot],
        client.phone,
        context,
        team=team,
        idempotency_key=key,
        created_by=created_by,
    )


# --- the worker -------------------------------------------------------------


def run_payment_reminders(*, today: date | None = None, dry_run: bool = False) -> dict:
    """Queue every reminder that falls today, and report what happened."""
    today = today or timezone.localdate()
    summary = {"queued": 0, "skipped": 0, "settled": 0, "duplicate": 0}

    for offset_days in _all_offsets():
        due_on = today - timedelta(days=offset_days)
        for installment in _candidates(due_on):
            team = installment.schedule.client.team
            slot = next((name for offset, name in team_ladder(team) if offset == offset_days), None)
            if slot is None:
                continue  # this team does not use this offset

            remaining = installment.amount + (installment.paid or 0)
            if remaining <= 0:
                summary["settled"] += 1
                continue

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
                defaults={
                    "due_on": installment.due_on,
                    "template_code": settings.CRM_REMINDER_TEMPLATES[slot],
                },
            )
            if not created and reminder.status == PaymentReminder.Status.QUEUED:
                summary["duplicate"] += 1
                continue

            try:
                message = _enqueue_reminder(
                    installment=installment,
                    remaining=remaining,
                    offset_days=offset_days,
                    slot=slot,
                    team=team,
                    key=f"crm-reminder:{installment.pk}:{offset_days}",
                )
            except SmsError as exc:
                # Missing template, no provider, an unusable number: record why
                # and let the next run in this window try again.
                reminder.status = PaymentReminder.Status.SKIPPED
                reminder.reason = str(exc)[:255]
                reminder.template_code = settings.CRM_REMINDER_TEMPLATES[slot]
                reminder.save(update_fields=["status", "reason", "template_code", "updated_at"])
                summary["skipped"] += 1
                continue

            reminder.status = PaymentReminder.Status.QUEUED
            reminder.reason = ""
            reminder.template_code = settings.CRM_REMINDER_TEMPLATES[slot]
            reminder.sms_message = message
            reminder.save(
                update_fields=["status", "reason", "template_code", "sms_message", "updated_at"]
            )
            summary["queued"] += 1

    return summary


# --- manual send ------------------------------------------------------------


def send_manual_reminder(*, installment, actor=None) -> PaymentReminder:
    """Queue a reminder for one instalment now, outside the ladder.

    Raises :class:`CrmError` when there is nothing to send, so the API can say
    why. Unlike the ladder this is not de-duplicated: a leader pressing the
    button twice means it, and every press is a separate row in the log.
    """
    client = installment.schedule.client
    if installment.is_cancelled or installment.schedule.is_cancelled:
        raise CrmError("This payment plan is cancelled.", code="cancelled")
    if not client.phone:
        raise CrmError("This client has no phone number.", code="no_phone")

    remaining = _remaining(installment)
    if remaining <= 0:
        raise CrmError("This instalment is already settled.", code="settled")

    today = timezone.localdate()
    offset_days = (today - installment.due_on).days
    slot = "before" if offset_days < 0 else "due" if offset_days == 0 else "overdue"
    team = client.team

    reminder = PaymentReminder.objects.create(
        installment=installment,
        offset_days=None,
        is_manual=True,
        due_on=installment.due_on,
        template_code=settings.CRM_REMINDER_TEMPLATES[slot],
        status=PaymentReminder.Status.QUEUED,
    )
    try:
        message = _enqueue_reminder(
            installment=installment,
            remaining=remaining,
            offset_days=offset_days,
            slot=slot,
            team=team,
            key="",  # manual sends are deliberate and repeatable
            created_by=actor,
        )
    except SmsError as exc:
        reminder.status = PaymentReminder.Status.SKIPPED
        reminder.reason = str(exc)[:255]
        reminder.save(update_fields=["status", "reason", "updated_at"])
        raise CrmError(str(exc), code="reminder_failed") from exc

    reminder.sms_message = message
    reminder.save(update_fields=["sms_message", "updated_at"])
    return reminder
