"""Storing the hub's licences and deciding from them.

``BILLING_SOURCE`` picks who the paywall asks. ``local`` (the default) keeps
the in-product subscriptions in charge exactly as before; ``hub`` hands the
decision to the newest licence the vendor hub delivered. The switch exists so
the hub can run beside the old billing first: licences arrive and are stored,
:func:`shadow_compare` logs every team where the two would disagree, and only
once that log stays quiet does a deployment flip to ``hub``.
"""

from __future__ import annotations

import base64
import logging
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.teams.models import Invite, Team

from .models import TeamLicence
from .signing import verify_licence

logger = logging.getLogger(__name__)

PRODUCT = "constructuz"


class LicenceRejected(Exception):
    def __init__(self, code: str, status: int):
        super().__init__(code)
        self.code, self.status = code, status


@transaction.atomic
def store_licence(team_id, token: str) -> TeamLicence:
    """Keep ``token`` as the team's licence if it is genuine and newer.

    An older serial is refused rather than ignored: it is either a replay or a
    delivery overtaken by a newer one, and storing it would roll a team back to
    a licence that was still paid. The same serial again is a harmless retry.
    """
    payload = verify_licence(token)
    if payload is None:
        raise LicenceRejected("bad_signature", 400)
    if payload.get("product") != PRODUCT or payload.get("tenant") != str(team_id):
        raise LicenceRejected("wrong_tenant", 400)
    team = Team.objects.filter(pk=team_id).first()
    if team is None:
        raise LicenceRejected("unknown_tenant", 404)

    current = TeamLicence.objects.select_for_update().filter(team=team).first()
    if current and current.serial > payload["serial"]:
        raise LicenceRejected("stale_serial", 409)
    if current and current.serial == payload["serial"]:
        return current

    fields = {
        "serial": payload["serial"],
        "token": token,
        "account_id": (payload.get("account") or "")[:16],
        "plan": (payload.get("plan") or "")[:40],
        "status": payload.get("status") or "active",
        "valid_until": (
            parse_datetime(payload["valid_until"]) if payload.get("valid_until") else None
        ),
        "grace_days": int(payload.get("grace_days") or 0),
        "limits": payload.get("limits") or {},
        "modules": payload.get("modules") or [],
    }
    licence, _ = TeamLicence.objects.update_or_create(team=team, defaults=fields)
    return licence


# --- deciding --------------------------------------------------------------


def licence_for(team) -> TeamLicence | None:
    """The team's licence, but only if its token still verifies.

    The columns are a convenience copy; the signed token is the authority, so a
    row edited by hand (or a key rotated at the hub) cannot keep a team open.
    """
    licence = TeamLicence.objects.filter(team=team).first()
    if licence is None or verify_licence(licence.token) is None:
        return None
    return licence


def seats_used(team) -> int:
    """Members plus pending invites, the same count the local paywall uses."""
    pending = team.invites.filter(status=Invite.Status.PENDING).count()
    return team.memberships.count() + pending


def hub_state(team, now=None) -> dict:
    """What the hub's licence allows this team right now.

    ``state`` is one of ``trial``, ``active``, ``grace``, ``expired`` and
    ``suspended`` (docs/CONTRACT.md in the hub). A team the hub has not
    licensed yet, or one licensed without a paid period, rides the trial from
    the day it was created: new teams appear here before the hub has polled.
    """
    now = now or timezone.now()
    licence = licence_for(team)
    base = {
        "account_id": licence.account_id if licence else None,
        "plan": (licence.plan or None) if licence else None,
        "seat_limit": (licence.limits or {}).get("seats") if licence else None,
    }
    if licence and licence.status == "suspended":
        return {**base, "state": "suspended", "usable": False, "ends_at": None}

    if licence and licence.valid_until:
        grace_end = licence.valid_until + timedelta(days=licence.grace_days)
        if now <= licence.valid_until:
            state = "active"
        elif now <= grace_end:
            state = "grace"
        else:
            state = "expired"
        return {
            **base,
            "state": state,
            "usable": state != "expired",
            "ends_at": licence.valid_until,
        }

    trial_end = team.created_at + timedelta(days=settings.VENDOR_TRIAL_DAYS)
    usable = now <= trial_end
    return {
        **base,
        "state": "trial" if usable else "expired",
        "usable": usable,
        "ends_at": trial_end,
    }


def shadow_compare(team, local_usable: bool) -> None:
    """Log a team whose hub licence would decide differently from local billing.

    Runs only while ``BILLING_SOURCE`` is ``local`` and a public key is set,
    i.e. during the side-by-side phase. A quiet log over a week or two is the
    evidence that flipping to ``hub`` locks nobody out who has paid.
    """
    if not settings.VENDOR_PUBLIC_KEY:
        return
    hub_usable = hub_state(team)["usable"]
    if hub_usable != local_usable:
        logger.warning("vendor shadow: team %s local=%s hub=%s", team.pk, local_usable, hub_usable)


# --- the account, as the team's leader sees it -----------------------------
#
# Everything below is display. The licence carries the hub account's balance,
# its plans and where to pay, all signed with the rest of it; the hub alone
# moves money and changes plans. Nothing here is copied into columns: the
# token stored for the paywall is read again, so what the billing page shows
# can never drift from what the paywall decides with.

#: Whole periods of the plan offered as one-tap top-ups.
PAY_PERIODS = (1, 3, 6, 12)
PAY_METHODS = ("payme", "click", "atmos")
#: Payme's own floor, in tiyin; below it the checkout page refuses anyway.
MIN_TOPUP_TIYIN = 1000 * 100
PAYME_LANGUAGES = ("uz", "ru", "en")


def licence_payload(team) -> dict | None:
    """The newest licence's signed payload, or None without a genuine one."""
    licence = TeamLicence.objects.filter(team=team).first()
    return verify_licence(licence.token) if licence else None


def hub_pay_url(payload: dict, method: str, tiyin: int, *, language: str = "uz") -> str | None:
    """The page that tops the hub account up by ``tiyin`` through ``method``.

    Payment ID and amount filled in, so the customer only confirms. None when
    the licence leaves the method out: the hub decides which cashboxes it runs,
    and a link to one it does not would take money nobody credits.
    """
    account = payload.get("account") or ""
    if method == "atmos":
        page = (payload.get("atmos") or {}).get("topup_url")
        return f"{page}?{urlencode({'amount': tiyin})}" if page else None
    if not account:
        return None
    if method == "payme":
        cashbox = payload.get("payme") or {}
        if not all(cashbox.get(key) for key in ("checkout_url", "merchant", "account_field")):
            return None
        lang = language if language in PAYME_LANGUAGES else "uz"
        params = ";".join(
            [
                f"m={cashbox['merchant']}",
                f"ac.{cashbox['account_field']}={account}",
                f"a={tiyin}",
                f"l={lang}",
            ]
        )
        encoded = base64.b64encode(params.encode()).decode()
        return f"{cashbox['checkout_url'].rstrip('/')}/{encoded}"
    if method == "click":
        click = payload.get("click") or {}
        if not all(click.get(key) for key in ("pay_url", "service_id", "merchant_id")):
            return None
        # Click takes so'm with two decimals, not tiyin.
        query = urlencode(
            {
                "service_id": click["service_id"],
                "merchant_id": click["merchant_id"],
                "transaction_param": account,
                "amount": f"{Decimal(tiyin) / 100:.2f}",
            }
        )
        return f"{click['pay_url'].rstrip('/')}/?{query}"
    return None


def hub_account(team, *, can_switch: bool, language: str = "uz") -> dict | None:
    """The hub account behind ``team``: balance, ways to pay, and plans.

    ``can_switch`` is whether the caller may change what the team pays — the
    contract asks that only the company's owners are offered the switch page,
    so for anyone else every plan's ``switch_url`` is None rather than a link
    the hub would let them follow.
    """
    payload = licence_payload(team)
    if payload is None:
        return None

    price = payload.get("price")
    current = payload.get("plan") or None
    pending = payload.get("pending_plan") or None

    def links(method: str) -> list[dict]:
        if not price:
            return []
        rows = []
        for periods in PAY_PERIODS:
            url = hub_pay_url(payload, method, price * periods, language=language)
            if url is None:
                return []
            rows.append({"periods": periods, "amount": price * periods, "url": url})
        return rows

    switch_page = payload.get("switch_url") if can_switch else None
    plans = []
    for row in payload.get("plans") or []:
        code = row.get("code")
        months = row.get("period_months") or 1
        plan_price = int(row.get("price") or 0)
        # On the current plan the switch page only means something while a
        # downgrade is scheduled: it is how that downgrade is called off.
        offer_switch = switch_page and (code != current or pending)
        plans.append(
            {
                "code": code,
                "name": row.get("name") or code,
                "price": plan_price,
                "period_months": months,
                "monthly_price": plan_price // months,
                "seats": (row.get("limits") or {}).get("seats"),
                "modules": row.get("modules") or [],
                "current": code == current,
                "switch_url": (
                    f"{switch_page}?{urlencode({'plan': code})}" if offer_switch else None
                ),
            }
        )

    return {
        "account_id": payload.get("account") or None,
        "currency": "UZS",
        "balance": int(payload.get("balance") or 0),
        "balance_at": payload.get("issued_at"),
        "plan": current,
        "plan_name": payload.get("plan_name") or None,
        "period_price": price,
        "period_months": payload.get("period_months"),
        "valid_until": payload.get("valid_until"),
        "billed_to": payload.get("customer") or None,
        "pay_links": {method: links(method) for method in PAY_METHODS},
        "topup_methods": [
            method
            for method in PAY_METHODS
            if hub_pay_url(payload, method, MIN_TOPUP_TIYIN, language=language)
        ],
        "plans": plans,
        "pending_plan": (
            {"code": pending["code"], "name": pending["name"], "starts": pending["from"]}
            if pending
            else None
        ),
        "support_url": payload.get("support_url") or None,
        "invoice_url": payload.get("invoice_url") or None,
        "history": [{"receipt_url": None, **row} for row in (payload.get("history") or [])],
    }
