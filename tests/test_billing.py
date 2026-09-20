"""Billing: the paywall, the seat quota, and the webhook.

``BILLING_ENFORCED`` is off in the test settings so the rest of the suite does
not need a price list. Every test that cares about the wall turns it on
explicitly — a wall nothing ever runs against is not tested.
"""

from __future__ import annotations

import json
import time
from datetime import timedelta

import pytest
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.billing.gateways.manual import sign
from apps.billing.models import Invoice, Payment, Plan, Subscription, WebhookEvent
from apps.billing.money import Money
from apps.billing.services import (
    BillingError,
    PaymentRequired,
    apply_invoice,
    entitlement,
    mark_invoice_paid,
    purchase_seats,
    renew,
    subscribe,
    sweep_expired,
)
from apps.teams.models import Membership
from apps.teams.roles import Role
from apps.teams.services import add_member_by_phone, create_team

pytestmark = pytest.mark.django_db

ENFORCED = override_settings(BILLING_ENFORCED=True)
SECRET = "test-billing-secret"  # matches config.settings.test


# --- fixtures --------------------------------------------------------------


@pytest.fixture
def plan(db) -> Plan:
    """5 seats in the licence, then 45 000 a seat, monthly."""
    return Plan.objects.create(
        code="team",
        name="Team",
        currency="UZS",
        price=Money.from_major("290000", "UZS").amount,
        seat_price=Money.from_major("45000", "UZS").amount,
        included_seats=5,
        period=Plan.Period.MONTHLY,
    )


@pytest.fixture
def small_plan(db) -> Plan:
    """One seat, so the quota bites on the second person."""
    return Plan.objects.create(
        code="solo",
        name="Solo",
        currency="UZS",
        price=Money.from_major("100000", "UZS").amount,
        seat_price=Money.from_major("50000", "UZS").amount,
        included_seats=1,
        period=Plan.Period.MONTHLY,
    )


@pytest.fixture
def team(user):
    return create_team(name="Crew", created_by=user)


@pytest.fixture
def paid_team(team, plan, user):
    """A team on an active monthly licence with five seats."""
    invoice = subscribe(team=team, plan=plan, actor=user)
    mark_invoice_paid(invoice=invoice, gateway="manual", external_id="tx-setup")
    return team


# --- money -----------------------------------------------------------------


def test_money_parses_major_units_without_float_error():
    assert Money.from_major("290000.50", "UZS").amount == 29000050
    assert Money.from_major("0.1", "USD").amount == 10
    assert str(Money(29000050, "UZS")) == "290000.50 UZS"


def test_money_refuses_to_mix_currencies():
    with pytest.raises(ValueError):
        Money(100, "UZS") + Money(100, "USD")


def test_plan_prices_licence_plus_billable_seats(plan):
    # Five seats are included, so eight seats bill for three.
    assert plan.total_for(8).amount == plan.price + plan.seat_price * 3
    assert plan.total_for(3).amount == plan.price


# --- buying ----------------------------------------------------------------


def test_subscribing_grants_nothing_until_the_invoice_is_paid(team, plan, user):
    invoice = subscribe(team=team, plan=plan, actor=user)

    subscription = Subscription.objects.get(team=team)
    assert subscription.status == Subscription.Status.INCOMPLETE
    assert not subscription.is_usable
    assert invoice.status == Invoice.Status.OPEN
    assert invoice.total == plan.price


def test_paying_activates_the_subscription_and_grants_the_seats(team, plan, user):
    invoice = subscribe(team=team, plan=plan, seats=7, actor=user)
    assert invoice.total == plan.price + plan.seat_price * 2

    mark_invoice_paid(invoice=invoice, gateway="manual", external_id="tx-1")

    subscription = Subscription.objects.get(team=team)
    assert subscription.status == Subscription.Status.ACTIVE
    assert subscription.seats == 7
    assert subscription.is_usable
    assert subscription.current_period_end > timezone.now()


def test_applying_a_paid_invoice_twice_grants_the_seats_once(team, plan, user):
    invoice = subscribe(team=team, plan=plan, seats=7, actor=user)
    mark_invoice_paid(invoice=invoice, gateway="manual", external_id="tx-1")

    invoice.refresh_from_db()
    apply_invoice(invoice)
    apply_invoice(invoice)

    assert Subscription.objects.get(team=team).seats == 7


def test_a_second_licence_invoice_voids_the_first(team, plan, user):
    first = subscribe(team=team, plan=plan, actor=user)
    second = subscribe(team=team, plan=plan, seats=6, actor=user)

    first.refresh_from_db()
    assert first.status == Invoice.Status.VOID
    assert second.status == Invoice.Status.OPEN


def test_an_active_team_cannot_subscribe_again(paid_team, plan, user):
    with pytest.raises(BillingError) as exc:
        subscribe(team=paid_team, plan=plan, actor=user)
    assert exc.value.code == "already_subscribed"


def test_buying_seats_raises_an_invoice_for_the_delta_only(paid_team, plan, user):
    invoice = purchase_seats(team=paid_team, additional=3, actor=user)

    assert invoice.kind == Invoice.Kind.SEATS
    assert invoice.total == plan.seat_price * 3
    assert invoice.period_months == 0  # seats never move the period

    mark_invoice_paid(invoice=invoice, gateway="manual", external_id="tx-seats")
    assert Subscription.objects.get(team=paid_team).seats == 8


def test_renewing_early_adds_to_the_remaining_period(paid_team, user):
    subscription = Subscription.objects.get(team=paid_team)
    first_end = subscription.current_period_end

    invoice = renew(team=paid_team, actor=user)
    mark_invoice_paid(invoice=invoice, gateway="manual", external_id="tx-renew")

    subscription.refresh_from_db()
    # Roughly a further month on top, rather than a month from today.
    assert subscription.current_period_end > first_end + timedelta(days=27)


def test_a_zero_price_plan_is_granted_without_an_invoice_to_chase(team, user):
    free = Plan.objects.create(
        code="sponsored", name="Sponsored", price=0, seat_price=0, included_seats=10
    )
    invoice = subscribe(team=team, plan=free, actor=user)

    assert invoice.status == Invoice.Status.PAID
    assert Subscription.objects.get(team=team).is_usable


# --- the paywall -----------------------------------------------------------


@ENFORCED
def test_a_team_with_no_subscription_cannot_add_anyone(team, user):
    with pytest.raises(PaymentRequired) as exc:
        add_member_by_phone(team=team, phone="+998901112233", role=Role.MEMBER, actor=user)
    assert exc.value.code == "subscription_required"
    assert exc.value.http_status == 402


@ENFORCED
def test_a_paid_team_can_add_people_up_to_its_seat_count(paid_team, user):
    # Five seats: the leader plus four more.
    for n in range(4):
        add_member_by_phone(team=paid_team, phone=f"+99890111000{n}", role=Role.MEMBER, actor=user)

    with pytest.raises(PaymentRequired) as exc:
        add_member_by_phone(team=paid_team, phone="+998901119999", role=Role.MEMBER, actor=user)
    assert exc.value.code == "seat_limit_reached"


@ENFORCED
def test_a_pending_invite_reserves_a_seat(team, small_plan, user):
    invoice = subscribe(team=team, plan=small_plan, seats=2, actor=user)
    mark_invoice_paid(invoice=invoice, gateway="manual", external_id="tx-solo")

    # Leader plus one paid seat; one invite fills it.
    add_member_by_phone(team=team, phone="+998901112233", role=Role.MEMBER, actor=user)

    with pytest.raises(PaymentRequired):
        add_member_by_phone(team=team, phone="+998901114455", role=Role.MEMBER, actor=user)


@ENFORCED
def test_buying_seats_reopens_the_quota(paid_team, user):
    for n in range(4):
        add_member_by_phone(team=paid_team, phone=f"+99890222000{n}", role=Role.MEMBER, actor=user)

    invoice = purchase_seats(team=paid_team, additional=2, actor=user)
    mark_invoice_paid(invoice=invoice, gateway="manual", external_id="tx-more")

    membership = add_member_by_phone(
        team=paid_team, phone="+998902229999", role=Role.MEMBER, actor=user
    )
    assert "invite" in membership or "membership" in membership


@ENFORCED
def test_an_expired_subscription_closes_the_wall(paid_team, user):
    subscription = Subscription.objects.get(team=paid_team)
    subscription.current_period_end = timezone.now() - timedelta(days=30)
    subscription.status = Subscription.Status.EXPIRED
    subscription.save()

    with pytest.raises(PaymentRequired):
        add_member_by_phone(team=paid_team, phone="+998903331122", role=Role.MEMBER, actor=user)


@ENFORCED
def test_a_late_payment_still_works_during_the_grace_period(paid_team, user):
    subscription = Subscription.objects.get(team=paid_team)
    subscription.current_period_end = timezone.now() - timedelta(days=1)
    subscription.status = Subscription.Status.PAST_DUE
    subscription.save()

    assert subscription.is_usable
    add_member_by_phone(team=paid_team, phone="+998904441122", role=Role.MEMBER, actor=user)


@ENFORCED
def test_grace_runs_out(paid_team, user):
    subscription = Subscription.objects.get(team=paid_team)
    subscription.current_period_end = timezone.now() - timedelta(days=10)
    subscription.status = Subscription.Status.PAST_DUE
    subscription.save()

    assert not subscription.is_usable


def test_the_wall_is_off_when_billing_is_not_enforced(team, user):
    """The escape hatch works: no plans, no subscription, everything allowed."""
    add_member_by_phone(team=team, phone="+998905551122", role=Role.MEMBER, actor=user)
    assert entitlement(team)["active"] is True


# --- trial provisioning ----------------------------------------------------


def test_a_new_team_gets_the_default_plans_trial(db, user):
    Plan.objects.create(
        code="trial",
        name="Trial",
        price=0,
        seat_price=0,
        included_seats=3,
        trial_days=14,
        is_default=True,
    )
    team = create_team(name="Trialists", created_by=user)

    subscription = Subscription.objects.get(team=team)
    assert subscription.status == Subscription.Status.TRIALING
    assert subscription.is_usable
    assert subscription.seats == 3


def test_a_new_team_gets_nothing_when_there_is_no_default_plan(team):
    assert not Subscription.objects.filter(team=team).exists()


# --- the sweep -------------------------------------------------------------


def test_sweep_moves_lapsed_subscriptions_along(paid_team):
    subscription = Subscription.objects.get(team=paid_team)
    subscription.current_period_end = timezone.now() - timedelta(days=1)
    subscription.save()

    sweep_expired()
    subscription.refresh_from_db()
    assert subscription.status == Subscription.Status.PAST_DUE

    subscription.current_period_end = timezone.now() - timedelta(days=30)
    subscription.save()
    sweep_expired()
    subscription.refresh_from_db()
    assert subscription.status == Subscription.Status.EXPIRED


# --- the webhook -----------------------------------------------------------


def _webhook(client, payload: dict, *, secret: str = SECRET, timestamp: int | None = None):
    body = json.dumps(payload).encode()
    timestamp = int(time.time()) if timestamp is None else timestamp
    return client.post(
        reverse("billing:webhook", args=["manual"]),
        data=body,
        content_type="application/json",
        HTTP_X_BILLING_TIMESTAMP=str(timestamp),
        HTTP_X_BILLING_SIGNATURE=sign(body, timestamp, secret),
    )


def _payload(invoice: Invoice, **overrides) -> dict:
    payload = {
        "event_id": "evt-1",
        "type": "payment.succeeded",
        "invoice": invoice.number,
        "external_id": "tx-hook-1",
        "amount": invoice.total,
        "currency": invoice.currency,
    }
    payload.update(overrides)
    return payload


def test_a_signed_callback_settles_the_invoice(api_client, team, plan, user):
    invoice = subscribe(team=team, plan=plan, actor=user)

    response = _webhook(api_client, _payload(invoice))

    assert response.status_code == 200, response.data
    invoice.refresh_from_db()
    assert invoice.status == Invoice.Status.PAID
    assert Subscription.objects.get(team=team).is_usable
    assert Payment.objects.filter(external_id="tx-hook-1", status="paid").count() == 1


def test_redelivery_of_the_same_event_changes_nothing(api_client, team, plan, user):
    invoice = subscribe(team=team, plan=plan, seats=8, actor=user)

    first = _webhook(api_client, _payload(invoice))
    second = _webhook(api_client, _payload(invoice))

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.data["result"] == "duplicate"
    assert Subscription.objects.get(team=team).seats == 8  # not 11
    assert Payment.objects.filter(invoice=invoice).count() == 1


def test_an_unsigned_callback_is_refused(api_client, team, plan, user):
    invoice = subscribe(team=team, plan=plan, actor=user)

    response = api_client.post(
        reverse("billing:webhook", args=["manual"]),
        data=json.dumps(_payload(invoice)),
        content_type="application/json",
    )

    assert response.status_code == 401
    invoice.refresh_from_db()
    assert invoice.status == Invoice.Status.OPEN


def test_a_forged_signature_is_refused(api_client, team, plan, user):
    invoice = subscribe(team=team, plan=plan, actor=user)

    response = _webhook(api_client, _payload(invoice), secret="not-the-secret")

    assert response.status_code == 401
    assert not WebhookEvent.objects.exists()


def test_a_stale_callback_is_refused(api_client, team, plan, user):
    """A captured request must not be replayable an hour later."""
    invoice = subscribe(team=team, plan=plan, actor=user)

    response = _webhook(api_client, _payload(invoice), timestamp=int(time.time()) - 3600)

    assert response.status_code == 401


def test_an_underpayment_does_not_open_the_gate(api_client, team, plan, user):
    invoice = subscribe(team=team, plan=plan, actor=user)

    response = _webhook(api_client, _payload(invoice, amount=invoice.total - 1))

    assert response.status_code == 400
    assert response.data["error"]["code"] == "amount_mismatch"
    invoice.refresh_from_db()
    assert invoice.status == Invoice.Status.OPEN
    # The refusal is on record, which is the point of storing events first.
    assert WebhookEvent.objects.get().status == WebhookEvent.Status.FAILED


def test_a_callback_for_an_unknown_invoice_is_refused_and_logged(api_client, db):
    response = _webhook(
        api_client,
        {"event_id": "evt-x", "type": "payment.succeeded", "invoice": "INV-nope"},
    )

    assert response.status_code == 400
    assert response.data["error"]["code"] == "invoice_not_found"
    assert WebhookEvent.objects.get().status == WebhookEvent.Status.FAILED


def test_an_unknown_gateway_is_a_404(api_client, db):
    response = api_client.post(
        reverse("billing:webhook", args=["moonbeam"]), data={}, format="json"
    )
    assert response.status_code == 404


def test_an_event_type_we_do_not_act_on_is_stored_and_ignored(api_client, team, plan, user):
    invoice = subscribe(team=team, plan=plan, actor=user)

    response = _webhook(api_client, _payload(invoice, type="invoice.viewed"))

    assert response.status_code == 200
    assert response.data["result"] == "ignored"
    invoice.refresh_from_db()
    assert invoice.status == Invoice.Status.OPEN


def test_a_failed_payment_is_recorded_without_granting_anything(api_client, team, plan, user):
    invoice = subscribe(team=team, plan=plan, actor=user)

    response = _webhook(
        api_client, _payload(invoice, type="payment.failed", reason="insufficient funds")
    )

    assert response.status_code == 200
    invoice.refresh_from_db()
    assert invoice.status == Invoice.Status.OPEN
    assert Payment.objects.get().status == Payment.Status.FAILED
    assert not Subscription.objects.get(team=team).is_usable


@override_settings(BILLING_WEBHOOK_SECRET="")
def test_the_webhook_refuses_everything_when_no_secret_is_configured(api_client, db):
    response = api_client.post(
        reverse("billing:webhook", args=["manual"]),
        data=json.dumps({"event_id": "e", "type": "payment.succeeded", "invoice": "x"}),
        content_type="application/json",
        HTTP_X_BILLING_TIMESTAMP=str(int(time.time())),
        HTTP_X_BILLING_SIGNATURE="sha256=whatever",
    )
    assert response.status_code == 401


# --- the API ---------------------------------------------------------------


def test_plans_are_listed_with_prices_in_minor_units(auth_client, plan):
    response = auth_client.get(reverse("billing:plan-list"))

    assert response.status_code == 200
    body = response.data[0]
    assert body["code"] == "team"
    assert body["price"] == plan.price
    assert body["price_display"] == "290000.00 UZS"


def test_the_leader_can_buy_a_licence_through_the_api(auth_client, team, plan):
    response = auth_client.post(
        reverse("billing:subscription", args=[team.pk]), {"plan": "team", "seats": 6}
    )

    assert response.status_code == 201, response.data
    assert response.data["invoice"]["status"] == "open"
    assert response.data["checkout"]["gateway"] == "manual"
    assert response.data["checkout"]["instructions"]
    assert response.data["subscription"]["status"] == "incomplete"


def test_a_member_cannot_see_or_spend_the_teams_money(api_client, paid_team, user, db):
    from django.contrib.auth import get_user_model

    member = get_user_model().objects.create_user(phone="+998909998877")
    Membership.objects.create(team=paid_team, user=member, role=Role.MEMBER)
    api_client.force_authenticate(user=member)

    assert api_client.get(reverse("billing:subscription", args=[paid_team.pk])).status_code == 403
    assert (
        api_client.post(
            reverse("billing:seats", args=[paid_team.pk]), {"additional": 1}
        ).status_code
        == 403
    )


def test_a_member_can_still_see_whether_the_team_is_paid_up(api_client, paid_team, db):
    from django.contrib.auth import get_user_model

    member = get_user_model().objects.create_user(phone="+998909998866")
    Membership.objects.create(team=paid_team, user=member, role=Role.MEMBER)
    api_client.force_authenticate(user=member)

    response = api_client.get(reverse("billing:entitlement", args=[paid_team.pk]))

    assert response.status_code == 200
    assert response.data["active"] is True
    assert response.data["seats"] == 5


def test_an_outsider_gets_a_404_not_a_403(api_client, paid_team, db):
    from django.contrib.auth import get_user_model

    outsider = get_user_model().objects.create_user(phone="+998907776655")
    api_client.force_authenticate(user=outsider)

    response = api_client.get(reverse("billing:subscription", args=[paid_team.pk]))
    assert response.status_code == 404


@ENFORCED
def test_adding_a_member_over_quota_answers_402_through_the_api(auth_client, paid_team, user):
    url = reverse("teams:member-list", args=[paid_team.pk])
    for n in range(4):
        assert auth_client.post(url, {"phone": f"+99890333000{n}"}).status_code in (201, 202)

    response = auth_client.post(url, {"phone": "+998903339999"})

    assert response.status_code == 402
    assert response.data["error"]["code"] == "seat_limit_reached"


@ENFORCED
def test_the_paywall_never_blocks_paying_it(auth_client, team, plan):
    """An unsubscribed team must still be able to reach the buy endpoint."""
    assert auth_client.get(reverse("billing:entitlement", args=[team.pk])).status_code == 200
    assert (
        auth_client.post(
            reverse("billing:subscription", args=[team.pk]), {"plan": "team"}
        ).status_code
        == 201
    )


def test_invoices_are_listed_for_the_leader(auth_client, team, plan, user):
    subscribe(team=team, plan=plan, actor=user)

    response = auth_client.get(reverse("billing:invoice-list", args=[team.pk]))

    assert response.status_code == 200
    assert len(response.data) == 1
    assert response.data[0]["lines"][0]["kind"] == "licence"


def test_cancelling_keeps_the_period_that_was_paid_for(auth_client, paid_team):
    response = auth_client.delete(
        reverse("billing:subscription", args=[paid_team.pk]), {"at_period_end": True}
    )

    assert response.status_code == 200
    assert response.data["cancel_at_period_end"] is True
    assert Subscription.objects.get(team=paid_team).is_usable


# --- the paywall permission ------------------------------------------------


@ENFORCED
def test_an_unsubscribed_team_cannot_be_edited(auth_client, team):
    response = auth_client.patch(reverse("teams:team-detail", args=[team.pk]), {"name": "Renamed"})

    assert response.status_code == 402
    assert response.data["error"]["code"] == "subscription_required"


@ENFORCED
def test_a_walled_team_can_still_be_read(auth_client, team):
    """The wall is a gate, not a trap: a lapsed team must still see itself."""
    assert auth_client.get(reverse("teams:team-detail", args=[team.pk])).status_code == 200
    assert auth_client.get(reverse("teams:member-list", args=[team.pk])).status_code == 200


@ENFORCED
def test_a_walled_team_can_still_wind_itself_down(auth_client, team, user):
    """Removing people and deleting the team are outside the wall."""
    add_member = reverse("teams:member-list", args=[team.pk])
    assert auth_client.post(add_member, {"phone": "+998906660011"}).status_code == 402

    assert auth_client.delete(reverse("teams:team-detail", args=[team.pk])).status_code == 204


@ENFORCED
def test_an_expired_team_cannot_be_edited_but_a_paid_one_can(auth_client, paid_team):
    url = reverse("teams:team-detail", args=[paid_team.pk])
    assert auth_client.patch(url, {"name": "Still Paying"}).status_code == 200

    subscription = Subscription.objects.get(team=paid_team)
    subscription.status = Subscription.Status.EXPIRED
    subscription.current_period_end = timezone.now() - timedelta(days=60)
    subscription.save()

    response = auth_client.patch(url, {"name": "Lapsed"})
    assert response.status_code == 402
    assert response.data["error"]["code"] == "expired"


@ENFORCED
def test_revoking_an_invite_is_allowed_while_walled(auth_client, team, small_plan, user):
    """Otherwise a team out of seats could not free the ones invites reserve."""
    invoice = subscribe(team=team, plan=small_plan, seats=2, actor=user)
    mark_invoice_paid(invoice=invoice, gateway="manual", external_id="tx-revoke")
    auth_client.post(reverse("teams:member-list", args=[team.pk]), {"phone": "+998907770011"})

    subscription = Subscription.objects.get(team=team)
    subscription.status = Subscription.Status.EXPIRED
    subscription.current_period_end = timezone.now() - timedelta(days=60)
    subscription.save()

    invite = team.invites.get()
    response = auth_client.delete(reverse("teams:invite-detail", args=[team.pk, invite.pk]))
    assert response.status_code == 204


# --- the remaining endpoints -----------------------------------------------


def test_renewing_through_the_api_returns_an_invoice_and_a_checkout(auth_client, paid_team):
    response = auth_client.post(reverse("billing:renew", args=[paid_team.pk]))

    assert response.status_code == 201, response.data
    assert response.data["invoice"]["kind"] == "renewal"
    assert response.data["invoice"]["period_months"] == 1
    assert response.data["checkout"]["invoice_number"] == response.data["invoice"]["number"]


def test_a_lifetime_licence_cannot_be_renewed(auth_client, team, user):
    forever = Plan.objects.create(
        code="forever",
        name="Forever",
        price=1,
        seat_price=0,
        included_seats=5,
        period=Plan.Period.LIFETIME,
    )
    invoice = subscribe(team=team, plan=forever, actor=user)
    mark_invoice_paid(invoice=invoice, gateway="manual", external_id="tx-forever")

    subscription = Subscription.objects.get(team=team)
    assert subscription.current_period_end is None
    assert subscription.is_usable

    response = auth_client.post(reverse("billing:renew", args=[team.pk]))
    assert response.status_code == 400
    assert response.data["error"]["code"] == "not_renewable"


def test_resuming_undoes_a_pending_cancellation(auth_client, paid_team):
    auth_client.delete(
        reverse("billing:subscription", args=[paid_team.pk]), {"at_period_end": True}
    )

    response = auth_client.post(reverse("billing:resume", args=[paid_team.pk]))

    assert response.status_code == 200
    assert response.data["cancel_at_period_end"] is False


def test_resuming_a_subscription_that_is_not_stopping_is_refused(auth_client, paid_team):
    response = auth_client.post(reverse("billing:resume", args=[paid_team.pk]))
    assert response.status_code == 400
    assert response.data["error"]["code"] == "not_canceling"


def test_an_open_invoice_can_be_checked_out_again(auth_client, team, plan, user):
    invoice = subscribe(team=team, plan=plan, actor=user)

    response = auth_client.post(reverse("billing:invoice-checkout", args=[team.pk, invoice.pk]))

    assert response.status_code == 200
    assert response.data["amount"] == invoice.total
    assert response.data["details"]["reference"] == invoice.number


def test_a_paid_invoice_cannot_be_checked_out(auth_client, paid_team):
    invoice = Invoice.objects.get(subscription__team=paid_team)

    response = auth_client.post(
        reverse("billing:invoice-checkout", args=[paid_team.pk, invoice.pk])
    )

    assert response.status_code == 400
    assert response.data["error"]["code"] == "invoice_not_open"


def test_buying_a_plan_that_is_not_on_sale_is_a_404(auth_client, team):
    response = auth_client.post(
        reverse("billing:subscription", args=[team.pk]), {"plan": "imaginary"}
    )
    assert response.status_code == 404
    assert response.data["error"]["code"] == "plan_not_found"


def test_a_team_with_no_subscription_reads_as_204(auth_client, team):
    assert auth_client.get(reverse("billing:subscription", args=[team.pk])).status_code == 204


def test_seats_cannot_be_bought_before_a_licence(auth_client, team):
    response = auth_client.post(reverse("billing:seats", args=[team.pk]), {"additional": 2})
    assert response.status_code == 402
    assert response.data["error"]["code"] == "subscription_required"


def test_a_plan_that_does_not_sell_seats_says_so(auth_client, team, user):
    flat = Plan.objects.create(code="flat", name="Flat", price=100, seat_price=0, included_seats=50)
    invoice = subscribe(team=team, plan=flat, actor=user)
    mark_invoice_paid(invoice=invoice, gateway="manual", external_id="tx-flat")

    response = auth_client.post(reverse("billing:seats", args=[team.pk]), {"additional": 1})
    assert response.status_code == 400
    assert response.data["error"]["code"] == "seats_not_sold"


def test_a_plans_seat_ceiling_is_enforced(team, small_plan, user):
    small_plan.max_seats = 3
    small_plan.save()

    with pytest.raises(BillingError) as exc:
        subscribe(team=team, plan=small_plan, seats=4, actor=user)
    assert exc.value.code == "plan_seat_ceiling"
