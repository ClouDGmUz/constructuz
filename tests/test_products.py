"""The price list: what a team sells, and who may change what it costs.

The cashbox tests guard a book nobody may rewrite. These guard the opposite
case on purpose — a price list is *meant* to change — so what is worth proving
here is the line between changing a price and losing the row a past quote
named, and the line between a member who reads the list and a leader who sets
it.
"""

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import override_settings
from django.urls import reverse

from apps.billing.models import Plan
from apps.billing.money import Money
from apps.billing.services import mark_invoice_paid, subscribe
from apps.crm.models import Currency
from apps.products.models import Product, ProductUnit
from apps.products.services import (
    ProductError,
    archive_product,
    create_category,
    create_product,
    restore_product,
    update_category,
    update_product,
)
from apps.teams.roles import (
    PRODUCT_MANAGE,
    PRODUCT_VIEW,
    Role,
    capabilities_for,
    role_can,
)
from apps.teams.services import add_member_by_phone, create_team

User = get_user_model()
pytestmark = pytest.mark.django_db

LEADER_PHONE = "+998901112233"
MEMBER_PHONE = "+998902223344"
OUTSIDER_PHONE = "+998903334455"

# 12 000.00 so'm a bag of cement, 95 000.00 a square metre of plaster.
UZS_12K = 1_200_000
UZS_95K = 9_500_000
USD_95 = 9_500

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
def category(team):
    return create_category(team=team, name="Finishing materials")


@pytest.fixture
def cement(team, leader):
    return create_product(
        team=team, actor=leader, name="Cement M400", price=UZS_12K, unit=ProductUnit.KILOGRAM
    )


@pytest.fixture
def plan(db) -> Plan:
    return Plan.objects.create(
        code="team",
        name="Team",
        currency="UZS",
        price=Money.from_major("290000", "UZS").amount,
        seat_price=Money.from_major("45000", "UZS").amount,
        included_seats=5,
        period=Plan.Period.MONTHLY,
    )


def auth(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


def products_url(team):
    return reverse("products:product-list", kwargs={"team_pk": team.pk})


def product_url(team, product):
    return reverse("products:product-detail", kwargs={"team_pk": team.pk, "pk": product.pk})


def restore_url(team, product):
    return reverse("products:product-restore", kwargs={"team_pk": team.pk, "pk": product.pk})


def categories_url(team):
    return reverse("products:category-list", kwargs={"team_pk": team.pk})


def category_url(team, category):
    return reverse("products:category-detail", kwargs={"team_pk": team.pk, "pk": category.pk})


# --- capabilities -----------------------------------------------------------


def test_a_member_reads_the_price_list_and_does_not_set_it():
    assert role_can(Role.LEADER, PRODUCT_VIEW)
    assert role_can(Role.LEADER, PRODUCT_MANAGE)
    assert role_can(Role.MEMBER, PRODUCT_VIEW)
    assert PRODUCT_MANAGE not in capabilities_for(Role.MEMBER)


# --- what the database refuses to store -------------------------------------


def test_a_negative_price_is_not_storable(team):
    with pytest.raises(IntegrityError), transaction.atomic():
        Product.objects.create(team=team, code="rebate", name="Rebate", price=-1)


def test_two_products_cannot_share_a_code_on_one_team(team, cement):
    with pytest.raises(IntegrityError), transaction.atomic():
        Product.objects.create(team=team, code=cement.code, name="Cement again", price=UZS_12K)


def test_two_teams_may_use_the_same_code(team, other_team, outsider, cement):
    twin = create_product(team=other_team, actor=outsider, name="Cement M400", price=UZS_12K)
    assert twin.code == cement.code
    assert twin.team_id != cement.team_id


def test_a_category_products_sit_in_cannot_be_deleted(team, category, leader):
    create_product(team=team, actor=leader, name="Plaster", price=UZS_95K, category=category)
    with pytest.raises(ProtectedError):
        category.delete()


# --- the service ------------------------------------------------------------


def test_a_code_is_derived_from_the_name(team, leader):
    product = create_product(team=team, actor=leader, name="Excavator day rate", price=0)
    assert product.code == "excavator_day_rate"


def test_a_duplicate_name_is_refused_rather_than_suffixed(team, leader, cement):
    with pytest.raises(ProductError) as exc:
        create_product(team=team, actor=leader, name="Cement M400", price=UZS_12K)
    assert exc.value.code == "duplicate_product"


def test_zero_is_a_price_and_negative_is_not(team, leader):
    assert create_product(team=team, actor=leader, name="Site visit", price=0).price == 0
    with pytest.raises(ProductError) as exc:
        create_product(team=team, actor=leader, name="Rebate", price=-500)
    assert exc.value.code == "negative_price"


def test_a_product_cannot_sit_in_another_teams_category(team, other_team, leader, outsider):
    theirs = create_category(team=other_team, name="Theirs")
    with pytest.raises(ProductError) as exc:
        create_product(team=team, actor=leader, name="Plaster", price=UZS_95K, category=theirs)
    assert exc.value.code == "foreign_category"


def test_a_price_is_meant_to_change(cement):
    update_product(product=cement, price=UZS_95K)
    cement.refresh_from_db()
    assert cement.price == UZS_95K


def test_a_code_does_not_change_with_the_name(cement):
    original = cement.code
    update_product(product=cement, name="Cement M500")
    cement.refresh_from_db()
    assert cement.name == "Cement M500"
    assert cement.code == original


def test_archiving_keeps_the_row(cement):
    archive_product(product=cement)
    cement.refresh_from_db()
    assert cement.is_archived is True
    assert Product.objects.filter(pk=cement.pk).exists()

    with pytest.raises(ProductError) as exc:
        archive_product(product=cement)
    assert exc.value.code == "already_archived"

    restore_product(product=cement)
    cement.refresh_from_db()
    assert cement.is_active is True


def test_restoring_something_live_is_refused(cement):
    with pytest.raises(ProductError) as exc:
        restore_product(product=cement)
    assert exc.value.code == "not_archived"


def test_a_retired_category_keeps_its_products(team, leader, category):
    product = create_product(
        team=team, actor=leader, name="Plaster", price=UZS_95K, category=category
    )
    update_category(category=category, is_active=False)
    product.refresh_from_db()
    assert product.category_id == category.pk


def test_a_new_row_lands_at_the_bottom(team, leader, cement):
    later = create_product(team=team, actor=leader, name="Sand", price=UZS_12K)
    assert later.sort_order > cement.sort_order


def test_an_unknown_unit_or_currency_is_refused(team, leader):
    with pytest.raises(ProductError) as exc:
        create_product(team=team, actor=leader, name="Rope", price=UZS_12K, unit="fathom")
    assert exc.value.code == "bad_unit"

    with pytest.raises(ProductError) as exc:
        create_product(team=team, actor=leader, name="Rope", price=UZS_12K, currency="XXX")
    assert exc.value.code == "bad_currency"


# --- the API ----------------------------------------------------------------


def test_the_leader_adds_a_line(api_client, team, leader, category):
    response = auth(api_client, leader).post(
        products_url(team),
        {
            "name": "Plaster, machine applied",
            "price": UZS_95K,
            "unit": ProductUnit.SQUARE_METRE,
            "category_id": str(category.pk),
        },
        format="json",
    )
    assert response.status_code == 201
    assert response.data["price"] == UZS_95K
    assert response.data["currency"] == Currency.UZS
    assert response.data["category"]["code"] == category.code
    assert response.data["price_display"].endswith("UZS")


def test_a_member_reads_the_list_but_cannot_price_it(api_client, team, member, cement):
    client = auth(api_client, member)

    listed = client.get(products_url(team))
    assert listed.status_code == 200
    assert [row["code"] for row in listed.data["results"]] == [cement.code]

    refused = client.patch(product_url(team, cement), {"price": 1}, format="json")
    assert refused.status_code == 403


def test_a_team_the_caller_is_not_on_is_a_404(api_client, other_team, leader):
    response = auth(api_client, leader).get(products_url(other_team))
    assert response.status_code == 404


def test_a_duplicate_is_a_409(api_client, team, leader, cement):
    response = auth(api_client, leader).post(
        products_url(team), {"name": "Cement M400", "price": UZS_12K}, format="json"
    )
    assert response.status_code == 409
    assert response.data["error"]["code"] == "duplicate_product"


def test_a_negative_price_is_a_400(api_client, team, leader):
    response = auth(api_client, leader).post(
        products_url(team), {"name": "Rebate", "price": -5}, format="json"
    )
    assert response.status_code == 400


def test_delete_archives_and_restore_brings_it_back(api_client, team, leader, cement):
    client = auth(api_client, leader)

    assert client.delete(product_url(team, cement)).status_code == 204

    listed = client.get(products_url(team))
    assert listed.data["results"] == []

    archived = client.get(products_url(team), {"archived": "true"})
    assert [row["code"] for row in archived.data["results"]] == [cement.code]

    restored = client.post(restore_url(team, cement))
    assert restored.status_code == 200
    assert restored.data["is_active"] is True


def test_the_list_filters_and_searches(api_client, team, leader, category, cement):
    create_product(
        team=team,
        actor=leader,
        name="Plaster",
        price=USD_95,
        currency=Currency.USD,
        category=category,
    )
    client = auth(api_client, leader)

    by_currency = client.get(products_url(team), {"currency": Currency.USD})
    assert [row["name"] for row in by_currency.data["results"]] == ["Plaster"]

    by_category = client.get(products_url(team), {"category": str(category.pk)})
    assert [row["name"] for row in by_category.data["results"]] == ["Plaster"]

    uncategorised = client.get(products_url(team), {"uncategorised": "true"})
    assert [row["name"] for row in uncategorised.data["results"]] == [cement.name]

    searched = client.get(products_url(team), {"search": "cement"})
    assert [row["name"] for row in searched.data["results"]] == [cement.name]

    dear = client.get(products_url(team), {"price_min": UZS_12K + 1})
    assert dear.data["results"] == []


def test_the_categories_are_a_bare_list_with_counts(api_client, team, leader, category):
    create_product(team=team, actor=leader, name="Plaster", price=UZS_95K, category=category)
    response = auth(api_client, leader).get(categories_url(team))

    assert response.status_code == 200
    assert isinstance(response.data, list)
    assert response.data[0]["product_count"] == 1


def test_a_retired_category_leaves_the_picker(api_client, team, leader, category):
    client = auth(api_client, leader)
    assert (
        client.patch(category_url(team, category), {"is_active": False}, format="json").status_code
        == 200
    )

    assert client.get(categories_url(team)).data == []
    assert len(client.get(categories_url(team), {"include_retired": "true"}).data) == 1


def test_a_category_is_never_deleted_through_the_api(api_client, team, leader, category):
    response = auth(api_client, leader).delete(category_url(team, category))
    assert response.status_code == 405


def test_a_product_cannot_be_replaced_wholesale(api_client, team, leader, cement):
    response = auth(api_client, leader).put(
        product_url(team, cement), {"name": "Cement", "price": UZS_12K}, format="json"
    )
    assert response.status_code == 405


# --- the paywall ------------------------------------------------------------


@ENFORCED
def test_a_lapsed_team_reads_its_price_list_and_cannot_change_it(api_client, team, leader, cement):
    client = auth(api_client, leader)

    assert client.get(products_url(team)).status_code == 200

    walled = client.post(products_url(team), {"name": "Sand", "price": UZS_12K}, format="json")
    assert walled.status_code == 402


@ENFORCED
def test_a_paid_team_prices_its_list(api_client, team, leader, plan):
    invoice = subscribe(team=team, plan=plan, actor=leader)
    mark_invoice_paid(invoice=invoice, gateway="manual", external_id="tx-products")

    response = auth(api_client, leader).post(
        products_url(team), {"name": "Sand", "price": UZS_12K}, format="json"
    )
    assert response.status_code == 201


def test_a_line_is_repriced_and_refiled_through_the_api(api_client, team, leader, cement, category):
    client = auth(api_client, leader)

    moved = client.patch(
        product_url(team, cement),
        {
            "price": UZS_95K,
            "currency": Currency.USD,
            "unit": ProductUnit.TONNE,
            "description": "Bagged, delivered to site.",
            "category_id": str(category.pk),
            "sort_order": 5,
        },
        format="json",
    )
    assert moved.status_code == 200
    assert moved.data["price"] == UZS_95K
    assert moved.data["currency"] == Currency.USD
    assert moved.data["unit"] == ProductUnit.TONNE
    assert moved.data["category"]["code"] == category.code
    assert moved.data["sort_order"] == 5

    cleared = client.patch(product_url(team, cement), {"category_id": None}, format="json")
    assert cleared.data["category"] is None


def test_another_teams_category_is_not_findable_on_a_patch(
    api_client, team, other_team, leader, cement
):
    theirs = create_category(team=other_team, name="Theirs")
    response = auth(api_client, leader).patch(
        product_url(team, cement), {"category_id": str(theirs.pk)}, format="json"
    )
    assert response.status_code == 404


def test_archiving_twice_is_a_409(api_client, team, leader, cement):
    client = auth(api_client, leader)
    assert client.delete(product_url(team, cement)).status_code == 204

    again = client.delete(product_url(team, cement))
    assert again.status_code == 409
    assert again.data["error"]["code"] == "already_archived"

    live = client.post(restore_url(team, cement))
    assert live.status_code == 200
    assert client.post(restore_url(team, cement)).status_code == 409


def test_a_category_is_added_and_renamed_through_the_api(api_client, team, leader):
    client = auth(api_client, leader)

    created = client.post(categories_url(team), {"name": "Roofing"}, format="json")
    assert created.status_code == 201
    assert created.data["code"] == "roofing"
    assert created.data["product_count"] == 0

    twice = client.post(categories_url(team), {"name": "Roofing"}, format="json")
    assert twice.status_code == 409
    assert twice.data["error"]["code"] == "duplicate_category"

    renamed = client.patch(
        reverse(
            "products:category-detail",
            kwargs={"team_pk": team.pk, "pk": created.data["id"]},
        ),
        {"name": "Roofing and gutters", "sort_order": 1},
        format="json",
    )
    assert renamed.status_code == 200
    assert renamed.data["name"] == "Roofing and gutters"
    assert renamed.data["code"] == "roofing"
    assert renamed.data["sort_order"] == 1


def test_a_member_may_not_add_a_category(api_client, team, member):
    response = auth(api_client, member).post(
        categories_url(team), {"name": "Roofing"}, format="json"
    )
    assert response.status_code == 403


def test_a_name_with_nothing_to_slugify_is_refused(team, leader):
    with pytest.raises(ProductError) as exc:
        create_product(team=team, actor=leader, name="!!!", price=UZS_12K)
    assert exc.value.code == "bad_code"

    with pytest.raises(ProductError) as exc:
        create_category(team=team, name="   ")
    assert exc.value.code == "name_required"


def test_a_price_is_a_whole_number_of_minor_units(team, leader):
    with pytest.raises(ProductError) as exc:
        create_product(team=team, actor=leader, name="Cement", price="12000")
    assert exc.value.code == "bad_price"
