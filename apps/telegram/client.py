"""Thin synchronous Telegram Bot API client.

Only the handful of methods this project needs. Network failures raise
:class:`TelegramError`; callers decide whether that is fatal.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Any

import httpx
from django.conf import settings

logger = logging.getLogger(__name__)

API_ROOT = "https://api.telegram.org"


class TelegramError(RuntimeError):
    """A Bot API call failed, either in transport or with ``ok: false``."""


class TelegramBot:
    def __init__(self, token: str, timeout: float = 10.0):
        if not token:
            raise TelegramError(
                "TELEGRAM_BOT_TOKEN is not configured. Get one from @BotFather."
            )
        self._token = token
        self._timeout = timeout

    @property
    def _base(self) -> str:
        return f"{API_ROOT}/bot{self._token}"

    def call(self, method: str, **payload: Any) -> Any:
        url = f"{self._base}/{method}"
        try:
            response = httpx.post(url, json=payload, timeout=self._timeout)
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise TelegramError(f"{method} failed: {exc}") from exc

        if not body.get("ok"):
            raise TelegramError(f"{method} rejected: {body.get('description', body)}")
        return body.get("result")

    # --- methods used by the login flow ------------------------------------

    def get_me(self) -> dict:
        return self.call("getMe")

    def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict | None = None,
        parse_mode: str | None = "HTML",
    ) -> dict:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode:
            payload["parse_mode"] = parse_mode
        return self.call("sendMessage", **payload)

    def set_webhook(self, url: str, secret_token: str, drop_pending: bool = True) -> Any:
        return self.call(
            "setWebhook",
            url=url,
            secret_token=secret_token,
            drop_pending_updates=drop_pending,
            allowed_updates=["message"],
        )

    def delete_webhook(self, drop_pending: bool = False) -> Any:
        return self.call("deleteWebhook", drop_pending_updates=drop_pending)

    def get_webhook_info(self) -> dict:
        return self.call("getWebhookInfo")

    def get_updates(self, offset: int | None = None, timeout: int = 25) -> list[dict]:
        payload: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        # long polling: give httpx more room than the Telegram-side timeout
        previous, self._timeout = self._timeout, timeout + 10
        try:
            return self.call("getUpdates", **payload) or []
        finally:
            self._timeout = previous


@lru_cache(maxsize=1)
def get_bot() -> TelegramBot:
    """Process-wide bot instance. Cached so tests can patch a single object."""
    return TelegramBot(settings.TELEGRAM_BOT_TOKEN)
