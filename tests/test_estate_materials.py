"""Material norms, and a building's plan against what the stock book says it used.

A norm is a plan and is edited freely; what was used is only ever the stock
book's write-offs tagged with the building, so a reversed write-off hands the
plan its goods back and nothing is kept in step by hand.
"""

from datetime import date
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.urls import reverse

from apps.estate import services
from apps.estate.reports import material_plan
from apps.estate.services import EstateError
from apps.products.services import create_product
from apps.teams.services import create_team
from apps.warehouse.models import StockMovement, StockMovementKind
from apps.warehouse.services import StockError, create_warehouse
from apps.warehouse.stock import adjust, reverse_movement, write_off

User = get_user_model()
pytestmark = pytest.mark.django_db

# 45 000.00 so'm a bag.
BAG = 4_500_000


@pytest.fixture
def leader(db):
    return User.objects.create_user(phone="+998901112233", first_name="Lead")


@pytest.fixture
def team(leader):
    return create_team(name="Brigade 7", created_by=leader)


@pytest.fixture
def block(team, leader):
    site = services.create_site(team=team, actor=leader, name="Sector 1")
    return services.create_building(team=team, site=site, name="Block A", floors=5)


@pytest.fixture
def layout(team):
    return services.create_layout(team=team, name="2 rooms", area="65")


@pytest.fixture
def cement(team, leader):
    return create_product(team=team, actor=leader, name="Cement M400", unit="piece", price=BAG)


@pytest.fixture
def yard(team, leader):
    return create_warehouse(team=team, actor=leader, name="Main yard")


def plan_row(building, product):
    return next(row for row in material_plan(building)["rows"] if row["product"] == product)


def test_the_plan_is_building_norms_plus_layout_norms_times_homes(block, layout, cement, yard):
    services.generate_units(building=block, floor_from=1, floor_to=5, layouts=[layout] * 4)
    services.set_norm(product=cement, quantity="150", layout=layout)
    services.set_norm(product=cement, quantity="2000", building=block)
    adjust(warehouse=yard, product=cement, counted=1000)

    row = plan_row(block, cement)

    assert row["planned"] == Decimal("5000")  # 2000 + 20 homes × 150
    assert row["used"] == 0
    assert row["in_stock"] == Decimal("1000")
    assert row["to_buy"] == Decimal("4000")
    assert row["estimated_cost"] == 5000 * BAG


def test_used_is_write_offs_tagged_with_the_building_and_a_reversal_gives_them_back(
    block, cement, yard, team, leader
):
    services.set_norm(product=cement, quantity="100", building=block)
    adjust(warehouse=yard, product=cement, counted=500)
    used = write_off(warehouse=yard, product=cement, quantity=30, building=block)
    write_off(warehouse=yard, product=cement, quantity=5)  # broken in the van: no building

    row = plan_row(block, cement)
    assert (row["used"], row["remaining"], row["in_stock"]) == (30, 70, 465)

    reverse_movement(movement=used)
    assert plan_row(block, cement)["used"] == 0
    reversal = StockMovement.objects.get(reverses=used)
    assert reversal.building == block


def test_goods_used_without_a_plan_still_show_up(block, cement, yard):
    adjust(warehouse=yard, product=cement, counted=10)
    write_off(warehouse=yard, product=cement, quantity=4, building=block)
    row = plan_row(block, cement)
    assert (row["planned"], row["used"], row["remaining"]) == (0, 4, 0)


def test_only_consumption_names_a_building(block, cement, yard):
    """A stocktake or a transfer tagged with a building would count as used on it."""
    row = StockMovement(
        warehouse=yard,
        product=cement,
        kind=StockMovementKind.ADJUSTMENT,
        quantity=1,
        occurred_on=date.today(),
        building=block,
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        row.save()


def test_another_teams_building_is_not_written_off_to(cement, yard):
    stranger = User.objects.create_user(phone="+998903334455")
    other = create_team(name="Other", created_by=stranger)
    other_site = services.create_site(team=other, name="Theirs")
    theirs = services.create_building(team=other, site=other_site, name="X", floors=1)
    adjust(warehouse=yard, product=cement, counted=10)
    with pytest.raises(StockError) as exc:
        write_off(warehouse=yard, product=cement, quantity=1, building=theirs)
    assert exc.value.code == "wrong_team"


def test_a_norm_of_zero_removes_the_line(block, cement):
    services.set_norm(product=cement, quantity="10", building=block)
    assert services.set_norm(product=cement, quantity="0", building=block) is None
    assert block.norms.count() == 0


def test_time_is_not_a_material(team, leader, block):
    hire = create_product(team=team, actor=leader, name="Excavator", unit="day", price=0)
    with pytest.raises(EstateError) as exc:
        services.set_norm(product=hire, quantity="3", building=block)
    assert exc.value.code == "not_stockable"


def test_write_off_to_a_building_and_read_the_plan_through_the_api(
    api_client, team, leader, block, layout, cement, yard
):
    api_client.force_authenticate(user=leader)
    services.create_unit(building=block, floor=1, number="1", layout=layout)
    response = api_client.post(
        reverse("estate:layout-norms", kwargs={"team_pk": team.pk, "pk": layout.pk}),
        {"product_id": str(cement.pk), "quantity": "40"},
        format="json",
    )
    assert response.status_code == 200, response.data
    assert response.data[0]["quantity"] == "40.000"

    adjust(warehouse=yard, product=cement, counted=100)
    response = api_client.post(
        reverse("warehouse:warehouse-write-off", kwargs={"team_pk": team.pk, "pk": yard.pk}),
        {"product_id": str(cement.pk), "quantity": "15", "building_id": str(block.pk)},
        format="json",
    )
    assert response.status_code == 201, response.data
    assert response.data["building"]["id"] == str(block.pk)

    plan = api_client.get(
        reverse("estate:building-materials", kwargs={"team_pk": team.pk, "pk": block.pk})
    )
    assert plan.status_code == 200
    (row,) = plan.data["rows"]
    assert (row["planned"], row["used"], row["remaining"]) == ("40.000", "15.000", "25.000")
    assert plan.data["estimated_cost"] == [{"currency": "UZS", "amount": 40 * BAG}]
