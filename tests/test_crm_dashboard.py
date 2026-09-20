"""The dashboard's two cross-team reads: my clients, and my calendar."""

from datetime import date, timedelta

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.crm.ledger import (
    add_installment,
    cancel_schedule,
    create_schedule,
    post_installment,
    record_payment,
)
from apps.crm.models import Client, Currency
from apps.crm.services import archive_client, create_client
from apps.teams.roles import Role
from apps.teams.services import add_member_by_phone, create_team

User = get_user_model()
pytestmark = pytest.mark.django_db

LEADER_PHONE = "+998901112233"
MEMBER_PHONE = "+998902223344"
OUTSIDER_PHONE = "+998903334455"

UZS_1M = 100_000_000


@pytest.fixture
def leader(db):
    return User.objects.create_user(phone=LEADER_PHONE, first_name="Lead")


@pytest.fixture
def member(db):
    return User.objects.create_user(phone=MEMBER_PHONE, first_name="Mem")


@pytest.fixture
def outsider(db):
    return User.objects.create_user(phone=OUTSIDER_PHONE, first_name="Out")


@pytest.fixture
def team(leader, member):
    team = create_team(name="Brigade 7", created_by=leader)
    add_member_by_phone(team=team, phone=MEMBER_PHONE, role=Role.MEMBER, actor=leader)
    return team


@pytest.fixture
def other_team(outsider):
    """A team the leader is not on at all."""
    return create_team(name="Rivals", created_by=outsider)


def auth(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


CLIENTS_URL = reverse("my-clients")
CALENDAR_URL = reverse("my-calendar")


def scheduled(client, actor, due_on, amount=UZS_1M, title="Villa contract"):
    """A one-date plan, with the range wrapped around the date."""
    schedule = create_schedule(
        client=client,
        actor=actor,
        title=title,
        starts_on=due_on - timedelta(days=1),
        ends_on=due_on + timedelta(days=1),
    )
    return schedule, add_installment(schedule=schedule, due_on=due_on, amount=amount)


# --- my clients -------------------------------------------------------------


def test_clients_come_back_across_every_team(api_client, leader, team, outsider):
    second = create_team(name="Brigade 8", created_by=leader)
    create_client(team=team, actor=leader, name="First")
    create_client(team=second, actor=leader, name="Second")
    # Another company's client, on a team the leader is not on.
    other = create_team(name="Rivals", created_by=outsider)
    create_client(team=other, actor=outsider, name="Theirs")

    response = auth(api_client, leader).get(CLIENTS_URL)

    assert response.status_code == 200
    names = {row["name"] for row in response.data["results"]}
    assert names == {"First", "Second"}


def test_each_row_says_whose_client_it_is(api_client, leader, team):
    create_client(team=team, actor=leader, name="First")

    row = auth(api_client, leader).get(CLIENTS_URL).data["results"][0]
    assert row["team_name"] == "Brigade 7"
    assert str(row["team"]) == str(team.id)


def test_a_member_sees_the_client_list_too(api_client, member, team, leader):
    create_client(team=team, actor=leader, name="First")

    response = auth(api_client, member).get(CLIENTS_URL)
    assert response.status_code == 200
    assert response.data["count"] == 1


def test_somebody_on_no_teams_gets_an_empty_list(api_client, outsider):
    response = auth(api_client, outsider).get(CLIENTS_URL)
    assert response.status_code == 200
    assert response.data["count"] == 0


def test_archived_clients_stay_out_of_the_dashboard(api_client, leader, team):
    client = create_client(team=team, actor=leader, name="First")
    create_client(team=team, actor=leader, name="Second")
    archive_client(client=client, actor=leader)

    response = auth(api_client, leader).get(CLIENTS_URL)
    assert {row["name"] for row in response.data["results"]} == {"Second"}


def test_the_list_is_searchable_and_filterable(api_client, leader, team):
    create_client(team=team, actor=leader, name="Nurafshon Qurilish", status="active")
    create_client(team=team, actor=leader, name="Boshqa Mijoz")

    client = auth(api_client, leader)
    assert client.get(CLIENTS_URL, {"search": "nurafshon"}).data["count"] == 1
    assert client.get(CLIENTS_URL, {"status": "active"}).data["count"] == 1


def test_the_newest_touched_client_comes_first(api_client, leader, team):
    older = create_client(team=team, actor=leader, name="Older")
    newer = create_client(team=team, actor=leader, name="Newer")

    # Set the timestamps rather than relying on two writes landing in different
    # microseconds: a tie here would make the assertion pass or fail on timing.
    stamp = timezone.now()
    Client.objects.filter(pk=older.pk).update(updated_at=stamp - timedelta(hours=1))
    Client.objects.filter(pk=newer.pk).update(updated_at=stamp)

    rows = auth(api_client, leader).get(CLIENTS_URL).data["results"]
    assert [row["name"] for row in rows] == ["Newer", "Older"]


def test_signing_in_is_required(api_client):
    assert api_client.get(CLIENTS_URL).status_code == 401


# --- my calendar ------------------------------------------------------------


def test_the_calendar_carries_the_dates_that_were_agreed(api_client, leader, team):
    client = create_client(team=team, actor=leader, name="Nurafshon Qurilish")
    due = date.today() + timedelta(days=5)
    scheduled(client, leader, due)

    response = auth(api_client, leader).get(CALENDAR_URL)

    assert response.status_code == 200
    item = response.data["items"][0]
    assert item["due_on"] == due.isoformat()
    assert item["client_name"] == "Nurafshon Qurilish"
    assert item["team_name"] == "Brigade 7"
    assert item["amount"] == UZS_1M
    assert item["remaining"] == UZS_1M
    assert item["state"] == "planned"
    assert item["is_posted"] is False


def test_a_member_sees_no_money_dates(api_client, member, leader, team):
    client = create_client(team=team, actor=leader, name="Nurafshon Qurilish")
    scheduled(client, leader, date.today() + timedelta(days=5))

    # Not a 403: the calendar is a page about the caller, and on a team whose
    # money they may not see there is simply nothing on it.
    response = auth(api_client, member).get(CALENDAR_URL)
    assert response.status_code == 200
    assert response.data["items"] == []


def test_another_teams_dates_never_appear(api_client, leader, other_team, outsider):
    theirs = create_client(team=other_team, actor=outsider, name="Theirs")
    scheduled(theirs, outsider, date.today() + timedelta(days=3))

    response = auth(api_client, leader).get(CALENDAR_URL)
    assert response.data["items"] == []


def test_the_window_defaults_to_the_month_ahead(api_client, leader, team):
    client = create_client(team=team, actor=leader, name="Nurafshon Qurilish")
    scheduled(client, leader, date.today() + timedelta(days=5), title="Soon")
    scheduled(client, leader, date.today() + timedelta(days=90), title="Later")

    response = auth(api_client, leader).get(CALENDAR_URL)
    titles = {item["schedule_title"] for item in response.data["items"]}
    assert titles == {"Soon"}
    assert response.data["starts_on"] == date.today().isoformat()


def test_the_window_can_be_asked_for(api_client, leader, team):
    client = create_client(team=team, actor=leader, name="Nurafshon Qurilish")
    due = date.today() + timedelta(days=90)
    scheduled(client, leader, due)

    response = auth(api_client, leader).get(
        CALENDAR_URL,
        {"starts_on": due.isoformat(), "ends_on": (due + timedelta(days=1)).isoformat()},
    )
    assert len(response.data["items"]) == 1


def test_a_backwards_window_is_refused(api_client, leader, team):
    today = date.today()
    response = auth(api_client, leader).get(
        CALENDAR_URL,
        {"starts_on": today.isoformat(), "ends_on": (today - timedelta(days=1)).isoformat()},
    )
    assert response.status_code == 400
    assert response.data["error"]["code"] == "bad_range"


def test_a_date_that_is_not_a_date_is_refused(api_client, leader, team):
    response = auth(api_client, leader).get(CALENDAR_URL, {"starts_on": "next tuesday"})
    assert response.status_code == 400
    assert response.data["error"]["code"] == "bad_date"


def test_an_overlong_window_is_trimmed_rather_than_refused(api_client, leader, team):
    today = date.today()
    response = auth(api_client, leader).get(
        CALENDAR_URL,
        {"starts_on": today.isoformat(), "ends_on": (today + timedelta(days=900)).isoformat()},
    )
    assert response.status_code == 200
    assert response.data["ends_on"] == (today + timedelta(days=366)).isoformat()


def test_a_settled_date_stays_on_the_calendar_and_says_so(api_client, leader, team):
    client = create_client(team=team, actor=leader, name="Nurafshon Qurilish")
    due = date.today() + timedelta(days=5)
    _, installment = scheduled(client, leader, due)

    record_payment(client=client, amount=UZS_1M, currency=Currency.UZS, installment=installment)

    item = auth(api_client, leader).get(CALENDAR_URL).data["items"][0]
    # The day the money was expected is still that day; what changed is that
    # nothing is owed on it.
    assert item["state"] == "settled"
    assert item["remaining"] == 0
    assert item["allocated"] == UZS_1M
    assert item["is_posted"] is True


def test_an_unpaid_date_in_the_past_is_overdue(api_client, leader, team):
    client = create_client(team=team, actor=leader, name="Nurafshon Qurilish")
    due = date.today() - timedelta(days=3)
    _, installment = scheduled(client, leader, due)
    post_installment(installment=installment, actor=leader)

    response = auth(api_client, leader).get(
        CALENDAR_URL, {"starts_on": (due - timedelta(days=1)).isoformat()}
    )
    item = response.data["items"][0]
    assert item["state"] == "overdue"
    assert item["is_posted"] is True

    totals = {row["currency"]: row for row in response.data["totals"]}
    assert totals["UZS"]["overdue"] == UZS_1M


def test_totals_are_per_currency_and_never_added(api_client, leader, team):
    client = create_client(team=team, actor=leader, name="Nurafshon Qurilish")
    due = date.today() + timedelta(days=5)

    scheduled(client, leader, due, title="So'm work")
    usd = create_schedule(
        client=client,
        actor=leader,
        title="Dollar work",
        currency=Currency.USD,
        starts_on=due - timedelta(days=1),
        ends_on=due + timedelta(days=1),
    )
    add_installment(schedule=usd, due_on=due, amount=200_000)

    totals = {
        row["currency"]: row for row in auth(api_client, leader).get(CALENDAR_URL).data["totals"]
    }
    assert totals["UZS"]["expected"] == UZS_1M
    assert totals["USD"]["expected"] == 200_000
    assert set(totals) == {"UZS", "USD"}


def test_a_cancelled_plan_leaves_the_calendar(api_client, leader, team):
    client = create_client(team=team, actor=leader, name="Nurafshon Qurilish")
    schedule, _ = scheduled(client, leader, date.today() + timedelta(days=5))

    cancel_schedule(schedule=schedule, actor=leader)

    assert auth(api_client, leader).get(CALENDAR_URL).data["items"] == []


def test_an_archived_clients_dates_leave_the_calendar(api_client, leader, team):
    client = create_client(team=team, actor=leader, name="Nurafshon Qurilish")
    scheduled(client, leader, date.today() + timedelta(days=5))

    archive_client(client=client, actor=leader)

    assert auth(api_client, leader).get(CALENDAR_URL).data["items"] == []


def test_the_calendar_costs_the_same_whatever_it_holds(
    api_client, leader, team, django_assert_max_num_queries
):
    """One query for the dates and one for what has been paid against them.

    A month with fifty dates on it must not be fifty round trips: this is the
    first screen after signing in, and it is the one that has to be quick.
    """
    client = create_client(team=team, actor=leader, name="Nurafshon Qurilish")
    schedule = create_schedule(
        client=client,
        actor=leader,
        starts_on=date.today(),
        ends_on=date.today() + timedelta(days=25),
    )
    for offset in range(1, 21):
        add_installment(
            schedule=schedule, due_on=date.today() + timedelta(days=offset), amount=UZS_1M
        )

    with django_assert_max_num_queries(6):
        response = auth(api_client, leader).get(CALENDAR_URL)
    assert len(response.data["items"]) == 20


def test_signing_in_is_required_for_the_calendar(api_client):
    assert api_client.get(CALENDAR_URL).status_code == 401


def test_timezone_is_not_consulted_for_a_due_date(api_client, leader, team):
    """A due date is a calendar day, not an instant.

    It is stored as a date and compared to ``date.today()``, so a client in a
    different timezone cannot see an instalment fall due a day early.
    """
    client = create_client(team=team, actor=leader, name="Nurafshon Qurilish")
    _, installment = scheduled(client, leader, timezone.localdate())

    item = auth(api_client, leader).get(CALENDAR_URL).data["items"][0]
    assert item["due_on"] == installment.due_on.isoformat()
    assert item["state"] == "due"
