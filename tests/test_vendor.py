"""The vendor hub's licence: delivery endpoints, the paywall under
``BILLING_SOURCE="hub"``, and the shadow log while local billing still decides.

Tokens and request signatures are built here the way the hub builds them
(vendor-hub ``apps/licensing/signing.py`` and ``apps/core/vendor_auth.py``), so
these tests pin this side of the contract.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.test import override_settings
from django.utils import timezone

from apps.billing.services import (
    PaymentRequired,
    SeatLimitReached,
    assert_seat_available,
    assert_team_active,
    entitlement,
)
from apps.teams.models import Team
from apps.teams.roles import Role
from apps.teams.services import add_member_by_phone, create_team
from apps.vendor.models import TeamLicence

pytestmark = pytest.mark.django_db

SECRET = "hub-shared-secret"  # noqa: S105 - test value
PRIVATE = Ed25519PrivateKey.generate()
PUBLIC = base64.b64encode(
    PRIVATE.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
).decode()

HUB = override_settings(VENDOR_SECRET=SECRET, VENDOR_PUBLIC_KEY=PUBLIC)
HUB_ENFORCED = override_settings(
    VENDOR_SECRET=SECRET, VENDOR_PUBLIC_KEY=PUBLIC, BILLING_SOURCE="hub", BILLING_ENFORCED=True
)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def licence_token(team, *, serial=1, key=PRIVATE, **fields) -> str:
    payload = {
        "v": 1,
        "product": "constructuz",
        "tenant": str(team.pk),
        "account": "CON-0001",
        "serial": serial,
        "status": "active",
        "plan": "team",
        "valid_until": None,
        "grace_days": 7,
        "limits": {},
        "modules": [],
        **fields,
    }
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{_b64(key.sign(body.encode()))}"


def signed(method: str, path: str, body: bytes = b"", *, secret=SECRET, ts=None) -> dict:
    ts = str(ts or int(time.time()))
    message = "\n".join([ts, method, path, hashlib.sha256(body).hexdigest()])
    sig = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return {"HTTP_X_VENDOR_TIMESTAMP": ts, "HTTP_X_VENDOR_SIGNATURE": sig}


def put_licence(client, team, token, **sign_kwargs):
    body = json.dumps({"token": token}).encode()
    path = f"/licences/{team.pk}"
    return client.put(
        f"/api/v1/vendor{path}",
        data=body,
        content_type="application/json",
        **signed("PUT", path, body, **sign_kwargs),
    )


def iso(moment) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def team(user):
    return create_team(name="Crew", created_by=user)


# --- endpoints -------------------------------------------------------------


@HUB
def test_status_lists_teams_with_their_leader_and_local_billing(api_client, team, user):
    response = api_client.get("/api/v1/vendor/status", **signed("GET", "/status"))
    assert response.status_code == 200
    body = response.json()
    assert body["product"] == "constructuz"
    assert body["billing_source"] == "local"
    [tenant] = body["tenants"]
    assert tenant["id"] == str(team.pk)
    assert tenant["owner_phone"] == user.phone.lstrip("+")
    assert tenant["users"] == 1
    assert tenant["licence_serial"] is None


@HUB
def test_unsigned_or_forged_calls_are_refused(api_client, team):
    assert api_client.get("/api/v1/vendor/status").status_code == 403
    forged = signed("GET", "/status", secret="guess")
    assert api_client.get("/api/v1/vendor/status", **forged).status_code == 403
    stale = signed("GET", "/status", ts=int(time.time()) - 3600)
    assert api_client.get("/api/v1/vendor/status", **stale).status_code == 403


@override_settings(VENDOR_SECRET="", VENDOR_PUBLIC_KEY=PUBLIC)
def test_no_secret_configured_refuses_everything(api_client, team):
    headers = signed("GET", "/status", secret="")
    assert api_client.get("/api/v1/vendor/status", **headers).status_code == 403


@HUB
def test_licence_is_stored_and_older_serials_refused(api_client, team):
    assert put_licence(api_client, team, licence_token(team, serial=2)).status_code == 200
    licence = TeamLicence.objects.get(team=team)
    assert (licence.serial, licence.account_id) == (2, "CON-0001")

    assert put_licence(api_client, team, licence_token(team, serial=2)).status_code == 200
    assert put_licence(api_client, team, licence_token(team, serial=1)).status_code == 409
    assert TeamLicence.objects.get(team=team).serial == 2


@HUB
def test_licence_signed_by_another_key_or_for_another_team_is_refused(api_client, team, user):
    forged = licence_token(team, key=Ed25519PrivateKey.generate())
    assert put_licence(api_client, team, forged).json()["error"] == "bad_signature"

    other = create_team(name="Other", created_by=user)
    assert put_licence(api_client, team, licence_token(other)).json()["error"] == "wrong_tenant"
    assert not TeamLicence.objects.exists()


# --- the paywall under BILLING_SOURCE="hub" ----------------------------------


def _store(team, **fields):
    from apps.vendor.services import store_licence

    return store_licence(team.pk, licence_token(team, **fields))


@HUB_ENFORCED
def test_new_team_rides_the_trial_then_expires(team):
    assert_team_active(team)
    assert entitlement(team)["status"] == "trial"

    Team.objects.filter(pk=team.pk).update(created_at=timezone.now() - timedelta(days=15))
    team.refresh_from_db()
    with pytest.raises(PaymentRequired):
        assert_team_active(team)


@HUB_ENFORCED
def test_paid_grace_and_expired(team):
    _store(team, valid_until=iso(timezone.now() + timedelta(days=10)))
    assert entitlement(team)["status"] == "active"
    assert entitlement(team)["account_id"] == "CON-0001"

    _store(team, serial=2, valid_until=iso(timezone.now() - timedelta(days=3)))
    assert_team_active(team)
    assert entitlement(team)["status"] == "grace"

    _store(team, serial=3, valid_until=iso(timezone.now() - timedelta(days=8)))
    with pytest.raises(PaymentRequired) as caught:
        assert_team_active(team)
    assert "CON-0001" in str(caught.value)


@HUB_ENFORCED
def test_suspended_team_is_walled_even_when_paid(team):
    _store(team, status="suspended", valid_until=iso(timezone.now() + timedelta(days=30)))
    with pytest.raises(PaymentRequired) as caught:
        assert_team_active(team)
    assert caught.value.code == "suspended"


@HUB_ENFORCED
def test_seat_limit_comes_from_the_plan_limits(team, user):
    _store(team, valid_until=iso(timezone.now() + timedelta(days=10)), limits={"seats": 2})
    add_member_by_phone(team=team, phone="+998901112233", role=Role.MEMBER, actor=user)
    with pytest.raises(SeatLimitReached):
        assert_seat_available(team)
    assert entitlement(team)["seats_available"] == 0


@HUB_ENFORCED
def test_no_seat_limit_means_unlimited(team):
    _store(team, valid_until=iso(timezone.now() + timedelta(days=10)))
    assert_seat_available(team, additional=50)
    assert entitlement(team)["seats"] is None


@HUB_ENFORCED
def test_tampered_row_does_not_keep_a_team_open(team):
    _store(team, valid_until=iso(timezone.now() - timedelta(days=30)))
    TeamLicence.objects.filter(team=team).update(valid_until=timezone.now() + timedelta(days=365))
    Team.objects.filter(pk=team.pk).update(created_at=timezone.now() - timedelta(days=60))
    team.refresh_from_db()
    # The row says paid, but the paywall decides from the signed token.
    licence = TeamLicence.objects.get(team=team)
    licence.token = licence.token[:-4] + "AAAA"
    licence.save()
    with pytest.raises(PaymentRequired):
        assert_team_active(team)


# --- shadow mode -------------------------------------------------------------


@override_settings(VENDOR_SECRET=SECRET, VENDOR_PUBLIC_KEY=PUBLIC, BILLING_ENFORCED=True)
def test_local_billing_still_decides_and_disagreement_is_logged(team, caplog):
    _store(team, valid_until=iso(timezone.now() + timedelta(days=10)))
    with pytest.raises(PaymentRequired):  # no local subscription: walled as before
        assert_team_active(team)
    assert "vendor shadow" in caplog.text
    assert entitlement(team)["source"] == "local"


# --- the account page: balance, top-ups and plans -------------------------

ACCOUNT_FIELDS = {
    "balance": 5_000_000,
    "price": 20_000_000,
    "period_months": 1,
    "plan_name": "Team",
    "payme": {
        "checkout_url": "https://checkout.paycom.uz",
        "merchant": "m1",
        "account_field": "id",
    },
    "click": {"pay_url": "https://my.click.uz/services/pay", "service_id": 7, "merchant_id": 9},
    "atmos": {"topup_url": "https://hub.example/atmos/CON-0001"},
    "switch_url": "https://hub.example/switch/abc",
    "plans": [
        {
            "code": "team",
            "name": "Team",
            "price": 20_000_000,
            "period_months": 1,
            "limits": {"seats": 5},
            "modules": [],
        },
        {
            "code": "pro",
            "name": "Pro",
            "price": 540_000_000,
            "period_months": 12,
            "limits": {},
            "modules": ["sms"],
        },
    ],
    "history": [
        {
            "at": "2026-11-01T00:00:00Z",
            "kind": "payment",
            "source": "payme",
            "amount": 25_000_000,
            "balance": 25_000_000,
            "note": "",
            "receipt_url": "https://hub.example/r/1.pdf",
        },
    ],
}


def account_url(team):
    return f"/api/v1/billing/teams/{team.pk}/hub/"


def store(team, **fields):
    TeamLicence.objects.create(
        team=team, serial=1, token=licence_token(team, **fields), status="active"
    )


@HUB_ENFORCED
def test_leader_sees_balance_top_ups_and_can_switch_plans(auth_client, team):
    store(team, **ACCOUNT_FIELDS)
    data = auth_client.get(account_url(team)).json()

    assert data["balance"] == 5_000_000 and data["account_id"] == "CON-0001"
    payme = data["pay_links"]["payme"]
    assert [row["periods"] for row in payme] == [1, 3, 6, 12]
    assert payme[2]["amount"] == 120_000_000
    decoded = base64.b64decode(payme[0]["url"].rsplit("/", 1)[1]).decode()
    assert decoded == "m=m1;ac.id=CON-0001;a=20000000;l=uz"
    assert "transaction_param=CON-0001" in data["pay_links"]["click"][0]["url"]
    assert "amount=200000.00" in data["pay_links"]["click"][0]["url"]
    assert data["pay_links"]["atmos"][0]["url"].endswith("?amount=20000000")
    assert data["topup_methods"] == ["payme", "click", "atmos"]

    plans = {plan["code"]: plan for plan in data["plans"]}
    # The plan already held is not offered as a switch; the other one is.
    assert plans["team"]["current"] and plans["team"]["switch_url"] is None
    assert plans["pro"]["switch_url"] == "https://hub.example/switch/abc?plan=pro"
    assert plans["pro"]["monthly_price"] == 45_000_000 and plans["pro"]["seats"] is None
    assert data["history"][0]["receipt_url"] == "https://hub.example/r/1.pdf"


@HUB_ENFORCED
def test_scheduled_downgrade_can_be_called_off_from_the_current_plan(auth_client, team):
    pending = {"code": "basic", "name": "Basic", "from": "2026-12-31T00:00:00Z"}
    store(team, **ACCOUNT_FIELDS, pending_plan=pending)
    data = auth_client.get(account_url(team)).json()
    assert data["pending_plan"]["starts"].startswith("2026-12-31")
    current = next(plan for plan in data["plans"] if plan["current"])
    assert current["switch_url"].endswith("?plan=team")


@HUB_ENFORCED
def test_providers_the_hub_leaves_out_get_no_links(auth_client, team):
    store(team, **{**ACCOUNT_FIELDS, "payme": None, "click": None})
    data = auth_client.get(account_url(team)).json()
    assert data["pay_links"]["payme"] == [] and data["pay_links"]["click"] == []
    assert data["topup_methods"] == ["atmos"]


@HUB_ENFORCED
def test_any_amount_top_up_link(auth_client, team):
    store(team, **ACCOUNT_FIELDS)
    url = account_url(team) + "pay-link/"
    response = auth_client.get(url, {"method": "payme", "amount": "150000", "lang": "ru"})
    assert response.status_code == 200
    decoded = base64.b64decode(response.json()["url"].rsplit("/", 1)[1]).decode()
    assert decoded == "m=m1;ac.id=CON-0001;a=15000000;l=ru"

    assert auth_client.get(url, {"method": "payme", "amount": "10"}).status_code == 400


@HUB_ENFORCED
def test_unavailable_method_is_refused(auth_client, team):
    store(team, **{**ACCOUNT_FIELDS, "click": None})
    response = auth_client.get(
        account_url(team) + "pay-link/", {"method": "click", "amount": "50000"}
    )
    assert response.status_code == 400


@HUB
def test_no_hub_account_while_local_billing_decides(auth_client, team):
    # Money paid into the hub would unlock nothing yet, so no way to pay it is offered.
    store(team, **ACCOUNT_FIELDS)
    assert auth_client.get(account_url(team)).status_code == 404


@HUB_ENFORCED
def test_member_cannot_read_the_account(api_client, team):
    from apps.users.models import User

    member = User.objects.create_user(phone="+998901110011")
    add_member_by_phone(team=team, phone=member.phone, role=Role.MEMBER, actor=team.created_by)
    store(team, **ACCOUNT_FIELDS)
    api_client.force_authenticate(member)
    assert api_client.get(account_url(team)).status_code == 403
