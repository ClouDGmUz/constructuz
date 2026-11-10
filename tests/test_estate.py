"""Sites, buildings, homes, and selling them on instalments.

What the tests pin down: a home's status is derived and never stale (an
expired hold frees the flat on its own), a flat is sold once however the
requests race, a sale's plan adds back to exactly its price and lives in the
client ledger like any other schedule, a signed price does not move when the
building's rate does, and a member sees what is built but never who bought it.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.crm.ledger import post_due_installments, record_payment
from apps.crm.models import LedgerEntry, ScheduledPayment
from apps.crm.services import archive_client, create_client
from apps.estate import services
from apps.estate.models import Reservation, Sale, Unit, UnitStatus
from apps.estate.reports import building_summary, chessboard, collected_by_sale
from apps.estate.services import EstateError
from apps.teams.roles import Role
from apps.teams.services import add_member_by_phone, create_team

User = get_user_model()
pytestmark = pytest.mark.django_db

LEADER_PHONE = "+998901112233"
MEMBER_PHONE = "+998902223344"
OUTSIDER_PHONE = "+998903334455"

# 8 000 000.00 so'm a square metre.
RATE = 800_000_000

ENFORCED = override_settings(BILLING_ENFORCED=True)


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
    return create_team(name="Boshqa Brigada", created_by=outsider)


@pytest.fixture
def sector(team, leader):
    return services.create_site(team=team, actor=leader, name="Sector 1")


@pytest.fixture
def block(team, leader, sector):
    return services.create_building(
        team=team, actor=leader, site=sector, name="Block A", floors=9, price_per_m2=RATE
    )


@pytest.fixture
def two_room(team):
    return services.create_layout(
        team=team,
        name="2 rooms, 65 m²",
        area="65.00",
        rooms_count=2,
        rooms=[
            {"name": "Living", "kind": "living", "area": "20"},
            {"name": "Bedroom", "kind": "bedroom", "area": "16"},
            {"name": "Kitchen", "kind": "kitchen", "area": "12"},
        ],
    )


@pytest.fixture
def flat(block, two_room):
    return services.create_unit(building=block, floor=3, number="12", layout=two_room)


@pytest.fixture
def buyer(team, leader):
    return create_client(team=team, actor=leader, name="Aziz Karimov")


@pytest.fixture
def rival(team, leader):
    return create_client(team=team, actor=leader, name="Dilnoza Rahimova")


def auth(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


def url(name, team, **kwargs):
    return reverse(f"estate:{name}", kwargs={"team_pk": team.pk, **kwargs})


# --- structure --------------------------------------------------------------


def test_a_home_takes_its_area_and_rooms_from_its_layout(flat, two_room):
    assert flat.area == Decimal("65.00")
    assert flat.rooms_count == 2
    assert [room.name for room in two_room.rooms.all()] == ["Living", "Bedroom", "Kitchen"]


def test_a_block_is_laid_out_in_one_call_and_existing_numbers_are_skipped(block, two_room, team):
    three_room = services.create_layout(team=team, name="3 rooms", area="88.5", rooms_count=3)
    services.create_unit(building=block, floor=1, number="2", layout=two_room)

    created = services.generate_units(
        building=block, floor_from=1, floor_to=9, layouts=[two_room, three_room, two_room]
    )

    assert len(created) == 26  # 27 positions, one number already taken
    assert Unit.objects.filter(building=block).count() == 27
    top = Unit.objects.get(building=block, number="27")
    assert (top.floor, top.position, top.layout) == (9, 3, two_room)


def test_by_floor_numbering_reads_like_a_hotel(block, two_room):
    services.generate_units(
        building=block, floor_from=1, floor_to=2, layouts=[two_room, two_room], numbering="by_floor"
    )
    assert sorted(Unit.objects.values_list("number", flat=True)) == ["101", "102", "201", "202"]


def test_a_home_cannot_sit_above_the_roof_or_on_floor_zero(block, two_room):
    for floor in (10, 0):
        with pytest.raises(EstateError) as exc:
            services.create_unit(building=block, floor=floor, number=f"x{floor}", layout=two_room)
        assert exc.value.code == "bad_floor"
    basement = services.create_unit(
        building=block, floor=-1, number="P1", area="14", kind="parking"
    )
    assert basement.floor == -1


def test_a_door_number_is_painted_once_per_building(block, two_room, flat):
    with pytest.raises(EstateError) as exc:
        services.create_unit(building=block, floor=4, number="12", layout=two_room)
    assert exc.value.code == "duplicate_number"


def test_a_building_cannot_shrink_under_its_own_homes(block, flat):
    with pytest.raises(EstateError) as exc:
        services.update_building(building=block, floors=2)
    assert exc.value.code == "floors_below_units"


def test_a_site_with_standing_buildings_is_not_archived(sector, block):
    with pytest.raises(EstateError) as exc:
        services.archive_site(site=sector)
    assert exc.value.code == "site_not_empty"


# --- price ------------------------------------------------------------------


def test_a_homes_rate_comes_from_itself_then_its_floor_then_its_building(block, flat):
    def rate():
        return Unit.objects.with_status().get(pk=flat.pk).effective_rate

    assert rate() == RATE
    services.set_floor_rate(building=block, floor=3, price_per_m2=RATE + 1)
    assert rate() == RATE + 1
    services.update_unit(unit=flat, price_per_m2=RATE + 2)
    assert rate() == RATE + 2
    services.set_floor_rate(building=block, floor=3, price_per_m2=None)
    services.update_unit(unit=flat, price_per_m2=None)
    assert rate() == RATE


# --- status -----------------------------------------------------------------


def test_status_is_derived_and_an_expired_hold_frees_the_home(flat, buyer, rival):
    today = timezone.localdate()
    assert services.status_of(flat) == UnitStatus.OPEN

    services.reserve_unit(unit=flat, client=buyer, reserved_until=today)
    assert services.status_of(flat) == UnitStatus.RESERVED
    # The day after the hold ends, nothing has run and yet the flat is open.
    assert services.status_of(flat, today + timedelta(days=1)) == UnitStatus.OPEN

    with pytest.raises(EstateError) as exc:
        services.reserve_unit(unit=flat, client=rival, reserved_until=today)
    assert exc.value.code == "unit_unavailable"


def test_an_expired_hold_gives_way_to_a_new_one(flat, buyer, rival):
    today = timezone.localdate()
    old = services.reserve_unit(unit=flat, client=buyer, reserved_until=today)
    Reservation.objects.filter(pk=old.pk).update(reserved_until=today - timedelta(days=1))

    fresh = services.reserve_unit(unit=flat, client=rival, reserved_until=today)

    old.refresh_from_db()
    assert old.cancelled_at is not None
    assert fresh.client == rival


def test_holding_again_for_the_same_client_moves_the_date(flat, buyer):
    today = timezone.localdate()
    first = services.reserve_unit(unit=flat, client=buyer, reserved_until=today)
    second = services.reserve_unit(unit=flat, client=buyer, reserved_until=today + timedelta(7))
    assert first.pk == second.pk
    assert Reservation.objects.count() == 1


def test_a_withheld_home_cannot_be_sold(flat, buyer):
    services.update_unit(unit=flat, withheld=True)
    assert services.status_of(flat) == UnitStatus.WITHHELD
    with pytest.raises(EstateError) as exc:
        services.sell_unit(unit=flat, client=buyer)
    assert exc.value.code == "unit_unavailable"


# --- selling ----------------------------------------------------------------


def test_a_sale_writes_a_plan_that_adds_back_to_exactly_its_price(flat, buyer):
    signed = date(2026, 1, 31)
    sale = services.sell_unit(
        unit=flat,
        client=buyer,
        signed_on=signed,
        discount=100_000,
        down_payment=15_600_000_000,
        months=12,
        number="A-12",
    )

    # 65 m² × 8 000 000.00, less 1 000.00 discount.
    assert sale.list_price == 52_000_000_000
    assert sale.price == 51_999_900_000
    installments = list(sale.schedule.installments.order_by("due_on"))
    assert len(installments) == 13
    assert installments[0].due_on == signed
    assert installments[0].amount == 15_600_000_000
    # Month-end signing stays at month end, clamped in February.
    assert installments[1].due_on == date(2026, 2, 28)
    assert installments[-1].due_on == date(2027, 1, 31)
    assert sum(i.amount for i in installments) == sale.price
    assert services.status_of(flat) == UnitStatus.SOLD


def test_a_sale_paid_whole_is_one_instalment_on_signing(flat, buyer):
    sale = services.sell_unit(unit=flat, client=buyer, signed_on=date(2026, 3, 1))
    (only,) = sale.schedule.installments.all()
    assert (only.due_on, only.amount) == (date(2026, 3, 1), sale.price)


def test_the_plan_is_an_ordinary_ledger_schedule(flat, buyer):
    sale = services.sell_unit(
        unit=flat, client=buyer, signed_on=date(2026, 1, 10), down_payment=1_000_000, months=3
    )
    posted = post_due_installments(today=date(2026, 2, 10))
    assert len(posted) == 2  # down payment and the first month
    first = sale.schedule.installments.get(due_on=date(2026, 1, 10))
    record_payment(
        client=buyer,
        amount=first.amount,
        currency="UZS",
        installment=first,
        occurred_on=date(2026, 1, 10),
    )
    summary = building_summary(flat.building, today=date(2026, 2, 11))
    (uzs,) = summary["money"]
    assert uzs["contracted"] == sale.price
    assert uzs["collected"] == 1_000_000
    assert uzs["outstanding"] == sale.price - 1_000_000
    month = sale.schedule.installments.get(due_on=date(2026, 2, 10))
    assert uzs["overdue"] == month.amount


def test_a_contract_knows_what_was_paid_against_it_not_the_clients_balance(
    block, flat, two_room, buyer
):
    """Two homes, one buyer: each contract counts only its own instalments."""
    other = services.create_unit(building=block, floor=4, number="13", layout=two_room)
    first = services.sell_unit(
        unit=flat, client=buyer, signed_on=date(2026, 1, 10), down_payment=1_000_000, months=3
    )
    second = services.sell_unit(unit=other, client=buyer, signed_on=date(2026, 1, 10))
    post_due_installments(today=date(2026, 1, 10))
    down = first.schedule.installments.get(due_on=date(2026, 1, 10))
    record_payment(
        client=buyer,
        amount=down.amount,
        currency="UZS",
        installment=down,
        occurred_on=date(2026, 1, 10),
    )
    # Paid without naming an instalment: the ledger cannot put it on a flat.
    record_payment(client=buyer, amount=500_000, currency="UZS", occurred_on=date(2026, 1, 11))

    collected = collected_by_sale([first, second])
    assert collected.get(first.pk) == 1_000_000
    assert collected.get(second.pk, 0) == 0


def test_the_sales_list_says_what_each_contract_has_collected(
    api_client, team, leader, flat, buyer
):
    sale = services.sell_unit(
        unit=flat, client=buyer, signed_on=date(2026, 1, 10), down_payment=1_000_000, months=3
    )
    post_due_installments(today=date(2026, 1, 10))
    down = sale.schedule.installments.get(due_on=date(2026, 1, 10))
    record_payment(
        client=buyer,
        amount=400_000,
        currency="UZS",
        installment=down,
        occurred_on=date(2026, 1, 10),
    )

    api_client.force_authenticate(leader)
    (row,) = api_client.get(url("sale-list", team)).json()["results"]
    assert row["collected"] == 400_000
    assert row["outstanding"] == sale.price - 400_000
    detail = api_client.get(url("sale-detail", team, pk=sale.pk)).json()
    assert (detail["collected"], detail["outstanding"]) == (row["collected"], row["outstanding"])


def test_a_signed_price_does_not_move_with_the_buildings_rate(block, flat, buyer):
    sale = services.sell_unit(unit=flat, client=buyer)
    services.update_building(building=block, price_per_m2=RATE * 2)
    sale.refresh_from_db()
    assert sale.price_per_m2 == RATE
    assert sale.price == 52_000_000_000


def test_a_home_is_sold_once(flat, buyer, rival):
    services.sell_unit(unit=flat, client=buyer)
    with pytest.raises(EstateError) as exc:
        services.sell_unit(unit=flat, client=rival)
    assert exc.value.code == "unit_unavailable"


def test_the_database_refuses_a_second_live_contract(flat, buyer):
    """The backstop under the lock: a raw second row is not storable."""
    sale = services.sell_unit(unit=flat, client=buyer)
    clone = Sale(
        team=sale.team,
        unit=flat,
        client=buyer,
        signed_on=sale.signed_on,
        area=sale.area,
        price_per_m2=sale.price_per_m2,
        list_price=sale.list_price,
        price=sale.price,
        currency=sale.currency,
        schedule=services.ledger.create_schedule(
            client=buyer, actor=None, starts_on=sale.signed_on, ends_on=sale.signed_on
        ),
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        clone.save()


def test_a_home_held_for_one_client_is_sold_to_them_through_the_hold(flat, buyer, rival):
    hold = services.reserve_unit(unit=flat, client=buyer, reserved_until=timezone.localdate())
    with pytest.raises(EstateError):
        services.sell_unit(unit=flat, client=rival)
    sale = services.sell_unit(unit=flat, client=buyer)
    hold.refresh_from_db()
    assert hold.sale == sale


def test_cancelling_a_sale_frees_the_home_and_leaves_the_ledger(flat, buyer):
    sale = services.sell_unit(
        unit=flat, client=buyer, signed_on=date(2026, 1, 10), down_payment=1_000_000, months=6
    )
    post_due_installments(today=date(2026, 1, 10))
    charges = LedgerEntry.objects.filter(client=buyer).count()

    services.cancel_sale(sale=sale, reason="Changed mind")

    assert services.status_of(flat) == UnitStatus.OPEN
    assert LedgerEntry.objects.filter(client=buyer).count() == charges == 1
    planned = ScheduledPayment.objects.filter(schedule=sale.schedule, posted_entry__isnull=True)
    assert all(i.cancelled_at is not None for i in planned)
    services.sell_unit(unit=flat, client=buyer)  # back on the market


def test_a_sale_needs_a_price(team, block, buyer):
    free = services.create_building(team=team, site=block.site, name="Block B", floors=2)
    unit = services.create_unit(building=free, floor=1, number="1", area="40")
    with pytest.raises(EstateError) as exc:
        services.sell_unit(unit=unit, client=buyer)
    assert exc.value.code == "no_price"


def test_an_archived_client_is_not_sold_to(flat, buyer, leader):
    archive_client(client=buyer, actor=leader)
    buyer.refresh_from_db()
    with pytest.raises(EstateError) as exc:
        services.sell_unit(unit=flat, client=buyer)
    assert exc.value.code == "client_archived"


def test_another_teams_client_is_not_sold_to(flat, other_team, outsider):
    stranger = create_client(team=other_team, actor=outsider, name="Stranger")
    with pytest.raises(EstateError) as exc:
        services.sell_unit(unit=flat, client=stranger)
    assert exc.value.code == "foreign_client"


def test_a_building_with_sales_keeps_its_currency_and_stays_listed(block, flat, buyer):
    services.sell_unit(unit=flat, client=buyer)
    with pytest.raises(EstateError) as exc:
        services.update_building(building=block, currency="USD")
    assert exc.value.code == "currency_locked"
    with pytest.raises(EstateError) as exc:
        services.archive_building(building=block)
    assert exc.value.code == "building_has_sales"


# --- the chessboard ---------------------------------------------------------


def test_the_chessboard_has_the_buildings_shape_top_floor_first(block, flat, buyer):
    services.sell_unit(unit=flat, client=buyer)
    board = chessboard(block, with_buyers=True)
    floors = [row["floor"] for row in board["floors"]]
    assert floors == list(range(9, 0, -1))
    (cell,) = next(row for row in board["floors"] if row["floor"] == 3)["units"]
    assert cell["unit"].status == UnitStatus.SOLD
    assert cell["list_price"] == 52_000_000_000
    assert cell["buyer"]["name"] == "Aziz Karimov"


# --- the API ----------------------------------------------------------------


def test_a_leader_builds_and_sells_through_the_api(api_client, team, leader, buyer):
    client = auth(api_client, leader)
    site = client.post(url("site-list", team), {"name": "Sector 2"}, format="json")
    assert site.status_code == 201, site.data
    building = client.post(
        url("building-list", team),
        {"site_id": site.data["id"], "name": "Block C", "floors": 5, "price_per_m2": RATE},
        format="json",
    )
    assert building.status_code == 201, building.data
    layout = client.post(
        url("layout-list", team),
        {"name": "Studio", "area": "32.50", "rooms_count": 1, "rooms": [{"name": "Room"}]},
        format="json",
    )
    assert layout.status_code == 201, layout.data
    generated = client.post(
        url("building-generate-units", team, pk=building.data["id"]),
        {"floor_from": 1, "floor_to": 5, "layout_ids": [layout.data["id"]] * 4},
        format="json",
    )
    assert generated.status_code == 201, generated.data
    assert generated.data["created"] == 20

    unit_id = generated.data["units"][0]["id"]
    sold = client.post(
        url("unit-sell", team, pk=unit_id),
        {"client_id": str(buyer.pk), "down_payment": 1_000_000, "months": 24},
        format="json",
    )
    assert sold.status_code == 201, sold.data
    assert sold.data["price"] == 26_000_000_000

    listed = client.get(url("unit-list", team), {"status": "sold"})
    assert [row["id"] for row in listed.data["results"]] == [unit_id]

    board = client.get(url("building-chessboard", team, pk=building.data["id"]))
    assert board.status_code == 200
    summary = client.get(url("building-summary", team, pk=building.data["id"]))
    assert summary.data["money"][0]["contracted"] == 26_000_000_000

    again = client.post(
        url("unit-sell", team, pk=unit_id), {"client_id": str(buyer.pk)}, format="json"
    )
    assert again.status_code == 409
    assert again.data["error"]["code"] == "unit_unavailable"

    cancelled = client.post(url("sale-cancel", team, pk=sold.data["id"]), {}, format="json")
    assert cancelled.status_code == 200
    assert cancelled.data["is_cancelled"] is True


def test_a_member_sees_what_is_built_but_not_who_bought_it(
    api_client, team, member, block, flat, buyer
):
    services.sell_unit(unit=flat, client=buyer)
    client = auth(api_client, member)

    assert client.get(url("unit-list", team)).status_code == 200
    board = client.get(url("building-chessboard", team, pk=block.pk))
    cells = [cell for row in board.data["floors"] for cell in row["units"]]
    assert [cell["buyer"] for cell in cells] == [None]
    assert cells[0]["status"] == "sold"
    assert client.get(url("building-summary", team, pk=block.pk)).data["money"] == []

    assert client.get(url("sale-list", team)).status_code == 403
    response = client.post(
        url("unit-reserve", team, pk=flat.pk),
        {"client_id": str(buyer.pk), "reserved_until": str(timezone.localdate())},
        format="json",
    )
    assert response.status_code == 403
    response = client.post(url("site-list", team), {"name": "Mine"}, format="json")
    assert response.status_code == 403


def test_another_teams_buildings_are_a_404(api_client, outsider, team, block):
    response = auth(api_client, outsider).get(url("building-detail", team, pk=block.pk))
    assert response.status_code == 404


def test_another_teams_client_id_is_a_404(api_client, leader, team, flat, other_team, outsider):
    stranger = create_client(team=other_team, actor=outsider, name="Stranger")
    response = auth(api_client, leader).post(
        url("unit-sell", team, pk=flat.pk), {"client_id": str(stranger.pk)}, format="json"
    )
    assert response.status_code == 404


@ENFORCED
def test_a_lapsed_team_reads_its_buildings_and_cannot_sell(api_client, team, leader, flat, buyer):
    client = auth(api_client, leader)
    assert client.get(url("unit-detail", team, pk=flat.pk)).status_code == 200
    response = client.post(
        url("unit-sell", team, pk=flat.pk), {"client_id": str(buyer.pk)}, format="json"
    )
    assert response.status_code == 402
