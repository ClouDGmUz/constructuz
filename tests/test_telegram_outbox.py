"""Per-team Telegram bots: connect one, send through it, read the log."""

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.urls import reverse

from apps.teams.roles import Role
from apps.teams.services import add_member_by_phone, create_team
from apps.telegram.client import TelegramError
from apps.telegram.models import TelegramBotConfig, TelegramMessage
from apps.telegram.outbox import TelegramOutboxError, enqueue, send_due, verify

User = get_user_model()
pytestmark = pytest.mark.django_db

LEADER_PHONE = "+998901112233"
MEMBER_PHONE = "+998902223344"


class FakeBot:
    """Stands in for TelegramBot. Class-level knobs, reset per test."""

    fail = False
    username = "team_bot"
    calls: list[tuple] = []

    def __init__(self, token, timeout=10.0):
        self.token = token

    def get_me(self):
        if self.fail:
            raise TelegramError("getMe rejected")
        return {"username": self.username}

    def send_message(self, chat_id, text, **kwargs):
        FakeBot.calls.append((chat_id, text))
        if self.fail:
            raise TelegramError("send refused")
        return {"message_id": 42}


@pytest.fixture(autouse=True)
def reset_fake():
    FakeBot.fail = False
    FakeBot.username = "team_bot"
    FakeBot.calls = []
    yield


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr("apps.telegram.outbox.TelegramBot", FakeBot)
    return FakeBot


@pytest.fixture
def leader(db):
    return User.objects.create_user(phone=LEADER_PHONE, first_name="Lead")


@pytest.fixture
def member(db):
    return User.objects.create_user(phone=MEMBER_PHONE, first_name="Mem", telegram_id=555000111)


@pytest.fixture
def team(leader, member):
    team = create_team(name="Brigade 7", created_by=leader)
    add_member_by_phone(team=team, phone=member.phone, role=Role.MEMBER, actor=leader)
    return team


@pytest.fixture
def bot(team):
    config = TelegramBotConfig.objects.create(team=team, is_enabled=True)
    config.set_token("123456:secret")
    config.save()
    return config


@pytest.fixture
def leader_client(api_client, leader):
    api_client.force_authenticate(user=leader)
    return api_client


# --- the outbox -------------------------------------------------------------


def test_enqueue_and_send_to_a_member(team, member, bot, patched):
    message = enqueue(team=team, body="Hello", user=member)
    assert message.status == TelegramMessage.Status.QUEUED
    assert message.chat_id == 555000111

    send_due()

    message.refresh_from_db()
    assert message.status == TelegramMessage.Status.SENT
    assert message.provider_message_id == 42
    assert FakeBot.calls == [(555000111, "Hello")]


def test_enqueue_to_a_raw_chat_id(team, bot, patched):
    message = enqueue(team=team, body="Hi", chat_id=-100200300)
    send_due()
    message.refresh_from_db()
    assert message.status == TelegramMessage.Status.SENT
    assert FakeBot.calls[0][0] == -100200300


def test_a_team_without_a_bot_fails_closed(team, db):
    with pytest.raises(TelegramOutboxError):
        enqueue(team=team, body="Hello", chat_id=1)
    assert TelegramMessage.objects.count() == 0


def test_a_member_without_telegram_fails_with_a_reason(team, bot, patched):
    no_tg = User.objects.create_user(phone="+998903334455")
    add_member_by_phone(team=team, phone=no_tg.phone, role=Role.MEMBER, actor=team.leader)
    message = enqueue(team=team, body="Hello", user=no_tg)

    send_due()

    message.refresh_from_db()
    assert message.status == TelegramMessage.Status.FAILED
    assert "no Telegram chat" in message.error


def test_a_failure_backs_off_then_gives_up(team, bot, patched):
    patched.fail = True
    message = enqueue(team=team, body="Hello", chat_id=1, max_attempts=2)

    send_due()
    message.refresh_from_db()
    assert message.status == TelegramMessage.Status.QUEUED
    assert message.attempts == 1

    message.next_attempt_at = message.next_attempt_at.replace(year=2020)
    message.save(update_fields=["next_attempt_at"])
    send_due()

    message.refresh_from_db()
    assert message.status == TelegramMessage.Status.FAILED


def test_idempotency_key_collapses_a_repeat(team, bot):
    first = enqueue(team=team, body="Hello", chat_id=1, idempotency_key="k1")
    second = enqueue(team=team, body="Different", chat_id=1, idempotency_key="k1")
    assert first.pk == second.pk
    assert TelegramMessage.objects.count() == 1


def test_verify_records_the_bot_username(team, bot, patched):
    assert verify(bot) is not None
    bot.refresh_from_db()
    assert bot.status == TelegramBotConfig.Status.CONNECTED
    assert bot.bot_username == "team_bot"


def test_the_command_drains_the_outbox(team, bot, patched):
    enqueue(team=team, body="Hello", chat_id=1)
    call_command("tg_send")
    assert TelegramMessage.objects.get().status == TelegramMessage.Status.SENT


# --- the API ----------------------------------------------------------------


def team_url(team, name: str) -> str:
    return reverse(f"telegram-team:{name}", kwargs={"team_pk": team.pk})


def test_settings_show_no_bot_by_default(leader_client, team):
    body = leader_client.get(team_url(team, "settings")).json()
    assert body["connected"] is False
    assert body["has_token"] is False


def test_install_checks_the_token_with_getme(leader_client, team, patched):
    response = leader_client.post(team_url(team, "install"), {"token": "123:abc"}, format="json")
    assert response.status_code == 200
    body = response.json()
    assert body["bot_username"] == "team_bot"
    assert body["status"] == TelegramBotConfig.Status.CONNECTED
    assert "token" not in body and "credentials" not in body


def test_a_member_cannot_read_settings(api_client, team, member):
    api_client.force_authenticate(user=member)
    assert api_client.get(team_url(team, "settings")).status_code == 403


def test_send_queues_and_the_log_lists_it(leader_client, team, member, bot):
    response = leader_client.post(
        team_url(team, "send"),
        {"body": "Hello", "user": str(member.pk)},
        format="json",
    )
    assert response.status_code == 201
    assert TelegramMessage.objects.count() == 1

    listed = leader_client.get(team_url(team, "message-list")).json()
    assert listed["count"] == 1

    summary = leader_client.get(team_url(team, "summary")).json()
    assert summary["total"] == 1
    assert summary["queued"] == 1


def test_send_to_a_non_member_is_refused(leader_client, team, bot):
    stranger = User.objects.create_user(phone="+998909998877")
    response = leader_client.post(
        team_url(team, "send"),
        {"body": "Hello", "user": str(stranger.pk)},
        format="json",
    )
    assert response.status_code == 400
    assert TelegramMessage.objects.count() == 0
