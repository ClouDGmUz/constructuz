"""Webhook authentication and dispatch."""

import pytest
from django.urls import reverse

from apps.users.models import PhoneLoginSession
from conftest import PHONE, TELEGRAM_ID, contact_payload, telegram_message

pytestmark = pytest.mark.django_db

SECRET = "test-webhook-secret"


def webhook_url(secret: str = SECRET) -> str:
    return reverse("telegram:webhook", kwargs={"secret": secret})


def post(api_client, payload, *, secret=SECRET, header=SECRET):
    kwargs = {}
    if header is not None:
        kwargs["HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN"] = header
    return api_client.post(webhook_url(secret), payload, format="json", **kwargs)


def test_wrong_url_secret_is_forbidden(api_client, bot):
    assert post(api_client, telegram_message("/start"), secret="nope").status_code == 403


def test_missing_header_is_forbidden(api_client, bot):
    assert post(api_client, telegram_message("/start"), header=None).status_code == 403


def test_wrong_header_is_forbidden(api_client, bot):
    assert post(api_client, telegram_message("/start"), header="nope").status_code == 403


def test_header_optional_when_disabled(api_client, bot, settings):
    settings.TELEGRAM_REQUIRE_SECRET_HEADER = False
    assert post(api_client, telegram_message("/start"), header=None).status_code == 200


def test_unconfigured_secret_refuses_everything(api_client, bot, settings):
    """An unset secret must fail closed, not accept every caller."""
    settings.TELEGRAM_WEBHOOK_SECRET = ""
    assert post(api_client, telegram_message("/start"), header="").status_code == 403
    assert post(api_client, telegram_message("/start"), secret="anything").status_code == 403


def test_valid_update_is_dispatched(api_client, bot):
    response = post(api_client, telegram_message("/start"))
    assert response.status_code == 200
    assert response.data == {"ok": True}
    bot.send_message.assert_called_once()


def test_webhook_completes_a_login(api_client, bot, user):
    started = api_client.post(reverse("users:phone-start"), {"phone": PHONE}).data
    session = PhoneLoginSession.objects.get(pk=started["session_id"])

    post(api_client, telegram_message(f"/start {session.nonce}"))
    post(api_client, telegram_message(contact=contact_payload(PHONE, TELEGRAM_ID)))

    polled = api_client.post(reverse("users:phone-poll"), {"session_id": started["session_id"]})
    assert polled.data["status"] == "confirmed"


def test_an_unknown_number_is_refused_with_a_reason_the_app_can_act_on(api_client, bot):
    """A proved-but-unknown number is a dead end the app turns into an
    application, so the poll has to say why it failed."""
    unknown = "+998901119988"
    started = api_client.post(reverse("users:phone-start"), {"phone": unknown}).data
    session = PhoneLoginSession.objects.get(pk=started["session_id"])

    post(api_client, telegram_message(f"/start {session.nonce}"))
    post(api_client, telegram_message(contact=contact_payload(unknown, TELEGRAM_ID)))

    polled = api_client.post(reverse("users:phone-poll"), {"session_id": started["session_id"]})
    assert polled.data["status"] == "failed"
    assert polled.data["reason"] == "not_provisioned"

    session.refresh_from_db()
    assert session.can_apply is True


def test_malformed_update_still_returns_200(api_client, bot):
    """Telegram redelivers non-2xx updates forever, so errors must be swallowed."""
    assert post(api_client, {"update_id": 1}).status_code == 200
    assert post(api_client, {"update_id": 2, "message": "not-a-dict"}).status_code == 200


def test_handler_error_does_not_leak_a_500(api_client, bot):
    from apps.telegram.client import TelegramError

    bot.send_message.side_effect = TelegramError("blocked by user")
    assert post(api_client, telegram_message("/start")).status_code == 200
