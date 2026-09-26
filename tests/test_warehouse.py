"""Warehouses and the stock book.

The fourth append-only book, so the tests prove the same three rules the other
books' do — a count is only ever the sum of the rows, the sign belongs to the
kind, and a correction is a reversal — plus the two things new here: a
warehouse never holds less than nothing, and goods bought from a supplier are
one event with the debt, recorded together, refused together and reversed
together.
"""

from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.urls import reverse

from apps.products.services import archive_product, create_product
from apps.suppliers.ledger import balances, record_entry, reverse_entry
from apps.suppliers.models import SupplierEntry
from apps.suppliers.services import SupplierError, create_supplier
from apps.teams.roles import STOCK_MANAGE, STOCK_VIEW, Role, capabilities_for, role_can
from apps.teams.services import add_member_by_phone, create_team
from apps.warehouse.models import StockMovement, StockMovementImmutable, StockMovementKind
from apps.warehouse.services import (
    StockError,
    archive_warehouse,
    create_warehouse,
    restore_warehouse,
)
from apps.warehouse.stock import (
    adjust,
    on_hand,
    reverse_movement,
    team_stock,
    transfer,
    warehouse_stock,
    write_off,
)

User = get_user_model()
pytestmark = pytest.mark.django_db

LEADER_PHONE = "+998901112233"
MEMBER_PHONE = "+998902223344"
OUTSIDER_PHONE = "+998903334455"

# 45 000.00 so'm a bag.
BAG = 4_500_000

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
def yard(team, leader):
    return create_warehouse(team=team, actor=leader, name="Main yard")


@pytest.fixture
def site(team, leader):
    return create_warehouse(team=team, actor=leader, name="Chilonzor site")


@pytest.fixture
def cement(team, leader):
    return create_product(team=team, actor=leader, name="Cement M400", unit="piece", price=0)


@pytest.fixture
def sand(team, leader):
    return create_product(team=team, actor=leader, name="Sand", unit="m3", price=0)


@pytest.fixture
def merchant(team, leader):
    return create_supplier(team=team, actor=leader, name="Qurilish Mollari")


def auth(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


def buy(supplier, warehouse, *lines, **extra):
    """A purchase on credit listing ``(product, quantity, unit_price)`` lines."""
    return record_entry(
        supplier=supplier,
        kind="purchase",
        currency="UZS",
        warehouse=warehouse,
        lines=[{"product": p, "quantity": q, "unit_price": u} for p, q, u in lines],
        **extra,
    )


def url(name, team, **kwargs):
    return reverse(f"warehouse:{name}", kwargs={"team_pk": team.pk, **kwargs})


# --- capabilities -----------------------------------------------------------


def test_a_member_reads_the_counts_and_only_the_leader_moves_goods():
    assert role_can(Role.LEADER, STOCK_VIEW)
    assert role_can(Role.LEADER, STOCK_MANAGE)
    assert STOCK_VIEW in capabilities_for(Role.MEMBER)
    assert STOCK_MANAGE not in capabilities_for(Role.MEMBER)


# --- buying from a supplier -------------------------------------------------


def test_a_purchase_with_lines_fills_the_yard_and_owes_their_total(merchant, yard, cement, sand):
    entry = buy(merchant, yard, (cement, 40, BAG), (sand, Decimal("2.5"), 30_000_000))

    assert entry.amount == 40 * BAG + 75_000_000
    assert balances(merchant)["UZS"].amount == entry.amount
    assert on_hand(yard, cement) == 40
    assert on_hand(yard, sand) == Decimal("2.5")
    assert entry.stock_movements.count() == 2


def test_a_line_cost_is_rounded_once_and_the_invoice_is_the_sum(merchant, yard, sand):
    # 0.333 m3 at 100.01 so'm is 33.30333 so'm: rounded half-up to 3330 minor units.
    entry = buy(merchant, yard, (sand, Decimal("0.333"), 10_001))
    line = entry.stock_movements.get()
    assert line.cost == 3330
    assert entry.amount == 3330


def test_an_amount_sent_beside_the_lines_must_agree_with_them(merchant, yard, cement):
    with pytest.raises(SupplierError) as exc:
        buy(merchant, yard, (cement, 10, BAG), amount=BAG)
    assert exc.value.code == "amount_mismatch"
    assert not SupplierEntry.objects.exists()


def test_goods_need_a_warehouse_and_a_warehouse_needs_goods(merchant, yard, cement):
    with pytest.raises(SupplierError) as exc:
        buy(merchant, None, (cement, 10, BAG))
    assert exc.value.code == "warehouse_required"

    with pytest.raises(SupplierError) as exc:
        record_entry(supplier=merchant, kind="purchase", amount=BAG, currency="UZS", warehouse=yard)
    assert exc.value.code == "lines_required"


def test_a_payment_lists_no_goods(merchant, yard, cement):
    with pytest.raises(SupplierError) as exc:
        record_entry(
            supplier=merchant,
            kind="payment",
            currency="UZS",
            warehouse=yard,
            lines=[{"product": cement, "quantity": 1, "unit_price": BAG}],
        )
    assert exc.value.code == "lines_not_allowed"


def test_a_purchase_without_lines_still_works_for_a_service(merchant):
    entry = record_entry(supplier=merchant, kind="purchase", amount=BAG, currency="UZS")
    assert entry.amount == BAG
    assert not StockMovement.objects.exists()


def test_time_is_not_stock(team, leader, merchant, yard):
    excavator = create_product(team=team, actor=leader, name="Excavator", unit="day", price=0)
    with pytest.raises(SupplierError) as exc:
        buy(merchant, yard, (excavator, 1, BAG))
    assert exc.value.code == "not_stockable"


def test_an_archived_product_is_not_bought_again(merchant, yard, cement):
    archive_product(product=cement)
    with pytest.raises(SupplierError) as exc:
        buy(merchant, yard, (cement, 1, BAG))
    assert exc.value.code == "product_archived"


def test_an_archived_product_is_not_counted_into_the_yard(yard, cement):
    adjust(warehouse=yard, product=cement, counted=5)
    archive_product(product=cement)

    # A surplus would be new goods under a retired line.
    with pytest.raises(StockError) as exc:
        adjust(warehouse=yard, product=cement, counted=8)
    assert exc.value.code == "product_archived"

    # A shortfall is still recorded: goods on the shelf can go missing.
    adjust(warehouse=yard, product=cement, counted=2)
    assert on_hand(yard, cement) == 2


def test_another_teams_warehouse_or_product_is_refused(merchant, other_team, outsider, cement):
    theirs = create_warehouse(team=other_team, actor=outsider, name="Their yard")
    with pytest.raises(SupplierError) as exc:
        buy(merchant, theirs, (cement, 1, BAG))
    assert exc.value.code == "wrong_team"
    assert not SupplierEntry.objects.exists()


def test_a_return_takes_goods_out_and_lowers_the_debt(merchant, yard, cement):
    buy(merchant, yard, (cement, 40, BAG))
    returned = record_entry(
        supplier=merchant,
        kind="return",
        currency="UZS",
        warehouse=yard,
        lines=[{"product": cement, "quantity": 5, "unit_price": BAG}],
    )
    assert returned.amount == -5 * BAG
    assert on_hand(yard, cement) == 35
    assert balances(merchant)["UZS"].amount == 35 * BAG


def test_returning_more_than_the_yard_holds_writes_nothing(merchant, yard, cement):
    buy(merchant, yard, (cement, 3, BAG))
    with pytest.raises(SupplierError) as exc:
        record_entry(
            supplier=merchant,
            kind="return",
            currency="UZS",
            warehouse=yard,
            lines=[{"product": cement, "quantity": 4, "unit_price": BAG}],
        )
    assert exc.value.code == "insufficient_stock"
    assert SupplierEntry.objects.count() == 1
    assert on_hand(yard, cement) == 3


def test_reversing_a_purchase_takes_its_goods_back_out(merchant, yard, cement, leader):
    purchase = buy(merchant, yard, (cement, 40, BAG))
    reversal = reverse_entry(entry=purchase, actor=leader, reason="Wrong merchant")

    assert on_hand(yard, cement) == 0
    assert balances(merchant)["UZS"].amount == 0
    line_reversal = reversal.stock_movements.get()
    assert line_reversal.kind == StockMovementKind.REVERSAL
    assert line_reversal.cost == -40 * BAG


def test_a_purchase_whose_goods_were_used_cannot_be_reversed(merchant, yard, cement):
    purchase = buy(merchant, yard, (cement, 40, BAG))
    write_off(warehouse=yard, product=cement, quantity=30, note="Foundation")

    with pytest.raises(SupplierError) as exc:
        reverse_entry(entry=purchase)
    assert exc.value.code == "insufficient_stock"
    assert balances(merchant)["UZS"].amount == 40 * BAG
    assert not hasattr(SupplierEntry.objects.get(pk=purchase.pk), "reversal")


def test_a_suppliers_goods_are_reversed_from_the_supplier(merchant, yard, cement):
    purchase = buy(merchant, yard, (cement, 40, BAG))
    with pytest.raises(StockError) as exc:
        reverse_movement(movement=purchase.stock_movements.get())
    assert exc.value.code == "reverse_at_source"


# --- the book ---------------------------------------------------------------


def test_a_write_off_takes_goods_away(yard, cement):
    adjust(warehouse=yard, product=cement, counted=10)
    movement = write_off(warehouse=yard, product=cement, quantity=4)
    assert movement.quantity == -4
    assert on_hand(yard, cement) == 6


def test_a_warehouse_never_holds_less_than_nothing(yard, cement):
    adjust(warehouse=yard, product=cement, counted=2)
    with pytest.raises(StockError) as exc:
        write_off(warehouse=yard, product=cement, quantity=3)
    assert exc.value.code == "insufficient_stock"
    assert on_hand(yard, cement) == 2


def test_a_transfer_is_two_rows_and_one_event(yard, site, cement):
    adjust(warehouse=yard, product=cement, counted=10)
    departure, arrival = transfer(source=yard, destination=site, product=cement, quantity=4)

    assert on_hand(yard, cement) == 6
    assert on_hand(site, cement) == 4
    assert arrival.transfer_from == departure


def test_reversing_either_half_of_a_transfer_undoes_both(yard, site, cement):
    adjust(warehouse=yard, product=cement, counted=10)
    _, arrival = transfer(source=yard, destination=site, product=cement, quantity=4)

    reverse_movement(movement=arrival, reason="Wrong site")
    assert on_hand(yard, cement) == 10
    assert on_hand(site, cement) == 0

    with pytest.raises(StockError) as exc:
        reverse_movement(movement=arrival)
    assert exc.value.code == "already_reversed"


def test_a_transfer_already_used_at_the_far_end_cannot_be_reversed(yard, site, cement):
    adjust(warehouse=yard, product=cement, counted=10)
    departure, _ = transfer(source=yard, destination=site, product=cement, quantity=4)
    write_off(warehouse=site, product=cement, quantity=4)

    with pytest.raises(StockError) as exc:
        reverse_movement(movement=departure)
    assert exc.value.code == "insufficient_stock"


def test_a_transfer_goes_somewhere_else(yard, cement):
    adjust(warehouse=yard, product=cement, counted=1)
    with pytest.raises(StockError) as exc:
        transfer(source=yard, destination=yard, product=cement, quantity=1)
    assert exc.value.code == "same_warehouse"


def test_a_stocktake_posts_the_difference_either_way(yard, cement):
    up = adjust(warehouse=yard, product=cement, counted=12)
    down = adjust(warehouse=yard, product=cement, counted=9)
    assert (up.quantity, down.quantity) == (12, -3)
    assert on_hand(yard, cement) == 9

    with pytest.raises(StockError) as exc:
        adjust(warehouse=yard, product=cement, counted=9)
    assert exc.value.code == "nothing_to_adjust"


def test_quantities_keep_three_places_and_no_more(yard, sand):
    adjust(warehouse=yard, product=sand, counted=Decimal("1.125"))
    with pytest.raises(StockError) as exc:
        write_off(warehouse=yard, product=sand, quantity=Decimal("0.0005"))
    assert exc.value.code == "bad_quantity"
    with pytest.raises(StockError):
        write_off(warehouse=yard, product=sand, quantity=0)


def test_a_row_cannot_be_edited(yard, cement):
    movement = adjust(warehouse=yard, product=cement, counted=5)
    movement.note = "changed"
    with pytest.raises(StockMovementImmutable):
        movement.save()


def test_the_database_refuses_a_write_off_that_adds_goods(yard, cement):
    with pytest.raises(IntegrityError), transaction.atomic():
        StockMovement.objects.create(
            warehouse=yard, product=cement, kind="write_off", quantity=5, occurred_on="2026-09-01"
        )


def test_the_database_refuses_a_purchase_line_without_its_invoice(yard, cement):
    with pytest.raises(IntegrityError), transaction.atomic():
        StockMovement.objects.create(
            warehouse=yard, product=cement, kind="purchase", quantity=5, occurred_on="2026-09-01"
        )


def test_counts_are_sums_per_place_and_per_team(yard, site, cement, sand, team):
    adjust(warehouse=yard, product=cement, counted=10)
    adjust(warehouse=site, product=cement, counted=3)
    adjust(warehouse=yard, product=sand, counted=Decimal("1.5"))
    write_off(warehouse=yard, product=sand, quantity=Decimal("1.5"))

    assert [(row["product"], row["quantity"]) for row in warehouse_stock(yard)] == [(cement, 10)]
    rows = team_stock(team)
    assert len(rows) == 1
    assert rows[0]["quantity"] == 13
    assert {place["warehouse"] for place in rows[0]["warehouses"]} == {yard, site}


# --- the directory ----------------------------------------------------------


def test_a_name_is_used_once_per_team(team, leader, yard):
    with pytest.raises(StockError) as exc:
        create_warehouse(team=team, actor=leader, name="main YARD")
    assert exc.value.code == "duplicate_name"


def test_only_an_empty_warehouse_is_archived(yard, cement):
    adjust(warehouse=yard, product=cement, counted=1)
    with pytest.raises(StockError) as exc:
        archive_warehouse(warehouse=yard)
    assert exc.value.code == "warehouse_not_empty"

    write_off(warehouse=yard, product=cement, quantity=1)
    archive_warehouse(warehouse=yard)
    yard.refresh_from_db()
    assert yard.is_archived

    with pytest.raises(StockError) as exc:
        adjust(warehouse=yard, product=cement, counted=1)
    assert exc.value.code == "warehouse_archived"

    restore_warehouse(warehouse=yard)
    adjust(warehouse=yard, product=cement, counted=1)


def test_a_reversal_puts_nothing_back_into_an_archived_warehouse(yard, site, cement):
    adjust(warehouse=yard, product=cement, counted=10)
    used = write_off(warehouse=yard, product=cement, quantity=10)
    archive_warehouse(warehouse=yard)

    # Undoing the write-off would leave ten bags in a yard nobody can see.
    with pytest.raises(StockError) as exc:
        reverse_movement(movement=used)
    assert exc.value.code == "warehouse_archived"
    assert on_hand(yard, cement) == 0

    yard.refresh_from_db()
    restore_warehouse(warehouse=yard)
    reverse_movement(movement=used)
    assert on_hand(yard, cement) == 10


def test_a_transfer_into_a_since_archived_warehouse_is_not_undone(yard, site, cement):
    adjust(warehouse=yard, product=cement, counted=4)
    departure, arrival = transfer(source=yard, destination=site, product=cement, quantity=4)
    write_off(warehouse=site, product=cement, quantity=4)
    archive_warehouse(warehouse=site)

    with pytest.raises(StockError) as exc:
        reverse_movement(movement=departure)
    assert exc.value.code == "warehouse_archived"
    assert on_hand(yard, cement) == 0


def test_a_purchase_into_a_since_archived_warehouse_is_not_undone(merchant, yard, cement):
    purchase = buy(merchant, yard, (cement, 5, BAG))
    write_off(warehouse=yard, product=cement, quantity=5)
    archive_warehouse(warehouse=yard)

    with pytest.raises(SupplierError) as exc:
        reverse_entry(entry=purchase)
    assert exc.value.code == "warehouse_archived"
    assert balances(merchant)["UZS"].amount == 5 * BAG


# --- over HTTP --------------------------------------------------------------


def test_the_leader_buys_with_lines_through_the_suppliers_endpoint(
    api_client, team, leader, merchant, yard, cement
):
    response = auth(api_client, leader).post(
        reverse("suppliers:entry-list", kwargs={"team_pk": team.pk, "supplier_pk": merchant.pk}),
        {
            "kind": "purchase",
            "currency": "UZS",
            "warehouse_id": str(yard.pk),
            "lines": [{"product_id": str(cement.pk), "quantity": "40", "unit_price": BAG}],
        },
        format="json",
    )
    assert response.status_code == 201, response.data
    assert response.data["amount"] == 40 * BAG
    [line] = response.data["lines"]
    assert line["quantity"] == "40.000"
    assert line["warehouse"]["name"] == "Main yard"
    assert on_hand(yard, cement) == 40


def test_neither_an_amount_nor_lines_is_a_400(api_client, team, leader, merchant):
    response = auth(api_client, leader).post(
        reverse("suppliers:entry-list", kwargs={"team_pk": team.pk, "supplier_pk": merchant.pk}),
        {"kind": "purchase", "currency": "UZS"},
        format="json",
    )
    assert response.status_code == 400


def test_another_teams_product_on_an_invoice_is_a_404(
    api_client, team, leader, merchant, yard, other_team, outsider
):
    theirs = create_product(team=other_team, actor=outsider, name="Their cement", price=0)
    response = auth(api_client, leader).post(
        reverse("suppliers:entry-list", kwargs={"team_pk": team.pk, "supplier_pk": merchant.pk}),
        {
            "kind": "purchase",
            "warehouse_id": str(yard.pk),
            "lines": [{"product_id": str(theirs.pk), "quantity": "1", "unit_price": 1}],
        },
        format="json",
    )
    assert response.status_code == 404


def test_a_member_sees_the_counts_but_not_what_the_goods_cost(
    api_client, team, member, merchant, yard, cement
):
    buy(merchant, yard, (cement, 40, BAG))
    client = auth(api_client, member)

    stock = client.get(url("warehouse-stock", team, pk=yard.pk))
    assert stock.status_code == 200
    assert stock.data[0]["quantity"] == "40.000"

    movements = client.get(url("movement-list", team))
    assert movements.status_code == 200
    [row] = movements.data["results"]
    assert row["supplier"]["name"] == "Qurilish Mollari"
    assert (row["unit_price"], row["cost"], row["currency"]) == (None, None, None)


def test_the_leader_sees_what_the_goods_cost(api_client, team, leader, merchant, yard, cement):
    buy(merchant, yard, (cement, 40, BAG))
    [row] = auth(api_client, leader).get(url("movement-list", team)).data["results"]
    assert (row["unit_price"], row["cost"], row["currency"]) == (BAG, 40 * BAG, "UZS")


def test_a_member_cannot_move_goods(api_client, team, member, yard, cement):
    adjust(warehouse=yard, product=cement, counted=5)
    response = auth(api_client, member).post(
        url("warehouse-write-off", team, pk=yard.pk),
        {"product_id": str(cement.pk), "quantity": "1"},
        format="json",
    )
    assert response.status_code == 403
    assert on_hand(yard, cement) == 5


def test_writing_off_too_much_is_a_409(api_client, team, leader, yard, cement):
    adjust(warehouse=yard, product=cement, counted=1)
    response = auth(api_client, leader).post(
        url("warehouse-write-off", team, pk=yard.pk),
        {"product_id": str(cement.pk), "quantity": "2"},
        format="json",
    )
    assert response.status_code == 409
    assert response.data["error"]["code"] == "insufficient_stock"


def test_a_transfer_and_its_reversal_over_http(api_client, team, leader, yard, site, cement):
    adjust(warehouse=yard, product=cement, counted=10)
    client = auth(api_client, leader)
    response = client.post(
        url("transfer", team),
        {
            "source_id": str(yard.pk),
            "destination_id": str(site.pk),
            "product_id": str(cement.pk),
            "quantity": "4",
        },
        format="json",
    )
    assert response.status_code == 201, response.data
    assert response.data["arrival"]["counterpart"]["name"] == "Main yard"
    assert response.data["departure"]["counterpart"]["name"] == "Chilonzor site"

    response = client.post(
        url("movement-reverse", team, pk=response.data["departure"]["id"]),
        {"reason": "Wrong site"},
        format="json",
    )
    assert response.status_code == 201
    assert on_hand(site, cement) == 0


def test_a_stocktake_over_http(api_client, team, leader, yard, cement):
    response = auth(api_client, leader).post(
        url("warehouse-adjust", team, pk=yard.pk),
        {"product_id": str(cement.pk), "counted": "7.5"},
        format="json",
    )
    assert response.status_code == 201
    assert response.data["quantity"] == "7.500"


def test_the_team_stock_lists_every_place(api_client, team, member, yard, site, cement):
    adjust(warehouse=yard, product=cement, counted=10)
    adjust(warehouse=site, product=cement, counted=2)
    [row] = auth(api_client, member).get(url("team-stock", team)).data
    assert row["quantity"] == "12.000"
    assert [place["warehouse"]["name"] for place in row["warehouses"]] == [
        "Chilonzor site",
        "Main yard",
    ]


def test_archiving_a_full_warehouse_is_a_409(api_client, team, leader, yard, cement):
    adjust(warehouse=yard, product=cement, counted=1)
    response = auth(api_client, leader).delete(url("warehouse-detail", team, pk=yard.pk))
    assert response.status_code == 409
    assert response.data["error"]["code"] == "warehouse_not_empty"


def test_another_teams_warehouses_are_a_404(api_client, outsider, team, yard):
    response = auth(api_client, outsider).get(url("warehouse-detail", team, pk=yard.pk))
    assert response.status_code == 404


@ENFORCED
def test_a_lapsed_team_reads_its_stock_and_cannot_move_it(api_client, team, leader, yard, cement):
    adjust(warehouse=yard, product=cement, counted=5)
    client = auth(api_client, leader)
    assert client.get(url("warehouse-stock", team, pk=yard.pk)).status_code == 200
    response = client.post(
        url("warehouse-write-off", team, pk=yard.pk),
        {"product_id": str(cement.pk), "quantity": "1"},
        format="json",
    )
    assert response.status_code == 402


def test_warehouses_are_locked_in_primary_key_order(yard, site):
    """Two transfers locking the same pair must take the locks in one order.

    The order is the query's, so the test reads the SQL rather than the result.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from apps.warehouse.stock import _lock

    with CaptureQueriesContext(connection) as ctx:
        _lock([site, yard])

    sql = ctx.captured_queries[-1]["sql"]
    assert 'ORDER BY "warehouse_warehouse"."id" ASC' in sql


# --- backdated movements ----------------------------------------------------


def test_a_backdated_write_off_cannot_take_goods_that_had_not_arrived(yard, cement):
    from datetime import date

    adjust(warehouse=yard, product=cement, counted=10, occurred_on=date(2026, 3, 10))

    # Today's total covers it; the shelf on 1 March did not.
    with pytest.raises(StockError) as exc:
        write_off(warehouse=yard, product=cement, quantity=4, occurred_on=date(2026, 3, 1))
    assert exc.value.code == "insufficient_stock"
    assert "from 2026-03-01 on" in str(exc.value)

    write_off(warehouse=yard, product=cement, quantity=4, occurred_on=date(2026, 3, 10))
    assert on_hand(yard, cement) == 6


def test_a_backdated_write_off_cannot_empty_a_later_day(yard, site, cement):
    from datetime import date

    adjust(warehouse=yard, product=cement, counted=10, occurred_on=date(2026, 3, 1))
    transfer(
        source=yard, destination=site, product=cement, quantity=8, occurred_on=date(2026, 3, 5)
    )
    adjust(warehouse=yard, product=cement, counted=12, occurred_on=date(2026, 3, 9))

    # Ten on the 3rd, but the 5th would drop to -3 and the book would show it.
    with pytest.raises(StockError) as exc:
        write_off(warehouse=yard, product=cement, quantity=5, occurred_on=date(2026, 3, 3))
    assert exc.value.code == "insufficient_stock"

    write_off(warehouse=yard, product=cement, quantity=2, occurred_on=date(2026, 3, 3))


def test_a_backdated_stocktake_compares_with_that_day_s_count(yard, cement):
    from datetime import date

    adjust(warehouse=yard, product=cement, counted=10, occurred_on=date(2026, 3, 1))
    adjust(warehouse=yard, product=cement, counted=15, occurred_on=date(2026, 3, 10))

    # On 5 March the book said 10; the clipboard said 9. One bag short then,
    # and every later count one lower.
    shortfall = adjust(warehouse=yard, product=cement, counted=9, occurred_on=date(2026, 3, 5))
    assert shortfall.quantity == -1
    assert on_hand(yard, cement) == 14


def test_goods_that_cost_nothing_still_arrive_on_their_invoice(merchant, yard, cement):
    free = buy(merchant, yard, (cement, 3, 0))

    # Three bags in the yard, nothing owed, and the invoice they came on.
    assert free.amount == 0
    assert on_hand(yard, cement) == 3
    assert balances(merchant)["UZS"].amount == 0
    assert StockMovement.objects.get(supplier_entry=free).cost == 0

    # And they can be sent back the way they came.
    reverse_entry(entry=free)
    assert on_hand(yard, cement) == 0


def test_an_amount_of_nothing_is_still_refused_without_goods(merchant):
    for kind in ("purchase", "payment", "return"):
        with pytest.raises(SupplierError) as exc:
            record_entry(supplier=merchant, kind=kind, amount=0, currency="UZS")
        assert exc.value.code == "bad_amount"
