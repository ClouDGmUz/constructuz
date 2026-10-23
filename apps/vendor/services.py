"""Storing the hub's licences and deciding from them.

``BILLING_SOURCE`` picks who the paywall asks. ``local`` (the default) keeps
the in-product subscriptions in charge exactly as before; ``hub`` hands the
decision to the newest licence the vendor hub delivered. The switch exists so
the hub can run beside the old billing first: licences arrive and are stored,
:func:`shadow_compare` logs every team where the two would disagree, and only
once that log stays quiet does a deployment flip to ``hub``.
"""

from __future__ import annotations

import logging
from datetime import timedelta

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
