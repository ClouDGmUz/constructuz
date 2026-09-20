"""Queueing and sending, kept out of the request cycle.

Nothing here talks to a gateway while a request is open. ``enqueue`` writes a
row; the ``sms_send`` command drains the table. That is what makes an outage,
a slow provider or a burst of messages a queue-depth problem rather than a
timeout on somebody's page — and what lets several workers run at once, since
rows are claimed under ``skip_locked`` and no lock is held across the network
call.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections import defaultdict
from collections.abc import Iterable

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.core.phone import normalize_phone

from .crypto import CredentialError
from .models import SmsEvent, SmsMessage, SmsProviderConfig, SmsTemplate
from .providers import build_provider, get_provider
from .providers.base import OutgoingSms, SmsAuthError, SmsError, SmsRejected
from .templating import SmsTemplateError, render_body

logger = logging.getLogger(__name__)


def _get_template(code: str) -> SmsTemplate:
    try:
        return SmsTemplate.objects.get(code=code)
    except SmsTemplate.DoesNotExist as exc:
        raise SmsError(f"No SMS template with code '{code}'.") from exc


def _resolve_config(team) -> SmsProviderConfig | None:
    """The connection a team's messages go out through.

    Fail closed: a team that has not installed a provider gets an error rather
    than a message quietly sent through the deployment's own account.
    """
    if team is None:
        return None
    config = (
        SmsProviderConfig.objects.filter(team=team, is_enabled=True)
        .order_by("-is_default", "provider")
        .first()
    )
    if config is None:
        raise SmsError("No SMS provider is installed for this team.")
    return config


def enqueue(
    *,
    phone: str,
    template: SmsTemplate | str | None = None,
    body: str = "",
    context: dict | None = None,
    team=None,
    provider: str = "",
    idempotency_key: str = "",
    send_after=None,
    created_by=None,
    max_attempts: int | None = None,
) -> SmsMessage:
    """Put one message in the outbox. The only write path into sending.

    Exactly one of ``template`` or ``body`` must be given. A template is
    rendered here, against ``context``, and the result is stored on the row —
    so a template edited tomorrow cannot change what a message said today.

    Pass ``team`` to send through that team's own provider. Without one the
    deployment-wide provider is used, which is right for ops and tests but not
    for customer messages.

    ``idempotency_key`` makes a retried call a no-op: the same key returns the
    row it created the first time rather than a second SMS.
    """
    context = dict(context or {})
    if (template is None) == (not body):
        raise SmsError("Provide exactly one of a template or a body.")

    template_obj: SmsTemplate | None = None
    if template is not None:
        template_obj = template if isinstance(template, SmsTemplate) else _get_template(template)
        if not template_obj.is_active:
            raise SmsError(f"Template '{template_obj.code}' is not active.")
        try:
            text = render_body(template_obj.body, context)
        except SmsTemplateError as exc:
            raise SmsError(str(exc)) from exc
    else:
        text = body

    if not text.strip():
        raise SmsError("Message body is empty.")

    try:
        normalized = normalize_phone(phone)
    except ValidationError as exc:
        raise SmsError(str(exc)) from exc

    config = _resolve_config(team)
    fields = {
        "to_phone": normalized,
        "body": text,
        "template": template_obj,
        "context": context,
        "team": team,
        "provider_config": config,
        "provider": (
            config.provider if config is not None else (provider or settings.SMS_DEFAULT_PROVIDER)
        ),
        "max_attempts": max_attempts or settings.SMS_MAX_ATTEMPTS,
        "next_attempt_at": send_after or timezone.now(),
        "created_by": created_by,
    }

    if idempotency_key:
        message, _ = SmsMessage.objects.get_or_create(
            idempotency_key=idempotency_key, defaults=fields
        )
        return message
    return SmsMessage.objects.create(**fields)


def send_template(code: str, phone: str, context: dict | None = None, **kwargs) -> SmsMessage:
    """``enqueue`` for the common case: a template code and its values."""
    return enqueue(phone=phone, template=code, context=context, **kwargs)


def send_due(*, limit: int = 200, provider_code: str = "", now=None) -> list[SmsMessage]:
    """Deliver every message that is due, and return the ones attempted."""
    now = now or timezone.now()
    claimed = _claim(limit=limit, now=now, provider_code=provider_code)
    if not claimed:
        return []

    # Grouped by connection, not by provider code: two teams can both use Eskiz
    # with different accounts, and those must never be batched together.
    grouped: dict[tuple[str, object], list[SmsMessage]] = defaultdict(list)
    for message in claimed:
        grouped[(message.provider, message.provider_config_id)].append(message)

    attempted: list[SmsMessage] = []
    for messages in grouped.values():
        attempted.extend(_deliver(messages))
    return attempted


def deliver_message(message: SmsMessage) -> SmsMessage:
    """Deliver one message now. Used by the admin's "Send now" action.

    Unlike ``send_due`` this skips the queue and the row claim, because it is a
    person pressing a button on a row they can see, not a worker draining a
    backlog.
    """
    if message.status == SmsMessage.Status.SENT:
        return message
    message.status = SmsMessage.Status.SENDING
    message.save(update_fields=["status", "updated_at"])
    _deliver([message])
    message.refresh_from_db()
    return message


def _claim(*, limit: int, now, provider_code: str = "") -> list[SmsMessage]:
    """Lock due rows, mark them sending, commit before any network call.

    ``skip_locked`` is what lets two workers run without either waiting on the
    other's rows or sending the same message twice. The lock is released when
    the transaction closes; the provider is contacted afterwards, so a slow
    gateway never holds a row lock.
    """
    filters = {"status": SmsMessage.Status.QUEUED, "next_attempt_at__lte": now}
    if provider_code:
        filters["provider"] = provider_code

    with transaction.atomic():
        rows = list(
            SmsMessage.objects.select_for_update(skip_locked=True)
            .filter(**filters)
            .order_by("next_attempt_at", "created_at")[:limit]
        )
        if rows:
            SmsMessage.objects.filter(id__in=[row.id for row in rows]).update(
                status=SmsMessage.Status.SENDING, updated_at=now
            )
            for row in rows:
                row.status = SmsMessage.Status.SENDING
        return rows


def provider_for_message(message: SmsMessage):
    """The provider instance a message should go out through.

    A message tied to a team's connection is sent with that team's credentials;
    anything else uses the deployment-wide provider from settings.
    """
    if message.provider_config_id is not None:
        config = message.provider_config
        try:
            credentials = config.get_credentials()
        except CredentialError as exc:
            raise SmsRejected("Stored credentials could not be decrypted; re-enter them.") from exc
        return build_provider(config.provider or message.provider, credentials)
    return get_provider(message.provider)


def _deliver(messages: list[SmsMessage]) -> list[SmsMessage]:
    outgoing = [
        OutgoingSms(phone=message.to_phone, text=message.body, reference=str(message.id))
        for message in messages
    ]

    try:
        provider = provider_for_message(messages[0])
        results = provider.send_batch(outgoing, callback_url=settings.SMS_CALLBACK_URL)
    except SmsRejected as exc:
        # The provider understood and refused: retrying changes nothing.
        for message in messages:
            message.mark_failed(str(exc))
        return []
    except (SmsAuthError, SmsError) as exc:
        logger.warning("SMS batch via %s failed: %s", messages[0].provider, exc)
        _reschedule(messages, str(exc))
        return []

    if len(results) != len(messages):
        _reschedule(messages, "Provider returned an unexpected number of results.")
        return []

    for message, result in zip(messages, results, strict=True):
        message.mark_sent(result)
    return messages


def _reschedule(messages: Iterable[SmsMessage], error: str) -> None:
    """Back off, or give up when the attempts are spent."""
    for message in messages:
        if message.attempts + 1 >= message.max_attempts:
            message.mark_failed(error)
        else:
            message.mark_retry(error, delay_seconds=_backoff(message.attempts + 1))


def _backoff(attempt: int) -> int:
    base = settings.SMS_RETRY_BASE_SECONDS
    cap = settings.SMS_RETRY_MAX_SECONDS
    return min(base * (2 ** max(0, attempt - 1)), cap)


def handle_delivery(provider_code: str, payload: dict) -> SmsEvent:
    """Record one delivery callback, idempotently, and move the message on."""
    payload = dict(payload or {})
    status = str(payload.get("status") or "")
    request_id = str(payload.get("request_id") or "")
    user_sms_id = str(payload.get("user_sms_id") or "")
    message = _match_message(user_sms_id=user_sms_id, request_id=request_id)

    event, created = SmsEvent.objects.get_or_create(
        provider=provider_code,
        event_id=_event_id(payload, request_id, user_sms_id, status),
        defaults={"status": status, "payload": payload, "message": message},
    )
    if created and message is not None:
        message.mark_delivered(status)
    return event


def _event_id(payload: dict, request_id: str, user_sms_id: str, status: str) -> str:
    """A stable id for one callback, so a redelivery collides with itself.

    The gateway's own fields are preferred; a payload that carries none falls
    back to a hash of its contents, which is stable for identical redeliveries.
    """
    parts = [
        request_id,
        user_sms_id,
        str(payload.get("message_id") or ""),
        status,
        str(payload.get("status_date") or ""),
    ]
    event_id = ":".join(parts).strip(":")
    if not event_id:
        event_id = hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode()
        ).hexdigest()
    return event_id[:128]


def _match_message(*, user_sms_id: str, request_id: str) -> SmsMessage | None:
    """Find the message a callback is about.

    A batch row carries our own id back as ``user_sms_id``; a single send
    carries the gateway's id as ``request_id``.
    """
    for candidate in (user_sms_id, request_id):
        parsed = _as_uuid(candidate)
        if parsed is not None:
            found = SmsMessage.objects.filter(id=parsed).first()
            if found is not None:
                return found
    if request_id:
        return (
            SmsMessage.objects.filter(provider_message_id=request_id)
            .order_by("-created_at")
            .first()
        )
    return None


def _as_uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        return None
