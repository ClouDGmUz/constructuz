"""The team-wide reports.

Each test pins a rule a report could quietly get wrong and still look right:
a payment that named no instalment still clears the oldest debt, an
instalment the sweep has not posted is still owed, a reversed row counts as
nothing, a cancelled sale is counted apart, and stock shared by three
buildings is counted once. The figures are always per currency.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from apps.crm.ledger import (
    add_installment,
    create_schedule,
    post_installment,
    record_payment,
    reverse_entry,
)
from apps.crm.services import create_client
from apps.estate import services as estate
from apps.products.services import create_product
from apps.reports import queries
from apps.suppliers.ledger import record_entry as supplier_entry
from apps.suppliers.ledger import reverse_entry as reverse_supplier_entry
from apps.suppliers.services import create_supplier
from apps.teams.roles import Role
from apps.teams.services import add_member_by_phone, create_team
from apps.warehouse.services import create_warehouse
from apps.warehouse.stock import adjust, write_off

User = get_user_model()
pytestmark = pytest.mark.django_db

TODAY = date(2026, 6, 15)
M = 100_000_000  # 1 000 000.00 so'm


@pytest.fixture
def leader(db):
    return User.objects.create_user(phone="+998901112233", first_name="Lead")


@pytest.fixture
def member(db):
    return User.objects.create_user(phone="+998902223344", first_name="Mem")


@pytest.fixture
def team(leader, member):
    team = create_team(name="Brigade 7", created_by=leader)
    add_member_by_phone(team=team, phone="+998902223344", role=Role.MEMBER, actor=leader)
    return team


@pytest.fixture
def aziz(team, leader):
    return create_client(team=team, actor=leader, name="Aziz")


def plan(client, *dated):
    """A schedule with ``(due_on, amount)`` instalments, all posted as charges."""
    days = [d for d, _ in dated]
    schedule = create_schedule(client=client, actor=None, starts_on=min(days), ends_on=max(days))
    return [add_installment(schedule=schedule, due_on=d, amount=a) for d, a in dated]


def row_for(report, client):
    return next(r for r in report["rows"] if r["client"]["name"] == client.name)


# --- receivables --------------------------------------------------------------


def test_debt_is_aged_by_how_late_each_instalment_is(aziz):
    parts = plan(
        aziz,
        (TODAY - timedelta(days=100), 1 * M),
        (TODAY - timedelta(days=45), 2 * M),
        (TODAY - timedelta(days=5), 3 * M),
        (TODAY + timedelta(days=20), 4 * M),
    )
    for part in parts:
        post_installment(installment=part, occurred_on=part.due_on)

    row = row_for(queries.receivables(aziz.team, today=TODAY), aziz)

    assert row["owed"] == 10 * M
    assert (row["d90"], row["d61_90"], row["d31_60"], row["d1_30"]) == (1 * M, 0, 2 * M, 3 * M)
    assert row["current"] == 4 * M
    assert row["overdue"] == 6 * M
    assert row["oldest_due_on"] == TODAY - timedelta(days=100)


def test_a_payment_naming_no_instalment_clears_the_oldest_debt_first(aziz):
    old, recent = plan(
        aziz, (TODAY - timedelta(days=100), 1 * M), (TODAY - timedelta(days=5), 3 * M)
    )
    post_installment(installment=old, occurred_on=old.due_on)
    post_installment(installment=recent, occurred_on=recent.due_on)
    record_payment(client=aziz, amount=int(1.5 * M), currency="UZS", occurred_on=TODAY)

    row = row_for(queries.receivables(aziz.team, today=TODAY), aziz)

    assert row["owed"] == int(2.5 * M)
    assert row["d90"] == 0
    assert row["d1_30"] == int(2.5 * M)
    assert row["oldest_due_on"] == TODAY - timedelta(days=5)


def test_an_instalment_the_sweep_has_not_posted_is_still_owed(aziz):
    plan(aziz, (TODAY - timedelta(days=10), 2 * M))

    row = row_for(queries.receivables(aziz.team, today=TODAY), aziz)

    assert (row["owed"], row["d1_30"]) == (2 * M, 2 * M)


def test_a_client_who_owes_nothing_is_not_listed(aziz):
    (part,) = plan(aziz, (TODAY - timedelta(days=10), 2 * M))
    post_installment(installment=part, occurred_on=part.due_on)
    record_payment(client=aziz, amount=2 * M, currency="UZS", installment=part)

    assert queries.receivables(aziz.team, today=TODAY)["rows"] == []


# --- collections ----------------------------------------------------------------


def test_collections_show_due_collected_and_what_is_still_to_come(aziz):
    may, june, july = plan(
        aziz, (date(2026, 5, 10), 2 * M), (date(2026, 6, 10), 2 * M), (date(2026, 7, 10), 2 * M)
    )
    post_installment(installment=may, occurred_on=may.due_on)
    record_payment(
        client=aziz, amount=2 * M, currency="UZS", installment=may, occurred_on=date(2026, 5, 12)
    )
    mistake = record_payment(
        client=aziz, amount=5 * M, currency="UZS", occurred_on=date(2026, 5, 20)
    )
    reverse_entry(entry=mistake, occurred_on=date(2026, 5, 21))

    rows = {
        (r["month"], r["currency"]): r
        for r in queries.collections(aziz.team, back=2, ahead=2, today=TODAY)["rows"]
    }

    assert rows[(date(2026, 5, 1), "UZS")]["due"] == 2 * M
    # The reversed payment counts as nothing.
    assert rows[(date(2026, 5, 1), "UZS")]["collected"] == 2 * M
    assert rows[(date(2026, 5, 1), "UZS")]["outstanding"] == 0
    assert rows[(date(2026, 6, 1), "UZS")]["outstanding"] == 2 * M
    assert rows[(date(2026, 7, 1), "UZS")]["outstanding"] == 2 * M
    assert rows[(date(2026, 7, 1), "UZS")]["past"] is False
    assert (date(2026, 8, 1), "UZS") in rows and (date(2026, 9, 1), "UZS") not in rows


# --- sales ----------------------------------------------------------------------


@pytest.fixture
def block(team, leader):
    site = estate.create_site(team=team, name="Sector 1")
    building = estate.create_building(
        team=team, site=site, name="Block A", floors=5, price_per_m2=8 * M // 100
    )
    layout = estate.create_layout(team=team, name="2 rooms", area="50")
    estate.generate_units(building=building, floor_from=1, floor_to=2, layouts=[layout] * 2)
    return building


def test_sales_count_by_month_and_cancelled_apart(block, aziz):
    homes = list(block.units.order_by("number"))
    estate.sell_unit(unit=homes[0], client=aziz, signed_on=date(2026, 3, 5))
    gone = estate.sell_unit(unit=homes[1], client=aziz, signed_on=date(2026, 3, 9))
    estate.cancel_sale(sale=gone)
    estate.reserve_unit(unit=homes[2], client=aziz, reserved_until=date.today())

    report = queries.sales(block.team, queries.Window(date(2026, 1, 1), date(2026, 4, 30)))
    march = next(m for m in report["months"] if m["month"] == date(2026, 3, 1))

    assert (march["sold"], march["cancelled"]) == (1, 1)
    assert march["area"] == Decimal("50")
    assert march["value"] == 50 * 8 * M // 100
    assert march["price_per_m2"] == 8 * M // 100
    (stock,) = report["buildings"]
    assert stock["counts"] == {"open": 2, "reserved": 1, "sold": 1, "withheld": 0}
    assert stock["unsold_area"] == Decimal("150")
    assert stock["unsold_value"] == 3 * 50 * 8 * M // 100


# --- payables -------------------------------------------------------------------


def test_payables_show_what_is_owed_and_what_moved_net_of_reversals(team, leader):
    merchant = create_supplier(team=team, actor=leader, name="Qurilish Mollari")
    supplier_entry(
        supplier=merchant,
        kind="purchase",
        amount=10 * M,
        currency="UZS",
        occurred_on=date(2025, 12, 1),
    )
    supplier_entry(
        supplier=merchant,
        kind="purchase",
        amount=4 * M,
        currency="UZS",
        occurred_on=date(2026, 5, 1),
    )
    typo = supplier_entry(
        supplier=merchant,
        kind="purchase",
        amount=9 * M,
        currency="UZS",
        occurred_on=date(2026, 5, 2),
    )
    reverse_supplier_entry(entry=typo, occurred_on=date(2026, 5, 3))
    supplier_entry(
        supplier=merchant,
        kind="payment",
        amount=6 * M,
        currency="UZS",
        occurred_on=date(2026, 5, 10),
    )

    report = queries.payables(team, queries.Window(date(2026, 5, 1), date(2026, 5, 31)))
    (row,) = report["rows"]

    assert row["owed"] == 8 * M  # 10 + 4 − 6; the window does not restart the debt
    assert (row["bought"], row["paid"]) == (4 * M, 6 * M)
    assert row["last_purchase_on"] == date(2026, 5, 2)


# --- procurement ----------------------------------------------------------------


def test_procurement_adds_up_the_buildings_and_counts_stock_once(team, leader):
    site = estate.create_site(team=team, name="Sector 1")
    layout = estate.create_layout(team=team, name="Studio", area="30")
    cement = create_product(
        team=team, actor=leader, name="Cement", unit="piece", price=5 * M // 100
    )
    estate.set_norm(product=cement, quantity="10", layout=layout)
    a = estate.create_building(team=team, site=site, name="A", floors=2)
    b = estate.create_building(team=team, site=site, name="B", floors=2)
    done = estate.create_building(team=team, site=site, name="Done", floors=2, stage="completed")
    for building in (a, b, done):
        estate.generate_units(building=building, floor_from=1, floor_to=1, layouts=[layout] * 2)
    yard = create_warehouse(team=team, actor=leader, name="Yard")
    adjust(warehouse=yard, product=cement, counted=15)
    write_off(warehouse=yard, product=cement, quantity=5, building=a)

    report = queries.procurement(team)
    (row,) = report["rows"]

    assert report["buildings"] == 2  # the completed one is not being built
    assert (row["planned"], row["used"], row["remaining"]) == (40, 5, 35)
    assert row["in_stock"] == 10
    assert row["to_buy"] == 25
    assert row["to_buy_cost"] == 25 * 5 * M // 100
    assert {(b_["name"], b_["remaining"]) for b_ in row["buildings"]} == {("A", 15), ("B", 20)}


# --- the API ----------------------------------------------------------------------


def url(name, team):
    return reverse(f"reports:{name}", kwargs={"team_pk": team.pk})


@pytest.mark.parametrize("name", ["receivables", "collections", "sales", "payables", "procurement"])
def test_every_report_answers_json_and_a_workbook(api_client, team, leader, name):
    api_client.force_authenticate(user=leader)
    assert api_client.get(url(name, team)).status_code == 200
    response = api_client.get(url(name, team), {"export": "xlsx"})
    assert response.status_code == 200
    assert response["Content-Type"].startswith("application/vnd.openxmlformats")
    assert response.content[:2] == b"PK"


@pytest.mark.parametrize("name", ["receivables", "collections", "sales", "payables"])
def test_money_reports_are_the_leaders(api_client, team, member, name):
    api_client.force_authenticate(user=member)
    assert api_client.get(url(name, team)).status_code == 403


def test_a_member_reads_procurement(api_client, team, member):
    api_client.force_authenticate(user=member)
    assert api_client.get(url("procurement", team)).status_code == 200


def test_another_teams_reports_are_a_404(api_client, team):
    stranger = User.objects.create_user(phone="+998903334455")
    api_client.force_authenticate(user=stranger)
    assert api_client.get(url("receivables", team)).status_code == 404


def test_a_malformed_date_is_a_400_not_everything(api_client, team, leader):
    api_client.force_authenticate(user=leader)
    response = api_client.get(url("sales", team), {"since": "yesterday"})
    assert response.status_code == 400
    assert response.data["error"]["code"] == "bad_date"
