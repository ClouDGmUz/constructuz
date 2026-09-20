"""The Eskiz provider: request shaping, token reuse, and error mapping.

The transport is patched at ``EskizProvider._http``, so these tests assert on
exactly what would have gone on the wire without a network call.
"""

from decimal import Decimal

import pytest
from django.test import override_settings

from apps.sms.providers.base import OutgoingSms, SmsAuthError, SmsRejected
from apps.sms.providers.eskiz import EskizProvider

pytestmark = pytest.mark.django_db


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def scripted(provider, responses, calls=None):
    """Patch the provider's transport with a queue of canned responses."""

    def fake_http(method, url, **kwargs):
        if calls is not None:
            calls.append({"method": method, "url": url, **kwargs})
        return responses.pop(0)

    provider._http = fake_http
    return provider


def test_send_logs_in_then_posts_form_fields():
    provider = EskizProvider()
    calls: list[dict] = []
    scripted(
        provider,
        [
            FakeResponse(200, {"message": "token_generated", "data": {"token": "T1"}}),
            FakeResponse(200, {"id": "abc", "status": "waiting"}),
        ],
        calls,
    )

    result = provider.send("+998901234567", "Hello", callback_url="https://api.test/cb")

    assert result.provider_message_id == "abc"
    assert calls[0]["url"].endswith("/auth/login")
    assert calls[0]["data"] == {"email": "test@example.com", "password": "test-password"}

    sent = calls[1]
    assert sent["url"].endswith("/message/sms/send")
    assert sent["data"]["mobile_phone"] == "998901234567"  # no plus
    assert sent["data"]["message"] == "Hello"
    assert sent["data"]["from"] == "TEST"
    assert sent["data"]["callback_url"] == "https://api.test/cb"
    assert sent["headers"]["Authorization"] == "Bearer T1"


def test_the_token_is_reused_between_sends():
    provider = EskizProvider()
    calls: list[dict] = []
    scripted(
        provider,
        [
            FakeResponse(200, {"data": {"token": "T1"}}),
            FakeResponse(200, {"id": "one", "status": "waiting"}),
            FakeResponse(200, {"id": "two", "status": "waiting"}),
        ],
        calls,
    )

    provider.send("+998901234567", "one")
    provider.send("+998901234567", "two")

    logins = [call for call in calls if call["url"].endswith("/auth/login")]
    assert len(logins) == 1


def test_a_401_is_replayed_behind_a_fresh_login():
    provider = EskizProvider()
    calls: list[dict] = []
    scripted(
        provider,
        [
            FakeResponse(200, {"data": {"token": "T1"}}),
            FakeResponse(401, {"message": "expired"}, text="expired"),
            FakeResponse(200, {"data": {"token": "T2"}}),
            FakeResponse(200, {"id": "retried", "status": "waiting"}),
        ],
        calls,
    )

    result = provider.send("+998901234567", "Hello")

    assert result.provider_message_id == "retried"
    logins = [call for call in calls if call["url"].endswith("/auth/login")]
    assert len(logins) == 2
    assert calls[-1]["headers"]["Authorization"] == "Bearer T2"


def test_a_client_error_is_rejected():
    provider = EskizProvider()
    scripted(
        provider,
        [
            FakeResponse(200, {"data": {"token": "T1"}}),
            FakeResponse(422, {"message": "bad number"}, text="bad number"),
        ],
    )
    with pytest.raises(SmsRejected):
        provider.send("+998901234567", "Hello")


@override_settings(SMS_ESKIZ_EMAIL="", SMS_ESKIZ_PASSWORD="")
def test_missing_credentials_refuse_to_send():
    provider = EskizProvider()
    with pytest.raises(SmsAuthError):
        provider.send("+998901234567", "Hello")


def test_batch_chunks_at_twelve():
    provider = EskizProvider()
    batches: list[dict] = []

    def fake_http(method, url, **kwargs):
        if url.endswith("/auth/login"):
            return FakeResponse(200, {"data": {"token": "T1"}})
        batches.append(kwargs["json"])
        return FakeResponse(
            200,
            {
                "id": f"batch-{len(batches)}",
                "status": ["waiting"] * len(kwargs["json"]["messages"]),
            },
        )

    provider._http = fake_http
    outgoing = [
        OutgoingSms(phone="+998900000000", text="x", reference=str(index)) for index in range(13)
    ]

    results = provider.send_batch(outgoing)

    assert [len(batch["messages"]) for batch in batches] == [12, 1]
    assert len(results) == 13
    first = batches[0]["messages"][0]
    assert first["user_sms_id"] == "0"
    assert first["to"] == 998900000000
    assert first["text"] == "x"


def test_balance_and_status_are_read_back():
    provider = EskizProvider()
    scripted(
        provider,
        [
            FakeResponse(200, {"data": {"token": "T1"}}),
            FakeResponse(200, {"data": {"balance": 12345}}),
            FakeResponse(200, {"data": {"status": "DELIVRD"}}),
        ],
    )

    assert provider.balance() == Decimal("12345")
    assert provider.status("some-id") == "DELIVRD"


def test_status_detail_reads_parts_and_cost():
    provider = EskizProvider()
    scripted(
        provider,
        [
            FakeResponse(200, {"data": {"token": "T1"}}),
            FakeResponse(
                200,
                {"data": {"status": "DELIVRD", "parts_count": "2", "total_price": "300"}},
            ),
        ],
    )

    result = provider.status_detail("some-id")

    assert result.status == "DELIVRD"
    assert result.parts == 2
    assert result.cost == 30000  # 300 so'm in minor units
    assert result.currency == "UZS"
