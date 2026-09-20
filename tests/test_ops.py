"""The operator console's API.

Two things matter most here, and they pull in opposite directions: it must show
an operator everything across every tenant, and it must show a tenant nothing.
So every endpoint is checked for staff-only access, and the interesting reads
are checked for the arithmetic an operator would otherwise have to trust.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.billing.models import Invoice, Payment, Plan, Subscription, WebhookEvent
from apps.billing.services import mark_invoice_paid, purchase_seats, subscribe
from apps.ops import metrics
from apps.teams.models import Invite, Membership, Team
from apps.teams.services import add_member_by_phone, create_team

pytestmark = pytest.mark.django_db

User = get_user_model()


# --- fixtures --------------------------------------------------------------


@pytest.fixture
def staff(db):
    return User.objects.create_user(phone="+998900000001", is_staff=True)


@pytest.fixture
def ops_client(api_client, staff):
    api_client.force_authenticate(user=staff)
    return api_client


@pytest.fixture
def monthly_plan(db):
    return Plan.objects.create(
        code="team",
        name="Team",
        currency="UZS",
        price=29_000_000,
        seat_price=4_500_000,
        included_seats=5,
        period=Plan.Period.MONTHLY,
    )


@pytest.fixture
def yearly_plan(db):
    return Plan.objects.create(
        code="team-yearly",
        name="Team (yearly)",
        currency="UZS",
        price=120_000_000,
        seat_price=0,
        included_seats=5,
        period=Plan.Period.YEARLY,
    )


def _paid_team(user, plan, seats=None, name="Crew"):
    team = create_team(name=name, created_by=user)
    invoice = subscribe(team=team, plan=plan, seats=seats, actor=user)
    mark_invoice_paid(invoice=invoice, gateway="manual", external_id=f"tx-{team.pk}")
    return team


# --- access ----------------------------------------------------------------

OPS_READS = [
    "ops:overview",
    "ops:revenue",
    "ops:subscription-list",
    "ops:invoice-list",
    "ops:plan-list",
    "ops:webhook-list",
    "ops:user-list",
    "ops:access-request-list",
]


@pytest.mark.parametrize("route", OPS_READS)
def test_a_normal_user_cannot_read_the_console(auth_client, route):
    """A tenant must not be able to see other tenants' billing."""
    assert auth_client.get(reverse(route)).status_code == 403


@pytest.mark.parametrize("route", OPS_READS)
def test_an_anonymous_caller_cannot_read_the_console(api_client, route):
    assert api_client.get(reverse(route)).status_code in (401, 403)


def test_a_team_leader_is_not_an_operator(api_client, user, monthly_plan):
    """Leading a team is not the same as running the business."""
    _paid_team(user, monthly_plan)
    api_client.force_authenticate(user=user)
    assert api_client.get(reverse("ops:subscription-list")).status_code == 403


def test_staff_can_read_the_console(ops_client):
    assert ops_client.get(reverse("ops:overview")).status_code == 200


def test_is_staff_is_reported_to_the_client(api_client, staff, user):
    """The console is hidden client-side on this flag; the API re-checks it."""
    api_client.force_authenticate(user=staff)
    assert api_client.get(reverse("users:me")).data["is_staff"] is True

    api_client.force_authenticate(user=user)
    assert api_client.get(reverse("users:me")).data["is_staff"] is False


def test_is_staff_cannot_be_granted_through_the_profile(auth_client, user):
    """Otherwise the console would be one PATCH away for anybody."""
    response = auth_client.patch(reverse("users:me"), {"is_staff": True})
    assert response.status_code == 200
    user.refresh_from_db()
    assert user.is_staff is False


# --- overview --------------------------------------------------------------


def test_mrr_counts_only_active_subscriptions(ops_client, user, monthly_plan):
    _paid_team(user, monthly_plan, seats=7, name="Paying")

    other = User.objects.create_user(phone="+998900000002")
    unpaid = create_team(name="Not paying", created_by=other)
    subscribe(team=unpaid, plan=monthly_plan, actor=other)  # invoice never settled

    body = ops_client.get(reverse("ops:overview")).data
    expected = monthly_plan.price + monthly_plan.seat_price * 2
    assert body["mrr"] == [{"currency": "UZS", "amount": expected, "display": "380000.00 UZS"}]
    assert body["subscriptions"]["by_status"]["active"] == 1
    assert body["subscriptions"]["by_status"]["incomplete"] == 1


def test_a_yearly_licence_is_spread_across_the_year(ops_client, user, yearly_plan):
    _paid_team(user, yearly_plan)
    body = ops_client.get(reverse("ops:overview")).data
    assert body["mrr"][0]["amount"] == yearly_plan.price // 12


def test_a_lifetime_licence_contributes_no_recurring_revenue(ops_client, user):
    forever = Plan.objects.create(
        code="forever",
        name="Forever",
        currency="UZS",
        price=50_000_000,
        included_seats=5,
        period=Plan.Period.LIFETIME,
    )
    _paid_team(user, forever)

    body = ops_client.get(reverse("ops:overview")).data
    assert body["mrr"] == []
    # It still shows as collected: the money did arrive.
    assert body["collected_this_month"][0]["amount"] == 50_000_000


def test_currencies_are_never_added_together(ops_client, user, monthly_plan):
    dollars = Plan.objects.create(
        code="usd", name="USD plan", currency="USD", price=9_900, included_seats=5
    )
    _paid_team(user, monthly_plan, name="Sums")
    other = User.objects.create_user(phone="+998900000003")
    _paid_team(other, dollars, name="Dollars")

    body = ops_client.get(reverse("ops:overview")).data
    assert [row["currency"] for row in body["mrr"]] == ["USD", "UZS"]
    assert {row["currency"]: row["amount"] for row in body["mrr"]} == {
        "USD": 9_900,
        "UZS": monthly_plan.price,
    }


def test_outstanding_is_what_has_been_invoiced_and_not_paid(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan)
    purchase_seats(team=team, additional=2, actor=user)  # left unpaid

    body = ops_client.get(reverse("ops:overview")).data
    assert body["outstanding"][0]["amount"] == monthly_plan.seat_price * 2


def test_idle_seats_are_what_the_customer_paid_for_and_is_not_using(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan, seats=8)
    add_member_by_phone(team=team, phone="+998911112233", role="member", actor=user)

    body = ops_client.get(reverse("ops:overview")).data
    # Leader + one held invite against eight paid seats.
    assert body["seats"] == {"sold": 8, "used": 2, "idle": 6}


def test_attention_lists_what_needs_chasing(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan)
    subscription = Subscription.objects.get(team=team)
    subscription.status = Subscription.Status.PAST_DUE
    subscription.save(update_fields=["status"])

    Invoice.objects.filter(subscription=subscription).update(
        status=Invoice.Status.OPEN, due_at=timezone.now() - timedelta(days=2)
    )
    WebhookEvent.objects.create(gateway="manual", event_id="e1", status=WebhookEvent.Status.FAILED)

    body = ops_client.get(reverse("ops:overview")).data["attention"]
    assert body["overdue_invoices"] == 1
    assert body["past_due_subscriptions"] == 1
    assert body["failed_webhooks"] == 1


def test_revenue_is_reported_by_month(ops_client, user, monthly_plan):
    _paid_team(user, monthly_plan)
    rows = ops_client.get(reverse("ops:revenue"), {"months": 3}).data
    assert len(rows) == 3
    assert rows[-1]["month"] == timezone.now().strftime("%Y-%m")
    assert rows[-1]["collected"][0]["amount"] == monthly_plan.price


# --- subscriptions ---------------------------------------------------------


def test_the_subscription_list_shows_every_tenant(ops_client, user, monthly_plan):
    _paid_team(user, monthly_plan, name="One")
    other = User.objects.create_user(phone="+998900000004")
    _paid_team(other, monthly_plan, name="Two")

    body = ops_client.get(reverse("ops:subscription-list")).data
    assert body["count"] == 2
    assert {row["team"]["name"] for row in body["results"]} == {"One", "Two"}


def test_seats_used_counts_members_and_held_invites(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan, seats=6)
    add_member_by_phone(team=team, phone="+998911110001", role="member", actor=user)
    add_member_by_phone(team=team, phone="+998911110002", role="member", actor=user)

    row = ops_client.get(reverse("ops:subscription-list")).data["results"][0]
    assert row["seats"] == 6
    assert row["seats_used"] == 3  # leader + two held invites
    assert row["seats_idle"] == 3


def test_the_list_carries_the_leader_so_an_operator_can_call_them(ops_client, user, monthly_plan):
    _paid_team(user, monthly_plan)
    row = ops_client.get(reverse("ops:subscription-list")).data["results"][0]
    assert row["leader_phone"] == user.phone


def test_subscriptions_can_be_filtered_by_status(ops_client, user, monthly_plan):
    _paid_team(user, monthly_plan, name="Active one")
    other = User.objects.create_user(phone="+998900000005")
    unpaid = create_team(name="Unpaid", created_by=other)
    subscribe(team=unpaid, plan=monthly_plan, actor=other)

    body = ops_client.get(reverse("ops:subscription-list"), {"status": "active"}).data
    assert body["count"] == 1
    assert body["results"][0]["team"]["name"] == "Active one"


def test_subscriptions_can_be_searched_by_team_name(ops_client, user, monthly_plan):
    _paid_team(user, monthly_plan, name="Brigade 7")
    other = User.objects.create_user(phone="+998900000006")
    _paid_team(other, monthly_plan, name="Foundations")

    body = ops_client.get(reverse("ops:subscription-list"), {"search": "brigade"}).data
    assert body["count"] == 1


def test_listing_subscriptions_does_not_scale_its_queries_with_rows(
    ops_client, user, monthly_plan, django_assert_max_num_queries
):
    """The seat count and leader lookup are per-row properties; both are
    annotated or prefetched, so ten tenants cost the same as one."""
    for n in range(10):
        owner = User.objects.create_user(phone=f"+99890100{n:04d}")
        _paid_team(owner, monthly_plan, name=f"Team {n}")

    with django_assert_max_num_queries(10):
        assert ops_client.get(reverse("ops:subscription-list")).data["count"] == 10


# --- licence management ----------------------------------------------------


def test_the_subscription_detail_is_available(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan)
    subscription = Subscription.objects.get(team=team)

    body = ops_client.get(reverse("ops:subscription-detail", args=[subscription.pk])).data
    assert body["team"]["name"] == "Crew"
    assert body["plan_code"] == "team"


def test_an_operator_can_change_the_plan(ops_client, user, monthly_plan, yearly_plan):
    team = _paid_team(user, monthly_plan, seats=6)
    subscription = Subscription.objects.get(team=team)
    before = subscription.current_period_end

    response = ops_client.post(
        reverse("ops:subscription-change-plan", args=[subscription.pk]),
        {"plan": "team-yearly"},
    )

    assert response.status_code == 200, response.data
    assert response.data["plan_code"] == "team-yearly"
    subscription.refresh_from_db()
    assert subscription.plan == yearly_plan
    # A plan decides entitlement, not how long has been paid for.
    assert subscription.current_period_end == before


def test_changing_to_a_plan_that_is_off_sale_is_refused(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan)
    subscription = Subscription.objects.get(team=team)
    monthly_plan.is_active = False
    monthly_plan.save(update_fields=["is_active"])

    response = ops_client.post(
        reverse("ops:subscription-change-plan", args=[subscription.pk]),
        {"plan": "team"},
    )

    assert response.status_code == 400
    assert response.data["error"]["code"] == "plan_inactive"


def test_an_operator_can_set_the_seat_quota(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan, seats=5)
    subscription = Subscription.objects.get(team=team)

    response = ops_client.post(
        reverse("ops:subscription-set-seats", args=[subscription.pk]), {"seats": 9}
    )

    assert response.status_code == 200, response.data
    assert response.data["seats"] == 9


def test_the_quota_cannot_fall_below_the_seats_in_use(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan, seats=5)
    add_member_by_phone(team=team, phone="+998911110001", role="member", actor=user)
    subscription = Subscription.objects.get(team=team)

    response = ops_client.post(
        reverse("ops:subscription-set-seats", args=[subscription.pk]), {"seats": 1}
    )

    assert response.status_code == 400
    assert response.data["error"]["code"] == "seats_in_use"
    subscription.refresh_from_db()
    assert subscription.seats == 5


def test_an_operator_can_extend_a_lapsed_licence(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan)
    Subscription.objects.filter(team=team).update(
        status=Subscription.Status.EXPIRED,
        current_period_end=timezone.now() - timedelta(days=10),
    )
    subscription = Subscription.objects.get(team=team)

    response = ops_client.post(
        reverse("ops:subscription-extend", args=[subscription.pk]), {"months": 2}
    )

    assert response.status_code == 200, response.data
    subscription.refresh_from_db()
    # Granting access to a lapsed team is the point, so it becomes usable.
    assert subscription.status == Subscription.Status.ACTIVE
    assert subscription.current_period_end > timezone.now()


def test_a_lifetime_licence_has_no_period_to_extend(ops_client, user):
    forever = Plan.objects.create(
        code="forever",
        name="Forever",
        currency="UZS",
        price=50_000_000,
        included_seats=5,
        period=Plan.Period.LIFETIME,
    )
    team = _paid_team(user, forever)
    subscription = Subscription.objects.get(team=team)

    response = ops_client.post(
        reverse("ops:subscription-extend", args=[subscription.pk]), {"months": 1}
    )

    assert response.status_code == 400
    assert response.data["error"]["code"] == "not_extendable"


def test_an_operator_can_schedule_a_cancellation_and_resume_it(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan)
    subscription = Subscription.objects.get(team=team)

    assert (
        ops_client.post(reverse("ops:subscription-cancel", args=[subscription.pk])).status_code
        == 200
    )
    subscription.refresh_from_db()
    assert subscription.cancel_at_period_end is True

    assert (
        ops_client.post(reverse("ops:subscription-resume", args=[subscription.pk])).status_code
        == 200
    )
    subscription.refresh_from_db()
    assert subscription.cancel_at_period_end is False


def test_a_normal_user_cannot_manage_a_licence(auth_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan)
    subscription = Subscription.objects.get(team=team)

    assert (
        auth_client.post(reverse("ops:subscription-cancel", args=[subscription.pk])).status_code
        == 403
    )


# --- invoices --------------------------------------------------------------


def test_settling_an_invoice_grants_the_entitlement(ops_client, user, monthly_plan, staff):
    team = _paid_team(user, monthly_plan)
    invoice = purchase_seats(team=team, additional=3, actor=user)

    response = ops_client.post(
        reverse("ops:invoice-settle", args=[invoice.pk]), {"reference": "BANK-77"}
    )

    assert response.status_code == 200, response.data
    assert response.data["status"] == "paid"
    assert response.data["settled_by"] == "manual"
    assert Subscription.objects.get(team=team).seats == 8

    payment = Payment.objects.get(external_id=f"ops:{invoice.number}")
    # Who confirmed it and against what bank reference — this is the audit trail.
    assert payment.payload["by"] == str(staff.pk)
    assert payment.payload["reference"] == "BANK-77"


def test_settling_twice_grants_once(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan)
    invoice = purchase_seats(team=team, additional=3, actor=user)
    url = reverse("ops:invoice-settle", args=[invoice.pk])

    assert ops_client.post(url, {}).status_code == 200
    second = ops_client.post(url, {})

    assert second.status_code == 400
    assert second.data["error"]["code"] == "invoice_not_open"
    assert Subscription.objects.get(team=team).seats == 8
    assert Payment.objects.filter(invoice=invoice).count() == 1


def test_a_normal_user_cannot_settle_an_invoice(api_client, user, monthly_plan):
    """The obvious attack: pay for nothing by calling the operator's endpoint."""
    team = _paid_team(user, monthly_plan)
    invoice = purchase_seats(team=team, additional=50, actor=user)
    api_client.force_authenticate(user=user)

    assert api_client.post(reverse("ops:invoice-settle", args=[invoice.pk])).status_code == 403
    invoice.refresh_from_db()
    assert invoice.status == Invoice.Status.OPEN
    assert Subscription.objects.get(team=team).seats == 5


def test_voiding_an_invoice_writes_it_off(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan)
    invoice = purchase_seats(team=team, additional=2, actor=user)

    response = ops_client.post(reverse("ops:invoice-void", args=[invoice.pk]))

    assert response.status_code == 200
    assert response.data["status"] == "void"
    assert Subscription.objects.get(team=team).seats == 5


def test_a_paid_invoice_cannot_be_voided(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan)
    invoice = Invoice.objects.get(subscription__team=team)

    response = ops_client.post(reverse("ops:invoice-void", args=[invoice.pk]))
    assert response.status_code == 400
    assert response.data["error"]["code"] == "already_paid"


def test_overdue_invoices_can_be_singled_out(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan)
    late = purchase_seats(team=team, additional=1, actor=user)
    Invoice.objects.filter(pk=late.pk).update(due_at=timezone.now() - timedelta(days=3))
    purchase_seats(team=team, additional=1, actor=user)  # not yet due

    body = ops_client.get(reverse("ops:invoice-list"), {"overdue": "true"}).data
    assert body["count"] == 1
    assert body["results"][0]["number"] == late.number
    assert body["results"][0]["is_overdue"] is True


def test_invoices_can_be_searched_by_number(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan)
    invoice = purchase_seats(team=team, additional=1, actor=user)

    body = ops_client.get(reverse("ops:invoice-list"), {"search": invoice.number}).data
    assert body["count"] == 1


# --- plans -----------------------------------------------------------------


def test_a_price_can_be_changed(ops_client, monthly_plan):
    response = ops_client.patch(reverse("ops:plan-detail", args=["team"]), {"price": 35_000_000})

    assert response.status_code == 200
    monthly_plan.refresh_from_db()
    assert monthly_plan.price == 35_000_000
    assert response.data["price_display"] == "350000.00 UZS"


def test_changing_a_price_does_not_touch_an_existing_subscription(ops_client, user, monthly_plan):
    """An invoice records what was bought. A new price applies from renewal."""
    team = _paid_team(user, monthly_plan)
    before = Invoice.objects.get(subscription__team=team).total

    ops_client.patch(reverse("ops:plan-detail", args=["team"]), {"price": 99_000_000})

    assert Invoice.objects.get(subscription__team=team).total == before
    assert Subscription.objects.get(team=team).is_usable


def test_the_fields_that_reinterpret_history_are_read_only(ops_client, monthly_plan):
    """`code`, `currency` and `period` are what old invoices were priced
    against. Changing one would silently restate them."""
    ops_client.patch(
        reverse("ops:plan-detail", args=["team"]),
        {"code": "renamed", "currency": "USD", "period": "yearly"},
    )

    monthly_plan.refresh_from_db()
    assert (monthly_plan.code, monthly_plan.currency, monthly_plan.period) == (
        "team",
        "UZS",
        "monthly",
    )


def test_the_plan_list_shows_how_many_are_on_each(ops_client, user, monthly_plan):
    _paid_team(user, monthly_plan)
    rows = ops_client.get(reverse("ops:plan-list")).data
    assert {row["code"]: row["subscriber_count"] for row in rows}["team"] == 1


def test_a_normal_user_cannot_change_a_price(auth_client, monthly_plan):
    response = auth_client.patch(reverse("ops:plan-detail", args=["team"]), {"price": 1})
    assert response.status_code == 403
    monthly_plan.refresh_from_db()
    assert monthly_plan.price == 29_000_000


# --- webhook log -----------------------------------------------------------


def test_failed_callbacks_are_visible_with_their_error(ops_client):
    WebhookEvent.objects.create(
        gateway="manual",
        event_id="evt-1",
        event_type="payment.succeeded",
        status=WebhookEvent.Status.FAILED,
        error="Signature mismatch.",
    )

    body = ops_client.get(reverse("ops:webhook-list"), {"status": "failed"}).data
    assert body["count"] == 1
    assert body["results"][0]["error"] == "Signature mismatch."


# --- users -----------------------------------------------------------------


def test_the_user_list_shows_every_account_and_its_teams(ops_client, user, staff, monthly_plan):
    team = _paid_team(user, monthly_plan, name="Brigade 7")
    add_member_by_phone(team=team, phone="+998911110009", role="member", actor=user)

    body = ops_client.get(reverse("ops:user-list")).data
    by_phone = {row["phone"]: row for row in body["results"]}

    assert user.phone in by_phone
    assert staff.phone in by_phone
    # A member with no account yet is held as an invite, not listed as a user.
    assert "+998911110009" not in by_phone

    membership = by_phone[user.phone]["teams"]
    assert membership == [{"id": str(team.pk), "name": "Brigade 7", "role": "leader"}]


def test_users_can_be_searched_by_phone(ops_client, user, staff, monthly_plan):
    _paid_team(user, monthly_plan)

    body = ops_client.get(reverse("ops:user-list"), {"search": staff.phone}).data
    assert body["count"] == 1
    assert body["results"][0]["phone"] == staff.phone


def test_users_can_be_filtered_to_staff(ops_client, user, staff, monthly_plan):
    _paid_team(user, monthly_plan)

    body = ops_client.get(reverse("ops:user-list"), {"is_staff": "true"}).data
    assert [row["phone"] for row in body["results"]] == [staff.phone]


def test_listing_users_does_not_scale_its_queries_with_rows(
    ops_client, monthly_plan, django_assert_max_num_queries
):
    """The teams column is per-row; it is prefetched, so ten accounts cost the
    same as one."""
    for n in range(10):
        owner = User.objects.create_user(phone=f"+99890200{n:04d}")
        _paid_team(owner, monthly_plan, name=f"Team {n}")

    with django_assert_max_num_queries(10):
        body = ops_client.get(reverse("ops:user-list"), {"is_staff": "false"}).data
        assert body["count"] == 10


def test_an_operator_can_correct_a_name_and_email(ops_client, user):
    response = ops_client.patch(
        reverse("ops:user-detail", args=[user.pk]),
        {"first_name": "Fixed", "last_name": "Name", "email": "fixed@example.uz"},
    )

    assert response.status_code == 200, response.data
    user.refresh_from_db()
    assert (user.first_name, user.last_name, user.email) == (
        "Fixed",
        "Name",
        "fixed@example.uz",
    )
    # The response is the read shape, teams included, not just the fields sent.
    assert "teams" in response.data


def test_an_operator_can_switch_an_account_off_and_on(ops_client, user):
    url = reverse("ops:user-detail", args=[user.pk])

    assert ops_client.patch(url, {"is_active": False}).status_code == 200
    user.refresh_from_db()
    assert user.is_active is False

    assert ops_client.patch(url, {"is_active": True}).status_code == 200
    user.refresh_from_db()
    assert user.is_active is True


def test_an_operator_cannot_deactivate_themselves(ops_client, staff):
    """Switching yourself off locks the door with the key inside, and on a
    one-operator deployment there is nobody left to undo it."""
    response = ops_client.patch(reverse("ops:user-detail", args=[staff.pk]), {"is_active": False})

    assert response.status_code == 400
    assert response.data["error"]["code"] == "cannot_deactivate_self"
    staff.refresh_from_db()
    assert staff.is_active is True


def test_phone_and_staff_are_not_editable_from_the_console(ops_client, user):
    """Phone is the account's identity; handing out the console stays in the
    Django admin, where it is recorded."""
    before = user.phone

    response = ops_client.patch(
        reverse("ops:user-detail", args=[user.pk]),
        {"phone": "+998900009999", "is_staff": True},
    )

    assert response.status_code == 200
    user.refresh_from_db()
    assert user.phone == before
    assert user.is_staff is False


def test_a_normal_user_cannot_edit_an_account(auth_client, user, staff):
    response = auth_client.patch(reverse("ops:user-detail", args=[user.pk]), {"first_name": "Nope"})

    assert response.status_code == 403
    user.refresh_from_db()
    assert user.first_name != "Nope"


def test_an_operator_can_add_an_account_by_hand(ops_client):
    response = ops_client.post(
        reverse("ops:user-list"),
        {
            "phone": "90 123 45 67",
            "first_name": "Aziz",
            "last_name": "Karimov",
            "email": "aziz@example.uz",
        },
    )

    assert response.status_code == 201, response.data
    user = User.objects.get(phone="+998901234567")  # normalised on the way in
    assert (user.first_name, user.last_name, user.email) == (
        "Aziz",
        "Karimov",
        "aziz@example.uz",
    )
    # Telegram-only, exactly like a provisioned account: a password nobody set
    # is a password nobody can lose.
    assert user.has_usable_password() is False
    assert user.telegram_id is None
    # It comes with no team, and the read shape says so.
    assert response.data["teams"] == []


def test_adding_an_account_refuses_a_number_already_in_use(ops_client, user):
    response = ops_client.post(reverse("ops:user-list"), {"phone": user.phone})

    assert response.status_code == 409
    assert response.data["error"]["code"] == "phone_taken"
    assert User.objects.filter(phone=user.phone).count() == 1


def test_adding_an_account_refuses_an_email_already_in_use(ops_client, user):
    user.email = "taken@example.uz"
    user.save(update_fields=["email"])

    response = ops_client.post(
        reverse("ops:user-list"), {"phone": "+998901112233", "email": "taken@example.uz"}
    )

    assert response.status_code == 409
    assert response.data["error"]["code"] == "email_taken"
    assert not User.objects.filter(phone="+998901112233").exists()


def test_a_normal_user_cannot_add_an_account(auth_client):
    response = auth_client.post(reverse("ops:user-list"), {"phone": "+998901112233"})

    assert response.status_code == 403
    assert not User.objects.filter(phone="+998901112233").exists()


# --- access requests -------------------------------------------------------


def test_the_console_lists_access_requests(ops_client):
    from apps.onboarding.models import AccessRequest

    AccessRequest.objects.create(phone="+998901234567", company_name="Brigade 7")
    AccessRequest.objects.create(phone="+998907654321", company_name="Foundations")

    body = ops_client.get(reverse("ops:access-request-list")).data
    assert body["count"] == 2
    assert {row["company_name"] for row in body["results"]} == {"Brigade 7", "Foundations"}


def test_access_requests_can_be_filtered_by_status(ops_client):
    from apps.onboarding.models import AccessRequest

    AccessRequest.objects.create(phone="+998901234567", company_name="Pending one")
    done = AccessRequest.objects.create(phone="+998907654321", company_name="Done")
    done.approve()

    body = ops_client.get(reverse("ops:access-request-list"), {"status": "pending"}).data
    assert body["count"] == 1
    assert body["results"][0]["company_name"] == "Pending one"


def test_access_requests_can_be_searched_by_company(ops_client):
    from apps.onboarding.models import AccessRequest

    AccessRequest.objects.create(phone="+998901234567", company_name="Brigade 7")
    AccessRequest.objects.create(phone="+998907654321", company_name="Foundations")

    body = ops_client.get(reverse("ops:access-request-list"), {"search": "brigade"}).data
    assert body["count"] == 1


def test_approving_a_request_provisions_the_customer(ops_client):
    from apps.onboarding.models import AccessRequest
    from apps.teams.models import Team

    application = AccessRequest.objects.create(
        phone="+998901234567", company_name="Brigade 7", first_name="Aziz"
    )

    response = ops_client.post(reverse("ops:access-request-approve", args=[application.pk]))

    assert response.status_code == 200, response.data
    application.refresh_from_db()
    assert application.status == AccessRequest.Status.APPROVED
    assert application.reviewed_at is not None

    user = User.objects.get(phone="+998901234567")
    assert user.first_name == "Aziz"
    team = Team.objects.get(name="Brigade 7")
    assert team.memberships.get(user=user).role == "leader"
    assert response.data["provisioned"]["user_created"] is True


def test_approving_can_correct_the_company_name(ops_client):
    from apps.onboarding.models import AccessRequest
    from apps.teams.models import Team

    application = AccessRequest.objects.create(phone="+998901234567", company_name="Typo")

    response = ops_client.post(
        reverse("ops:access-request-approve", args=[application.pk]),
        {"company_name": "Brigade 7"},
    )

    assert response.status_code == 200, response.data
    assert Team.objects.filter(name="Brigade 7").exists()
    assert not Team.objects.filter(name="Typo").exists()


def test_rejecting_a_request_grants_nothing(ops_client):
    from apps.onboarding.models import AccessRequest

    application = AccessRequest.objects.create(phone="+998901234567", company_name="Brigade 7")

    response = ops_client.post(reverse("ops:access-request-reject", args=[application.pk]))

    assert response.status_code == 200, response.data
    application.refresh_from_db()
    assert application.status == AccessRequest.Status.REJECTED
    assert not User.objects.filter(phone="+998901234567").exists()


def test_a_reviewed_request_cannot_be_reviewed_again(ops_client):
    from apps.onboarding.models import AccessRequest

    application = AccessRequest.objects.create(phone="+998901234567", company_name="Brigade 7")
    application.reject()

    response = ops_client.post(reverse("ops:access-request-approve", args=[application.pk]))

    assert response.status_code == 400
    assert response.data["error"]["code"] == "already_reviewed"


def test_approving_a_number_that_already_leads_is_refused(ops_client, user, monthly_plan):
    from apps.onboarding.models import AccessRequest

    _paid_team(user, monthly_plan)  # `user` now leads a team
    application = AccessRequest.objects.create(phone=user.phone, company_name="Second company")

    response = ops_client.post(reverse("ops:access-request-approve", args=[application.pk]))

    assert response.status_code == 409
    assert response.data["error"]["code"] == "already_leads_a_team"
    application.refresh_from_db()
    assert application.status == AccessRequest.Status.PENDING


# --- the metric functions themselves ---------------------------------------


def test_monthly_value_of_a_plan_with_extra_seats(user, monthly_plan):
    team = _paid_team(user, monthly_plan, seats=9)
    subscription = Subscription.objects.get(team=team)
    assert metrics.monthly_value(subscription) == (monthly_plan.price + monthly_plan.seat_price * 4)


# --- a user's teams --------------------------------------------------------


def test_an_operator_can_put_an_account_on_a_team(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan, seats=5)
    joiner = User.objects.create_user(phone="+998901112244")

    response = ops_client.post(
        reverse("ops:user-link-team", args=[joiner.pk]), {"team_id": str(team.pk)}
    )

    assert response.status_code == 201, response.data
    assert response.data["team"]["name"] == team.name
    assert response.data["role"] == "member"
    assert Membership.objects.filter(team=team, user=joiner, role="member").exists()


def test_linking_an_account_accepts_the_invite_it_already_had(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan, seats=5)
    add_member_by_phone(team=team, phone="+998901112244", role="member", actor=user)
    joiner = User.objects.create_user(phone="+998901112244")

    response = ops_client.post(
        reverse("ops:user-link-team", args=[joiner.pk]), {"team_id": str(team.pk)}
    )

    assert response.status_code == 201, response.data
    invite = Invite.objects.get(team=team, phone="+998901112244")
    assert invite.status == Invite.Status.ACCEPTED
    assert invite.accepted_by == joiner


def test_linking_an_account_twice_is_refused(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan, seats=5)

    response = ops_client.post(
        reverse("ops:user-link-team", args=[user.pk]), {"team_id": str(team.pk)}
    )

    assert response.status_code == 409
    assert response.data["error"]["code"] == "already_member"


def test_linking_is_refused_when_the_seats_are_all_used(ops_client, user, monthly_plan):
    """The console may comp a licence; it may not overfill one.

    ``set_seats`` refuses to drop a quota below the seats in use, so adding a
    member past the quota would break the same invariant from the other side.
    """
    team = _paid_team(user, monthly_plan, seats=5)
    # The leader plus four fills the five the plan includes.
    for tail in range(4):
        add_member_by_phone(team=team, phone=f"+99890111000{tail}", role="member", actor=user)
    joiner = User.objects.create_user(phone="+998901112244")

    response = ops_client.post(
        reverse("ops:user-link-team", args=[joiner.pk]), {"team_id": str(team.pk)}
    )

    assert response.status_code == 409
    assert response.data["error"]["code"] == "seat_limit_reached"
    assert not Membership.objects.filter(team=team, user=joiner).exists()


def test_linking_works_on_a_team_that_has_never_paid(ops_client, user):
    """No subscription is a support case, not a wall: the operator is fixing it."""
    team = create_team(name="Unlicensed", created_by=user)
    Subscription.objects.filter(team=team).delete()
    joiner = User.objects.create_user(phone="+998901112244")

    response = ops_client.post(
        reverse("ops:user-link-team", args=[joiner.pk]), {"team_id": str(team.pk)}
    )

    assert response.status_code == 201, response.data
    assert Membership.objects.filter(team=team, user=joiner).exists()


def test_an_operator_can_create_a_team_for_an_account(ops_client, user):
    response = ops_client.post(
        reverse("ops:user-link-team", args=[user.pk]),
        {"team_name": "Brigade 12", "description": "Tashkent"},
    )

    assert response.status_code == 201, response.data
    assert response.data["role"] == "leader"
    team = Team.objects.get(name="Brigade 12")
    assert team.leader == user
    assert team.description == "Tashkent"


def test_creating_a_second_team_to_lead_is_refused(ops_client, user):
    create_team(name="Crew", created_by=user)

    response = ops_client.post(
        reverse("ops:user-link-team", args=[user.pk]), {"team_name": "Another"}
    )

    assert response.status_code == 409
    assert response.data["error"]["code"] == "already_leads_a_team"
    assert not Team.objects.filter(name="Another").exists()


def test_linking_needs_exactly_one_of_a_team_and_a_name(ops_client, user):
    url = reverse("ops:user-link-team", args=[user.pk])
    team = create_team(name="Crew", created_by=user)

    assert ops_client.post(url, {}).status_code == 400
    assert ops_client.post(url, {"team_id": str(team.pk), "team_name": "Both"}).status_code == 400


def test_linking_reports_a_team_that_does_not_exist(ops_client, user):
    response = ops_client.post(
        reverse("ops:user-link-team", args=[user.pk]),
        {"team_id": "00000000-0000-0000-0000-000000000000"},
    )

    assert response.status_code == 404
    assert response.data["error"]["code"] == "not_found"


def test_an_operator_can_take_an_account_off_a_team(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan, seats=5)
    joiner = User.objects.create_user(phone="+998901112244")
    add_member_by_phone(team=team, phone=joiner.phone, role="member", actor=user)

    response = ops_client.delete(reverse("ops:user-unlink-team", args=[joiner.pk, team.pk]))

    assert response.status_code == 204
    assert not Membership.objects.filter(team=team, user=joiner).exists()
    # The team itself is untouched - only the place on it went.
    assert Team.objects.filter(pk=team.pk).exists()


def test_the_leader_cannot_be_taken_off_their_team(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan)

    response = ops_client.delete(reverse("ops:user-unlink-team", args=[user.pk, team.pk]))

    assert response.status_code == 409
    assert response.data["error"]["code"] == "leader_protected"
    assert Membership.objects.filter(team=team, user=user, role="leader").exists()


def test_unlinking_someone_who_is_not_on_the_team_is_refused(ops_client, user, monthly_plan):
    team = _paid_team(user, monthly_plan)
    stranger = User.objects.create_user(phone="+998901112244")

    response = ops_client.delete(reverse("ops:user-unlink-team", args=[stranger.pk, team.pk]))

    assert response.status_code == 409
    assert response.data["error"]["code"] == "not_a_member"


def test_a_normal_user_cannot_move_accounts_between_teams(auth_client, user):
    team = create_team(name="Crew", created_by=user)
    other = User.objects.create_user(phone="+998901112244")

    linked = auth_client.post(
        reverse("ops:user-link-team", args=[other.pk]), {"team_id": str(team.pk)}
    )
    unlinked = auth_client.delete(reverse("ops:user-unlink-team", args=[user.pk, team.pk]))

    assert linked.status_code == 403
    assert unlinked.status_code == 403


def test_the_console_lists_teams_to_pick_from(ops_client, user, monthly_plan):
    _paid_team(user, monthly_plan, name="Paying")
    other = User.objects.create_user(phone="+998901112244", first_name="Bek")
    create_team(name="Unlicensed", created_by=other)

    body = ops_client.get(reverse("ops:team-list")).data

    names = [row["name"] for row in body["results"]]
    # A team with no licence never reaches the subscriptions screen; it has to
    # be pickable here, or an operator cannot put anybody on it.
    assert names == ["Paying", "Unlicensed"]
    unlicensed = body["results"][1]
    assert unlicensed["leader_phone"] == other.phone
    assert unlicensed["leader_name"] == "Bek"
    assert unlicensed["member_count"] == 1


def test_teams_can_be_searched_by_name_and_by_member_phone(ops_client, user):
    create_team(name="Brigade 12", created_by=user)
    other = User.objects.create_user(phone="+998901112244")
    create_team(name="Crew", created_by=other)

    by_name = ops_client.get(reverse("ops:team-list"), {"search": "brigade"}).data
    assert [row["name"] for row in by_name["results"]] == ["Brigade 12"]

    by_phone = ops_client.get(reverse("ops:team-list"), {"search": other.phone}).data
    assert [row["name"] for row in by_phone["results"]] == ["Crew"]


def test_a_normal_user_cannot_list_every_team(auth_client):
    assert auth_client.get(reverse("ops:team-list")).status_code == 403
