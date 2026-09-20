"""Shared pytest fixtures."""

from unittest.mock import MagicMock

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

User = get_user_model()

PHONE = "+998901234567"
OTHER_PHONE = "+998907654321"
TELEGRAM_ID = 555000111


@pytest.fixture(autouse=True)
def clear_throttle_cache():
    """DRF throttles count requests in the shared cache.

    Without this the per-scope history survives between tests and unrelated
    cases start failing with 429s depending on execution order.
    """
    from django.core.cache import cache

    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def api_client() -> APIClient:
    return APIClient()


@pytest.fixture
def bot(monkeypatch):
    """Replace the Telegram client everywhere it is looked up.

    ``get_bot`` is ``lru_cache``d, so the real cached instance is cleared before
    and after each test — the original function is captured first, since
    ``monkeypatch`` has not yet undone the patch during this fixture's teardown.
    """
    from apps.telegram import client as client_module

    original_get_bot = client_module.get_bot

    fake = MagicMock(name="TelegramBot")
    fake.send_message.return_value = {"message_id": 1}
    fake.get_me.return_value = {"username": "test_login_bot"}

    original_get_bot.cache_clear()
    monkeypatch.setattr(client_module, "get_bot", lambda: fake)
    monkeypatch.setattr("apps.telegram.handlers.get_bot", lambda: fake)
    monkeypatch.setattr("apps.users.services.get_bot", lambda: fake)
    yield fake
    original_get_bot.cache_clear()


@pytest.fixture
def user(db):
    """A phone-only account with no Telegram binding yet."""
    return User.objects.create_user(phone=PHONE, first_name="Test")


@pytest.fixture
def telegram_user(db):
    """An account already bound to a Telegram id (takes the code path)."""
    return User.objects.create_user(
        phone=PHONE,
        first_name="Test",
        telegram_id=TELEGRAM_ID,
        telegram_username="tester",
        is_phone_verified=True,
    )


@pytest.fixture
def auth_client(api_client, user) -> APIClient:
    api_client.force_authenticate(user=user)
    return api_client


def telegram_message(
    text: str = "",
    *,
    chat_id: int = TELEGRAM_ID,
    from_id: int | None = None,
    contact: dict | None = None,
) -> dict:
    """Build a minimal Telegram ``message`` update."""
    message: dict = {
        "message_id": 1,
        "chat": {"id": chat_id, "type": "private"},
        "from": {
            "id": from_id if from_id is not None else chat_id,
            "first_name": "Test",
            "username": "tester",
        },
    }
    if contact is not None:
        message["contact"] = contact
    if text:
        message["text"] = text
    return {"update_id": 1, "message": message}


def contact_payload(phone: str, user_id: int) -> dict:
    return {"phone_number": phone, "first_name": "Test", "user_id": user_id}
