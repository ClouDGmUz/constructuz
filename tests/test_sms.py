"""The SMS outbox: rendering, queueing, retries, and delivery reports.

The console provider is the default in tests, so nothing here touches a network.
Failure paths swap in a stub provider.
"""

from datetime import timedelta

import pytest
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.sms.models import SmsEvent, SmsMessage, SmsTemplate
from apps.sms.providers.base import (
    SendResult,
    SmsAuthError,
    SmsError,
    SmsRejected,
)
from apps.sms.services import enqueue, send_due
from apps.sms.templating import SmsTemplateError, extract_variables, render_body

pytestmark = pytest.mark.django_db

PHONE = "+998901234567"
Status = SmsMessage.Status


@pytest.fixture
def template():
    return SmsTemplate.objects.create(
        code="payment_due",
        name="Payment due",
        body="Hello {{ name }}, {{ amount }} is due.",
        variables=["name", "amount"],
    )


class StubProvider:
    """A provider that records calls and raises whatever it was told to."""

    code = "stub"
    label = "Stub"

    def __init__(self, *, error: Exception | None = None):
        self.error = error
        self.calls: list[list] = []

    def send_batch(self, messages, *, callback_url=""):
        self.calls.append(list(messages))
        if self.error is not None:
            raise self.error
        return [
            SendResult(provider_message_id=f"stub-{index}", status="waiting")
            for index, _ in enumerate(messages)
        ]

    def send(self, phone, text, *, reference="", callback_url=""):  # pragma: no cover
        raise AssertionError("send_due should batch")

    def status(self, provider_message_id):  # pragma: no cover
        return ""

    def balance(self):  # pragma: no cover
        return None


def use_provider(monkeypatch, provider):
    monkeypatch.setattr("apps.sms.services.get_provider", lambda code: provider)


# --- templating ------------------------------------------------------------


def test_extract_variables_is_distinct_and_sorted():
    assert extract_variables("Hi {{ name }} at {{company}} - {{ name }}") == ["company", "name"]


def test_render_substitutes():
    assert render_body("Hi {{ name }}", {"name": "Aziz"}) == "Hi Aziz"


def test_render_requires_every_value():
    with pytest.raises(SmsTemplateError):
        render_body("Hi {{ name }}", {})


# --- enqueue ---------------------------------------------------------------


def test_enqueue_renders_and_snapshots(template):
    message = enqueue(
        phone=PHONE,
        template="payment_due",
        context={"name": "Aziz", "amount": "1 000 UZS"},
    )
    assert message.status == Status.QUEUED
    assert message.to_phone == PHONE
    assert message.template == template
    assert message.body == "Hello Aziz, 1 000 UZS is due."


def test_editing_a_template_does_not_restate_a_sent_message(template):
    message = enqueue(phone=PHONE, template=template, context={"name": "A", "amount": "1"})
    SmsTemplate.objects.filter(pk=template.pk).update(body="Totally different {{ name }}")
    message.refresh_from_db()
    assert message.body == "Hello A, 1 is due."


def test_enqueue_requires_every_template_value(template):
    with pytest.raises(SmsError):
        enqueue(phone=PHONE, template="payment_due", context={"name": "Aziz"})


def test_enqueue_rejects_a_template_and_a_body_together():
    with pytest.raises(SmsError):
        enqueue(phone=PHONE, template="payment_due", body="hi")


def test_enqueue_rejects_an_unparseable_phone():
    with pytest.raises(SmsError):
        enqueue(phone="not-a-phone", body="hi")


def test_idempotency_key_collapses_a_repeat():
    first = enqueue(phone=PHONE, body="hi", idempotency_key="k1")
    second = enqueue(phone=PHONE, body="different", idempotency_key="k1")
    assert first.pk == second.pk
    assert SmsMessage.objects.count() == 1
    assert second.body == "hi"


# --- sending ---------------------------------------------------------------


def test_send_due_marks_a_message_sent(monkeypatch):
    provider = StubProvider()
    use_provider(monkeypatch, provider)
    message = enqueue(phone=PHONE, body="hi")

    send_due()

    message.refresh_from_db()
    assert message.status == Status.SENT
    assert message.provider_message_id == "stub-0"
    assert message.sent_at is not None
    assert len(provider.calls) == 1


def test_a_failure_backs_off_rather_than_giving_up(monkeypatch):
    use_provider(monkeypatch, StubProvider(error=SmsError("boom")))
    message = enqueue(phone=PHONE, body="hi", max_attempts=3)

    send_due()

    message.refresh_from_db()
    assert message.status == Status.QUEUED
    assert message.attempts == 1
    assert message.next_attempt_at > timezone.now()
    assert "boom" in message.error


def test_exhausted_attempts_fail(monkeypatch):
    use_provider(monkeypatch, StubProvider(error=SmsError("boom")))
    message = enqueue(phone=PHONE, body="hi", max_attempts=1)

    send_due()

    message.refresh_from_db()
    assert message.status == Status.FAILED
    assert message.failed_at is not None


def test_a_rejected_message_is_terminal(monkeypatch):
    use_provider(monkeypatch, StubProvider(error=SmsRejected("bad sender")))
    message = enqueue(phone=PHONE, body="hi", max_attempts=5)

    send_due()

    message.refresh_from_db()
    assert message.status == Status.FAILED
    assert message.attempts == 1


def test_an_auth_error_is_retryable(monkeypatch):
    use_provider(monkeypatch, StubProvider(error=SmsAuthError("no token")))
    message = enqueue(phone=PHONE, body="hi", max_attempts=5)

    send_due()

    message.refresh_from_db()
    assert message.status == Status.QUEUED
    assert message.attempts == 1


def test_a_message_scheduled_for_later_is_left_alone(monkeypatch):
    provider = StubProvider()
    use_provider(monkeypatch, provider)
    message = enqueue(phone=PHONE, body="hi", send_after=timezone.now() + timedelta(hours=1))

    send_due()

    message.refresh_from_db()
    assert message.status == Status.QUEUED
    assert provider.calls == []


def test_the_command_drains_the_outbox(capsys):
    enqueue(phone=PHONE, body="hi")
    call_command("sms_send")
    assert SmsMessage.objects.get().status == Status.SENT
    assert "1/1 message(s) sent." in capsys.readouterr().out


# --- delivery callbacks ----------------------------------------------------


def callback_url(provider: str = "console") -> str:
    return reverse("sms:callback", kwargs={"provider": provider})


def test_delivery_callback_marks_delivered(api_client):
    message = enqueue(phone=PHONE, body="hi", provider="console")
    message.provider_message_id = "req-1"
    message.status = Status.SENT
    message.save(update_fields=["provider_message_id", "status"])

    response = api_client.post(
        callback_url(), {"request_id": "req-1", "status": "DELIVRD"}, format="json"
    )

    assert response.status_code == 200
    message.refresh_from_db()
    assert message.provider_status == "DELIVRD"
    assert message.delivered_at is not None
    assert SmsEvent.objects.count() == 1


def test_delivery_callback_matches_a_batch_by_user_sms_id(api_client):
    message = enqueue(phone=PHONE, body="hi", provider="console")
    response = api_client.post(
        callback_url(), {"user_sms_id": str(message.pk), "status": "DELIVRD"}, format="json"
    )
    assert response.status_code == 200
    message.refresh_from_db()
    assert message.provider_status == "DELIVRD"


def test_a_redelivered_callback_is_a_no_op(api_client):
    payload = {"request_id": "req-1", "status": "DELIVRD", "status_date": "2026-01-01 00:00:00"}
    api_client.post(callback_url(), payload, format="json")
    api_client.post(callback_url(), payload, format="json")
    assert SmsEvent.objects.count() == 1


def test_unknown_provider_is_a_404(api_client):
    assert api_client.post(callback_url("nope"), {}, format="json").status_code == 404


@override_settings(SMS_CALLBACK_SECRET="s3cret")
def test_callback_secret_is_required_when_set(api_client):
    assert api_client.post(callback_url(), {}, format="json").status_code == 401
    assert api_client.post(f"{callback_url()}?secret=s3cret", {}, format="json").status_code == 200
