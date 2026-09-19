"""End-to-end coverage of the Telegram phone-login handshake."""

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from apps.telegram.handlers import handle_update
from apps.users.models import PhoneLoginSession
from conftest import OTHER_PHONE, PHONE, TELEGRAM_ID, contact_payload, telegram_message

User = get_user_model()
pytestmark = pytest.mark.django_db


def start(api_client, phone=PHONE):
    return api_client.post(reverse("users:phone-start"), {"phone": phone})


def poll(api_client, session_id):
    return api_client.post(reverse("users:phone-poll"), {"session_id": str(session_id)})


# --- link mode: first-time login -------------------------------------------


def test_start_returns_deep_link_for_unknown_phone(api_client, bot):
    response = start(api_client)
    assert response.status_code == 200, response.data
    body = response.data
    assert body["mode"] == "link"
    assert body["bot_username"] == "test_login_bot"
    session = PhoneLoginSession.objects.get(pk=body["session_id"])
    assert body["deep_link"] == f"https://t.me/test_login_bot?start={session.nonce}"
    assert body["qr_svg"].startswith("data:image/svg+xml;base64,")


def test_start_normalises_phone_to_e164(api_client, bot):
    response = start(api_client, phone="998 90 123 45 67")
    assert response.status_code == 200
    assert PhoneLoginSession.objects.get(pk=response.data["session_id"]).phone == PHONE


def test_start_rejects_invalid_phone(api_client, bot):
    response = start(api_client, phone="12345")
    assert response.status_code == 400
    assert "phone" in response.data["error"]["details"]


def test_full_link_flow_authenticates_a_provisioned_account(api_client, bot, user):
    session_id = start(api_client).data["session_id"]
    session = PhoneLoginSession.objects.get(pk=session_id)

    handle_update(telegram_message(f"/start {session.nonce}"))
    assert poll(api_client, session_id).data["status"] == "pending"

    handle_update(telegram_message(contact=contact_payload(PHONE, TELEGRAM_ID)))

    response = poll(api_client, session_id)
    assert response.status_code == 200, response.data
    assert response.data["status"] == "confirmed"
    assert response.data["access"] and response.data["refresh"]
    assert response.data["user"]["phone"] == PHONE

    user.refresh_from_db()
    assert user.telegram_id == TELEGRAM_ID
    assert user.is_phone_verified
    assert not user.has_usable_password()


def test_issued_tokens_authenticate_subsequent_requests(api_client, bot, user):
    session_id = start(api_client).data["session_id"]
    session = PhoneLoginSession.objects.get(pk=session_id)
    handle_update(telegram_message(f"/start {session.nonce}"))
    handle_update(telegram_message(contact=contact_payload(PHONE, TELEGRAM_ID)))

    access = poll(api_client, session_id).data["access"]
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
    me = api_client.get(reverse("users:me"))
    assert me.status_code == 200
    assert me.data["phone"] == PHONE


def test_session_tokens_are_single_use(api_client, bot, user):
    session_id = start(api_client).data["session_id"]
    session = PhoneLoginSession.objects.get(pk=session_id)
    handle_update(telegram_message(f"/start {session.nonce}"))
    handle_update(telegram_message(contact=contact_payload(PHONE, TELEGRAM_ID)))

    assert poll(api_client, session_id).data["status"] == "confirmed"
    replay = poll(api_client, session_id)
    assert replay.status_code == 410
    assert replay.data["error"]["code"] == "already_used"


# --- link mode: attack cases -----------------------------------------------


def test_forwarded_third_party_contact_is_rejected(api_client, bot):
    """A contact card whose user_id is not the sender must never confirm."""
    session_id = start(api_client).data["session_id"]
    session = PhoneLoginSession.objects.get(pk=session_id)
    handle_update(telegram_message(f"/start {session.nonce}"))

    # Sender 999 forwards the contact card belonging to Telegram user 555000111.
    handle_update(
        telegram_message(contact=contact_payload(PHONE, TELEGRAM_ID), chat_id=TELEGRAM_ID,
                         from_id=999)
    )

    assert poll(api_client, session_id).data["status"] == "pending"
    assert not User.objects.filter(phone=PHONE).exists()


def test_contact_for_a_different_phone_fails_the_session(api_client, bot):
    session_id = start(api_client).data["session_id"]
    session = PhoneLoginSession.objects.get(pk=session_id)
    handle_update(telegram_message(f"/start {session.nonce}"))

    handle_update(telegram_message(contact=contact_payload(OTHER_PHONE, TELEGRAM_ID)))

    assert poll(api_client, session_id).data["status"] == "failed"
    assert not User.objects.filter(phone=OTHER_PHONE).exists()


def test_contact_without_a_started_session_is_ignored(api_client, bot):
    handle_update(telegram_message(contact=contact_payload(PHONE, TELEGRAM_ID)))
    assert not User.objects.filter(phone=PHONE).exists()


def test_unknown_start_nonce_is_ignored(api_client, bot):
    handle_update(telegram_message("/start not-a-real-nonce"))
    assert PhoneLoginSession.objects.count() == 0
    bot.send_message.assert_called_once()


def test_expired_session_cannot_be_confirmed(api_client, bot, settings):
    settings.PHONE_LOGIN_LINK_TTL = -1
    session_id = start(api_client).data["session_id"]
    session = PhoneLoginSession.objects.get(pk=session_id)

    handle_update(telegram_message(f"/start {session.nonce}"))
    handle_update(telegram_message(contact=contact_payload(PHONE, TELEGRAM_ID)))

    assert poll(api_client, session_id).data["status"] == "expired"
    assert not User.objects.filter(phone=PHONE).exists()


def test_poll_rejects_unknown_session(api_client):
    response = poll(api_client, "00000000-0000-4000-8000-000000000000")
    assert response.status_code == 404


# --- code mode: returning user ---------------------------------------------


def test_bound_phone_receives_a_code(api_client, bot, telegram_user):
    response = start(api_client)
    assert response.status_code == 200, response.data
    assert response.data["mode"] == "code"
    assert "deep_link" not in response.data
    bot.send_message.assert_called_once()
    assert bot.send_message.call_args.args[0] == TELEGRAM_ID


def test_correct_code_returns_tokens(api_client, bot, telegram_user):
    session_id = start(api_client).data["session_id"]
    code = _sent_code(bot)

    response = api_client.post(
        reverse("users:phone-verify"), {"session_id": str(session_id), "code": code}
    )
    assert response.status_code == 200, response.data
    assert response.data["user"]["phone"] == PHONE
    assert response.data["access"]


def test_wrong_code_is_rejected_and_counted(api_client, bot, telegram_user):
    session_id = start(api_client).data["session_id"]
    response = api_client.post(
        reverse("users:phone-verify"), {"session_id": str(session_id), "code": "000000"}
    )
    assert response.status_code == 400
    assert response.data["error"]["code"] == "invalid_code"
    assert PhoneLoginSession.objects.get(pk=session_id).attempts == 1


def test_code_locks_out_after_max_attempts(api_client, bot, telegram_user, settings):
    session_id = start(api_client).data["session_id"]
    code = _sent_code(bot)

    for _ in range(settings.PHONE_LOGIN_MAX_ATTEMPTS):
        api_client.post(
            reverse("users:phone-verify"), {"session_id": str(session_id), "code": "000000"}
        )

    assert PhoneLoginSession.objects.get(pk=session_id).status == PhoneLoginSession.Status.FAILED
    late = api_client.post(
        reverse("users:phone-verify"), {"session_id": str(session_id), "code": code}
    )
    assert late.status_code == 410


def test_unreachable_bot_reports_service_error(api_client, bot, telegram_user):
    from apps.telegram.client import TelegramError

    bot.send_message.side_effect = TelegramError("chat not found")
    response = start(api_client)
    assert response.status_code == 503
    assert response.data["error"]["code"] == "telegram_unreachable"


# --- rate limiting ----------------------------------------------------------


def test_repeated_starts_are_rate_limited(api_client, bot, settings):
    for _ in range(settings.PHONE_LOGIN_RATE_MAX):
        assert start(api_client).status_code == 200
    assert start(api_client).status_code == 429


def test_starting_again_invalidates_the_previous_session(api_client, bot):
    first = start(api_client).data["session_id"]
    start(api_client)
    assert PhoneLoginSession.objects.get(pk=first).status == PhoneLoginSession.Status.FAILED


def _sent_code(bot) -> str:
    """Pull the six-digit code out of the message the bot was asked to send."""
    import re

    text = bot.send_message.call_args.args[1]
    match = re.search(r"<b>(\d{6})</b>", text)
    assert match, f"no code in bot message: {text}"
    return match.group(1)
