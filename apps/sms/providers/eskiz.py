"""Eskiz.uz SMS gateway (https://notify.eskiz.uz/api).

The collection documents login, a single send, a batch send (max twelve per
call), a status lookup and a balance lookup. It documents no token lifetime and
no error schema, so the token is cached for ``SMS_ESKIZ_TOKEN_TTL`` and any
401 is answered by logging in once more and replaying the request.

The gateway's own vocabulary is kept out of the rest of the module: everything
that leaves this file is a :class:`SendResult` or an :class:`SmsError`.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from django.conf import settings

from apps.billing.money import exponent

from .base import (
    BaseSmsProvider,
    OutgoingSms,
    ProviderField,
    SendResult,
    SmsAuthError,
    SmsError,
    SmsRejected,
    StatusResult,
)

logger = logging.getLogger(__name__)

#: The gateway refuses more than twelve messages in one batch call.
MAX_BATCH = 12

_NON_DIGITS = re.compile(r"\D")


def _digits(phone: str) -> str:
    """E.164 without the plus; Eskiz wants ``998901234567``."""
    return _NON_DIGITS.sub("", phone)


class EskizProvider(BaseSmsProvider):
    code = "eskiz"
    label = "Eskiz.uz"
    name = "Eskiz SMS"
    description = "Send SMS through an Eskiz.uz account, billed per message."
    docs_url = "https://eskiz.uz"
    installable = True
    fields = (
        ProviderField("email", "Account email", placeholder="you@example.uz"),
        ProviderField("password", "Password", secret=True),
        ProviderField(
            "sender",
            "Sender nickname",
            placeholder="4546",
            help="The FROM nickname approved on your Eskiz account.",
        ),
    )

    def __init__(
        self,
        *,
        email: str | None = None,
        password: str | None = None,
        sender: str | None = None,
    ) -> None:
        self.base_url = settings.SMS_ESKIZ_BASE_URL.rstrip("/")
        self.email = settings.SMS_ESKIZ_EMAIL if email is None else email
        self.password = settings.SMS_ESKIZ_PASSWORD if password is None else password
        self.sender = settings.SMS_ESKIZ_FROM if sender is None else sender
        self.token_ttl = settings.SMS_ESKIZ_TOKEN_TTL
        self.timeout = settings.SMS_HTTP_TIMEOUT
        self.batch_size = max(1, min(settings.SMS_BATCH_SIZE, MAX_BATCH))
        self._token = ""
        self._token_at = 0.0

    @classmethod
    def from_config(cls, config: dict) -> EskizProvider:
        """Build an instance from a team's stored credentials."""
        return cls(
            email=str(config.get("email") or ""),
            password=str(config.get("password") or ""),
            sender=str(config.get("sender") or ""),
        )

    # --- token -------------------------------------------------------------

    def _invalidate(self) -> None:
        self._token = ""
        self._token_at = 0.0

    def _ensure_token(self) -> str:
        if self._token and (time.monotonic() - self._token_at) < self.token_ttl:
            return self._token
        return self._login()

    def _login(self) -> str:
        if not self.email or not self.password:
            raise SmsAuthError("SMS_ESKIZ_EMAIL and SMS_ESKIZ_PASSWORD are not configured.")
        response = self._http(
            "POST",
            f"{self.base_url}/auth/login",
            data={"email": self.email, "password": self.password},
            timeout=self.timeout,
        )
        if response.status_code >= 400:
            raise SmsAuthError(f"Eskiz login refused ({response.status_code}).")
        body = self._json(response)
        token = (body.get("data") or {}).get("token")
        if not token:
            raise SmsAuthError("Eskiz login returned no token.")
        self._token = token
        self._token_at = time.monotonic()
        return token

    # --- transport ---------------------------------------------------------

    def _http(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Seam for tests: patch this to stay off the network."""
        return httpx.request(method, url, **kwargs)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        data: dict | None = None,
        json: dict | None = None,
    ) -> httpx.Response:
        """One authenticated call, replayed once behind a fresh login on 401."""
        for attempt in (1, 2):
            token = self._ensure_token()
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            try:
                response = self._http(
                    method,
                    f"{self.base_url}{path}",
                    headers=headers,
                    params=params,
                    data=data,
                    json=json,
                    timeout=self.timeout,
                )
            except httpx.HTTPError as exc:
                raise SmsError(f"{method} {path} failed: {exc}") from exc

            if response.status_code == 401 and attempt == 1:
                self._invalidate()
                continue
            if response.status_code == 401:
                raise SmsAuthError("Eskiz rejected the token twice.")
            if 400 <= response.status_code < 500:
                raise SmsRejected(
                    f"Eskiz refused {path} ({response.status_code}): {response.text[:300]}"
                )
            if response.status_code >= 500:
                raise SmsError(f"Eskiz error {response.status_code} on {path}.")
            return response
        raise SmsAuthError("Eskiz authentication failed.")  # pragma: no cover - loop returns

    @staticmethod
    def _json(response: httpx.Response) -> dict:
        try:
            body = response.json()
        except ValueError as exc:
            raise SmsError("Eskiz returned a non-JSON response.") from exc
        return body if isinstance(body, dict) else {"data": body}

    @staticmethod
    def _unwrap(body: dict) -> dict:
        data = body.get("data")
        return data if isinstance(data, dict) else body

    # --- sending -----------------------------------------------------------

    def send(
        self,
        phone: str,
        text: str,
        *,
        reference: str = "",
        callback_url: str = "",
    ) -> SendResult:
        payload: dict[str, Any] = {
            "mobile_phone": _digits(phone),
            "message": text,
            "from": self.sender,
        }
        if callback_url:
            payload["callback_url"] = callback_url

        response = self._request("POST", "/message/sms/send", data=payload)
        body = self._json(response)
        data = self._unwrap(body)
        message_id = data.get("id") or body.get("id")
        if not message_id:
            raise SmsRejected(f"Eskiz accepted nothing: {str(body)[:300]}")
        return SendResult(
            provider_message_id=str(message_id),
            status=str(data.get("status") or body.get("status") or "waiting"),
            raw=body,
        )

    def send_batch(
        self,
        messages: Sequence[OutgoingSms],
        *,
        callback_url: str = "",
    ) -> list[SendResult]:
        results: list[SendResult] = []
        for start in range(0, len(messages), self.batch_size):
            chunk = messages[start : start + self.batch_size]
            payload: dict[str, Any] = {
                "messages": [
                    {
                        # Our own id, echoed back on the delivery callback, is
                        # what a batch row is matched by.
                        "user_sms_id": message.reference or str(index),
                        "to": int(_digits(message.phone)),
                        "text": message.text,
                    }
                    for index, message in enumerate(chunk)
                ],
                "from": self.sender,
            }
            if callback_url:
                payload["callback_url"] = callback_url

            response = self._request("POST", "/message/sms/send-batch", json=payload)
            body = self._json(response)
            data = self._unwrap(body)
            message_id = data.get("id") or body.get("id")
            if not message_id:
                raise SmsRejected(f"Eskiz accepted nothing: {str(body)[:300]}")

            statuses = data.get("status") or body.get("status") or []
            if not isinstance(statuses, list):
                statuses = []
            for index, _ in enumerate(chunk):
                status = statuses[index] if index < len(statuses) else "waiting"
                results.append(
                    SendResult(
                        provider_message_id=str(message_id),
                        status=str(status),
                        raw=body,
                    )
                )
        return results

    # --- inspection --------------------------------------------------------

    def status(self, provider_message_id: str) -> str:
        return self.status_detail(provider_message_id).status

    def status_detail(self, provider_message_id: str) -> StatusResult:
        response = self._request("GET", f"/message/sms/status_by_id/{provider_message_id}")
        data = self._unwrap(self._json(response))

        parts = data.get("parts_count")
        try:
            parts_count = int(parts) if parts is not None else None
        except (TypeError, ValueError):
            parts_count = None

        # Eskiz quotes a price per part in major units; store minor units, like
        # the rest of the project.
        currency = settings.SMS_COST_CURRENCY
        raw_cost = data.get("total_price")
        if raw_cost is None:
            raw_cost = data.get("price")
        cost: int | None = None
        if raw_cost is not None:
            try:
                cost = int(Decimal(str(raw_cost)) * (10 ** exponent(currency)))
            except (InvalidOperation, ValueError, ArithmeticError):
                cost = None

        return StatusResult(
            status=str(data.get("status") or ""),
            parts=parts_count,
            cost=cost,
            currency=currency,
            raw=data,
        )

    def balance(self) -> Decimal | None:
        response = self._request("GET", "/user/get-limit")
        data = self._unwrap(self._json(response))
        value = data.get("balance")
        if value is None:
            return None
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None
