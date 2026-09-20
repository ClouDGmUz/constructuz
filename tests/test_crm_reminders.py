"""Payment reminders: the right instalments, once each, into the outbox."""

from datetime import date, timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command

from apps.billing.money import format_minor
from apps.crm.models import Client, LedgerEntry, PaymentReminder, PaymentSchedule, ScheduledPayment
from apps.crm.reminders import run_payment_reminders
from apps.sms.models import SmsMessage, SmsProviderConfig, SmsTemplate
from apps.teams.services import create_team

User = get_user_model()
pytestmark = pytest.mark.django_db

TODAY = date(2026, 3, 10)
LEADER_PHONE = "+998901112233"
CLIENT_PHONE = "+998901234567"


@pytest.fixture
def leader(db):
    return User.objects.create_user(phone=LEADER_PHONE, first_name="Lead")


@pytest.fixture
def team(leader):
    return create_team(name="Brigade 7", created_by=leader)


@pytest.fixture
def client(team):
    return Client.objects.create(team=team, name="Nurafshon Qurilish", phone=CLIENT_PHONE)


@pytest.fixture
def provider(team):
    config = SmsProviderConfig.objects.create(
        team=team, provider="eskiz", is_enabled=True, is_default=True
    )
    config.set_credentials({"email": "acct@example.uz", "password": "x", "sender": "4546"})
    config.save()
    return config


@pytest.fixture
def templates(db):
    call_command("crm_seed_reminder_templates")


def make_installment(*, client, leader, due_on, amount=1_000_000) -> ScheduledPayment:
    schedule = PaymentSchedule.objects.create(
        client=client,
        created_by=leader,
        starts_on=due_on - timedelta(days=30),
        ends_on=due_on + timedelta(days=30),
        currency="UZS",
    )
    return ScheduledPayment.objects.create(schedule=schedule, due_on=due_on, amount=amount)


def pay(installment, amount):
    """A payment against one instalment, in the ledger's sign convention."""
    return LedgerEntry.objects.create(
        client=installment.schedule.client,
        currency=installment.currency,
        kind="payment",
        amount=-amount,
        occurred_on=TODAY,
        installment=installment,
    )


# --- the ladder ------------------------------------------------------------


def test_seven_days_before_is_queued(client, leader, provider, templates):
    installment = make_installment(client=client, leader=leader, due_on=TODAY + timedelta(days=7))

    summary = run_payment_reminders(today=TODAY)

    assert summary["queued"] == 1
    reminder = PaymentReminder.objects.get()
    assert reminder.installment == installment
    assert reminder.offset_days == -7
    assert reminder.status == PaymentReminder.Status.QUEUED
    message = SmsMessage.objects.get()
    assert message.to_phone == CLIENT_PHONE
    assert "Nurafshon" in message.body


def test_due_day_and_overdue_offsets(client, leader, provider, templates):
    on_due = make_installment(client=client, leader=leader, due_on=TODAY)
    overdue = make_installment(client=client, leader=leader, due_on=TODAY - timedelta(days=3))

    run_payment_reminders(today=TODAY)

    assert PaymentReminder.objects.get(installment=on_due).offset_days == 0
    assert PaymentReminder.objects.get(installment=overdue).offset_days == 3
    assert SmsMessage.objects.count() == 2


def test_five_days_before_is_queued(client, leader, provider, templates):
    make_installment(client=client, leader=leader, due_on=TODAY + timedelta(days=5))
    run_payment_reminders(today=TODAY)
    assert PaymentReminder.objects.get().offset_days == -5


# --- idempotency -----------------------------------------------------------


def test_running_twice_sends_once(client, leader, provider, templates):
    make_installment(client=client, leader=leader, due_on=TODAY + timedelta(days=7))

    first = run_payment_reminders(today=TODAY)
    second = run_payment_reminders(today=TODAY)

    assert first["queued"] == 1
    assert second["queued"] == 0
    assert second["duplicate"] == 1
    assert SmsMessage.objects.count() == 1
    assert PaymentReminder.objects.count() == 1


def test_a_partially_paid_instalment_reminds_the_remainder(client, leader, provider, templates):
    installment = make_installment(
        client=client, leader=leader, due_on=TODAY + timedelta(days=7), amount=1_000_000
    )
    pay(installment, 400_000)

    run_payment_reminders(today=TODAY)

    message = SmsMessage.objects.get()
    assert message.context["amount"] == format_minor(600_000, "UZS")


# --- who is left alone -----------------------------------------------------


def test_a_settled_instalment_is_silent(client, leader, provider, templates):
    installment = make_installment(client=client, leader=leader, due_on=TODAY)
    pay(installment, 1_000_000)

    summary = run_payment_reminders(today=TODAY)

    assert summary["settled"] == 1
    assert SmsMessage.objects.count() == 0
    assert PaymentReminder.objects.count() == 0


def test_a_cancelled_schedule_is_silent(client, leader, provider, templates):
    installment = make_installment(client=client, leader=leader, due_on=TODAY)
    PaymentSchedule.objects.filter(pk=installment.schedule_id).update(
        cancelled_at="2026-03-01T00:00:00Z"
    )

    run_payment_reminders(today=TODAY)
    assert SmsMessage.objects.count() == 0


def test_a_client_without_a_phone_is_silent(client, leader, provider, templates):
    client.phone = ""
    client.save(update_fields=["phone"])
    make_installment(client=client, leader=leader, due_on=TODAY)

    run_payment_reminders(today=TODAY)
    assert SmsMessage.objects.count() == 0


def test_a_team_without_a_provider_is_silent(client, leader, templates):
    make_installment(client=client, leader=leader, due_on=TODAY)

    run_payment_reminders(today=TODAY)
    assert SmsMessage.objects.count() == 0
    assert PaymentReminder.objects.count() == 0


# --- templates -------------------------------------------------------------


def test_a_missing_template_is_skipped_then_retried(client, leader, provider):
    make_installment(client=client, leader=leader, due_on=TODAY)

    run_payment_reminders(today=TODAY)
    reminder = PaymentReminder.objects.get()
    assert reminder.status == PaymentReminder.Status.SKIPPED
    assert "payment_due_today" in reminder.reason
    assert SmsMessage.objects.count() == 0

    call_command("crm_seed_reminder_templates")
    run_payment_reminders(today=TODAY)

    reminder.refresh_from_db()
    assert reminder.status == PaymentReminder.Status.QUEUED
    assert reminder.reason == ""
    assert SmsMessage.objects.count() == 1


def test_seeding_twice_creates_nothing_new(db):
    call_command("crm_seed_reminder_templates")
    assert SmsTemplate.objects.count() == 3
    call_command("crm_seed_reminder_templates")
    assert SmsTemplate.objects.count() == 3


# --- dry run and command ----------------------------------------------------


def test_dry_run_writes_nothing(client, leader, provider, templates):
    make_installment(client=client, leader=leader, due_on=TODAY + timedelta(days=7))

    summary = run_payment_reminders(today=TODAY, dry_run=True)

    assert summary["queued"] == 1
    assert SmsMessage.objects.count() == 0
    assert PaymentReminder.objects.count() == 0


def test_the_command_reports_and_is_safe_to_repeat(client, leader, provider, templates, capsys):
    make_installment(client=client, leader=leader, due_on=TODAY + timedelta(days=7))

    call_command("crm_payment_reminders", "--date", TODAY.isoformat())
    call_command("crm_payment_reminders", "--date", TODAY.isoformat())

    assert SmsMessage.objects.count() == 1
    assert "1 queued" in capsys.readouterr().out
