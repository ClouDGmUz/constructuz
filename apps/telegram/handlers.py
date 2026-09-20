"""Dispatch of incoming Telegram updates.

Security rules enforced here:

1. A shared contact is only trusted when ``contact.user_id`` equals the sender's
   own ``from.id``. Telegram lets anyone forward a *third party's* contact card,
   so without this check a user could log in as someone else's phone number.
2. The shared phone must match the phone the session was opened with; a
   mismatch fails the session rather than silently logging the sender in.
3. ``/start`` payloads are looked up as opaque nonces and must belong to an
   open (pending, unexpired) session.
4. Confirming a number does not create an account. The product is sold, not
   signed up for: an account exists because the supplier provisioned it, or
   because a team leader held a place for that number. A number that is
   neither is refused here — at the point where the person has already proven
   the number is theirs, so nothing is disclosed to a stranger probing the
   login form.
"""

from __future__ import annotations

import logging

from django.db import transaction

from apps.core.phone import InvalidPhoneNumber, normalize_phone, phones_match
from apps.teams.models import Invite
from apps.users.models import PhoneLoginSession, User
from apps.users.signals import phone_confirmed

from .client import TelegramError, get_bot
from .keyboards import remove_keyboard, share_contact_keyboard

logger = logging.getLogger(__name__)

PROMPT_SHARE = (
    "Tap the button below to confirm <b>{phone}</b> and finish signing in.\n\n"
    "Telegram sends us the number registered to your account — we never see your password."
)
UNKNOWN_START = "Hi! Start the login from the app and I'll confirm your phone number here."
EXPIRED = "That login link has expired. Request a new one in the app."
MISMATCH = (
    "That's not the number the login was started with, so I stopped the sign-in. "
    "Start again in the app using this Telegram account's number."
)
CONFIRMED = "✅ You're signed in as <b>{phone}</b>. You can return to the app."
NOT_A_LOGIN = "Nothing to confirm right now. Start a login in the app first."
FOREIGN_CONTACT = "Please share *your own* contact using the button, not someone else's."
NOT_PROVISIONED = (
    "This number isn't set up yet, so I can't sign you in.\n\n"
    "Ask whoever arranged your access to add <b>{phone}</b>, or ask your team "
    "leader to add you to their team."
)


def handle_update(update: dict) -> None:
    """Entry point for one Telegram update. Never raises to the caller."""
    message = update.get("message") or update.get("edited_message")
    if not isinstance(message, dict):
        return

    try:
        if "contact" in message:
            _handle_contact(message)
            return
        text = (message.get("text") or "").strip()
        if text.startswith("/start"):
            _handle_start(message, text)
        else:
            _reply(message, NOT_A_LOGIN)
    except TelegramError as exc:
        logger.warning("Telegram send failed while handling update: %s", exc)
    except Exception:  # noqa: BLE001 - a bad update must not 500 the webhook
        logger.exception("Unhandled error processing Telegram update")


# --- /start ----------------------------------------------------------------


def _handle_start(message: dict, text: str) -> None:
    parts = text.split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else ""

    if not payload:
        _reply(message, UNKNOWN_START)
        return

    session = PhoneLoginSession.objects.filter(
        nonce=payload, mode=PhoneLoginSession.Mode.LINK
    ).first()

    if session is None:
        _reply(message, UNKNOWN_START)
        return
    if not session.is_open:
        _reply(message, EXPIRED)
        return

    session.telegram_chat_id = _chat_id(message)
    session.telegram_id = _sender_id(message)
    session.save(update_fields=["telegram_chat_id", "telegram_id"])

    _reply(
        message,
        PROMPT_SHARE.format(phone=session.phone),
        reply_markup=share_contact_keyboard(),
    )


# --- shared contact --------------------------------------------------------


def _handle_contact(message: dict) -> None:
    contact = message["contact"]
    sender_id = _sender_id(message)

    # Rule 1: reject forwarded/third-party contact cards.
    if contact.get("user_id") != sender_id:
        _reply(message, FOREIGN_CONTACT, reply_markup=remove_keyboard())
        return

    try:
        phone = normalize_phone(contact.get("phone_number", ""))
    except InvalidPhoneNumber:
        _reply(message, "That contact has no usable phone number.", reply_markup=remove_keyboard())
        return

    session = (
        PhoneLoginSession.objects.filter(
            telegram_chat_id=_chat_id(message),
            mode=PhoneLoginSession.Mode.LINK,
            status=PhoneLoginSession.Status.PENDING,
        )
        .order_by("-created_at")
        .first()
    )

    if session is None:
        _reply(message, NOT_A_LOGIN, reply_markup=remove_keyboard())
        return
    if not session.is_open:
        _reply(message, EXPIRED, reply_markup=remove_keyboard())
        return

    # Rule 2: the verified phone must be the one the session was opened for.
    if not phones_match(phone, session.phone):
        session.fail("mismatch")
        _reply(message, MISMATCH, reply_markup=remove_keyboard())
        return

    # Rule 4: an account has to exist, or have been invited into existence.
    user = bind_user(phone=phone, telegram_id=sender_id, message=message)
    if user is None:
        # The number is proved and simply not on the product; the app turns this
        # into an application form rather than a dead end.
        session.fail("not_provisioned")
        _reply(message, NOT_PROVISIONED.format(phone=phone), reply_markup=remove_keyboard())
        return

    session.confirm(user=user, telegram_id=sender_id)

    # Lets other apps react to a freshly proven phone number — the teams app
    # uses it to turn pending invites into memberships.
    phone_confirmed.send(sender=User, user=user, telegram_id=sender_id)
    _reply(message, CONFIRMED.format(phone=user.phone), reply_markup=remove_keyboard())


@transaction.atomic
def bind_user(*, phone: str, telegram_id: int, message: dict) -> User | None:
    """Bind ``phone``'s account to ``telegram_id``, or return None.

    An account is created here only for a number a team leader has already
    invited: the place was held for them, and making them wait for a second
    person to act would strand somebody who was told to install the app. Any
    other unknown number gets nothing — no row, no partial account to clean up
    later — because in this product an account is something the supplier
    provisions.

    If the Telegram account was previously bound to a different phone, the old
    binding is cleared so ``telegram_id`` stays unique.
    """
    sender = message.get("from", {})
    user = User.objects.select_for_update().filter(phone=phone).first()
    created = False

    if user is None:
        if not Invite.objects.filter(phone=phone, status=Invite.Status.PENDING).exists():
            return None
        user = User.objects.create(
            phone=phone,
            is_phone_verified=True,
            first_name=(sender.get("first_name") or "")[:150],
            last_name=(sender.get("last_name") or "")[:150],
            telegram_username=(sender.get("username") or "")[:64],
        )
        created = True

    if created:
        user.set_unusable_password()

    User.objects.filter(telegram_id=telegram_id).exclude(pk=user.pk).update(telegram_id=None)

    user.telegram_id = telegram_id
    user.telegram_username = (sender.get("username") or "")[:64]
    user.is_phone_verified = True
    user.save(
        update_fields=(
            ["telegram_id", "telegram_username", "is_phone_verified", "password"]
            if created
            else ["telegram_id", "telegram_username", "is_phone_verified"]
        )
    )
    return user


# --- helpers ---------------------------------------------------------------


def _chat_id(message: dict) -> int | None:
    return (message.get("chat") or {}).get("id")


def _sender_id(message: dict) -> int | None:
    return (message.get("from") or {}).get("id")


def _reply(message: dict, text: str, reply_markup: dict | None = None) -> None:
    chat_id = _chat_id(message)
    if chat_id is None:
        return
    get_bot().send_message(chat_id, text, reply_markup=reply_markup)
