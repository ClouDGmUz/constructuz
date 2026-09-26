"""Suppliers: who a team buys from, and who may change that list.

A directory, not a book — nothing here holds an amount — so what is worth
proving is the client list's pair of rules carried over: a phone number is one
supplier per team, however it was typed, and a supplier is archived rather than
lost. Plus the usual line between a member who reads and a leader who decides.
"""

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.urls import reverse

from apps.suppliers.models import Supplier
from apps.suppliers.services import (
    SupplierError,
    archive_supplier,
    create_supplier,
    restore_supplier,
    update_supplier,
)
from apps.teams.roles import SUPPLIER_MANAGE, SUPPLIER_VIEW, Role, capabilities_for, role_can
from apps.teams.services import add_member_by_phone, create_team

User = get_user_model()
pytestmark = pytest.mark.django_db

LEADER_PHONE = "+998901112233"
MEMBER_PHONE = "+998902223344"
OUTSIDER_PHONE = "+998903334455"
MERCHANT_PHONE = "+998935556677"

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
def merchant(team, leader):
    return create_supplier(
        team=team,
        actor=leader,
        name="Qurilish Materiallari",
        contact_name="Anvar",
        phone=MERCHANT_PHONE,
        address="Chilonzor bozori",
    )


def auth(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


def suppliers_url(team):
    return reverse("suppliers:supplier-list", kwargs={"team_pk": team.pk})


def supplier_url(team, supplier):
    return reverse("suppliers:supplier-detail", kwargs={"team_pk": team.pk, "pk": supplier.pk})


def restore_url(team, supplier):
    return reverse("suppliers:supplier-restore", kwargs={"team_pk": team.pk, "pk": supplier.pk})


# --- capabilities -----------------------------------------------------------


def test_a_member_reads_the_suppliers_and_does_not_change_them():
    assert role_can(Role.LEADER, SUPPLIER_VIEW)
    assert role_can(Role.LEADER, SUPPLIER_MANAGE)
    assert role_can(Role.MEMBER, SUPPLIER_VIEW)
    assert SUPPLIER_MANAGE not in capabilities_for(Role.MEMBER)


# --- the rules --------------------------------------------------------------


def test_a_phone_is_stored_in_e164_however_it_was_typed(team, leader):
    supplier = create_supplier(team=team, actor=leader, name="Beton zavodi", phone="93 555 66 77")
    assert supplier.phone == MERCHANT_PHONE


def test_a_phone_is_one_supplier_per_team(team, leader, merchant):
    with pytest.raises(SupplierError) as exc:
        create_supplier(team=team, actor=leader, name="Somebody else", phone="935556677")
    assert exc.value.code == "duplicate_phone"


def test_the_database_refuses_a_second_row_on_one_number(team, merchant):
    with pytest.raises(IntegrityError), transaction.atomic():
        Supplier.objects.create(team=team, name="Twin", phone=MERCHANT_PHONE)


def test_suppliers_without_a_phone_do_not_collide(team, leader):
    create_supplier(team=team, actor=leader, name="Shop on the corner")
    create_supplier(team=team, actor=leader, name="Market stall")
    assert Supplier.objects.for_team(team).count() == 2


def test_two_teams_may_buy_from_one_number(team, other_team, outsider, merchant):
    create_supplier(team=other_team, actor=outsider, name="Same merchant", phone=MERCHANT_PHONE)


def test_a_name_is_not_unique(team, leader, merchant):
    create_supplier(team=team, actor=leader, name=merchant.name)
    assert Supplier.objects.for_team(team).filter(name=merchant.name).count() == 2


def test_a_name_is_required_and_a_bad_phone_refused(team, leader):
    with pytest.raises(SupplierError) as exc:
        create_supplier(team=team, actor=leader, name="   ")
    assert exc.value.code == "name_required"

    with pytest.raises(SupplierError) as exc:
        create_supplier(team=team, actor=leader, name="Beton", phone="12")
    assert exc.value.code == "bad_phone"


def test_an_archived_supplier_still_holds_its_number(team, leader, merchant):
    archive_supplier(supplier=merchant)
    with pytest.raises(SupplierError) as exc:
        create_supplier(team=team, actor=leader, name="New", phone=MERCHANT_PHONE)
    assert exc.value.code == "duplicate_phone"


def test_archiving_keeps_the_row_and_restoring_brings_it_back(merchant):
    archive_supplier(supplier=merchant)
    merchant.refresh_from_db()
    assert merchant.is_archived

    with pytest.raises(SupplierError) as exc:
        archive_supplier(supplier=merchant)
    assert exc.value.code == "already_archived"

    restore_supplier(supplier=merchant)
    merchant.refresh_from_db()
    assert merchant.is_active

    with pytest.raises(SupplierError) as exc:
        restore_supplier(supplier=merchant)
    assert exc.value.code == "not_archived"


def test_an_update_may_clear_the_phone_and_keeps_its_own_number(merchant):
    update_supplier(supplier=merchant, phone=MERCHANT_PHONE, contact_name="  Bobur ")
    merchant.refresh_from_db()
    assert merchant.contact_name == "Bobur"

    update_supplier(supplier=merchant, phone="")
    merchant.refresh_from_db()
    assert merchant.phone == ""


# --- the API ----------------------------------------------------------------


def test_the_leader_adds_a_supplier(api_client, team, leader):
    response = auth(api_client, leader).post(
        suppliers_url(team),
        {"name": "Beton zavodi", "phone": "93 555 66 77", "contact_name": "Anvar"},
        format="json",
    )
    assert response.status_code == 201, response.data
    assert response.data["phone"] == MERCHANT_PHONE
    assert response.data["created_by"]["id"] == str(leader.pk)


def test_a_member_reads_the_list_but_cannot_change_it(api_client, team, member, merchant):
    client = auth(api_client, member)

    listed = client.get(suppliers_url(team))
    assert listed.status_code == 200
    assert [row["name"] for row in listed.data["results"]] == [merchant.name]

    assert client.post(suppliers_url(team), {"name": "X"}, format="json").status_code == 403
    assert (
        client.patch(supplier_url(team, merchant), {"name": "X"}, format="json").status_code == 403
    )
    assert client.delete(supplier_url(team, merchant)).status_code == 403


def test_a_team_the_caller_is_not_on_is_a_404(api_client, other_team, leader):
    assert auth(api_client, leader).get(suppliers_url(other_team)).status_code == 404


def test_another_teams_supplier_is_not_findable(api_client, team, other_team, outsider, merchant):
    response = auth(api_client, outsider).get(supplier_url(other_team, merchant))
    assert response.status_code == 404


def test_a_duplicate_phone_is_a_409_and_a_bad_one_a_400(api_client, team, leader, merchant):
    client = auth(api_client, leader)

    duplicate = client.post(
        suppliers_url(team), {"name": "Twin", "phone": "+998 93 555-66-77"}, format="json"
    )
    assert duplicate.status_code == 409
    assert duplicate.data["error"]["code"] == "duplicate_phone"

    bad = client.post(suppliers_url(team), {"name": "Twin", "phone": "12"}, format="json")
    assert bad.status_code == 400


def test_delete_archives_and_restore_brings_it_back(api_client, team, leader, merchant):
    client = auth(api_client, leader)

    assert client.delete(supplier_url(team, merchant)).status_code == 204
    assert Supplier.objects.filter(pk=merchant.pk).exists()
    assert client.get(suppliers_url(team)).data["count"] == 0

    archived = client.get(suppliers_url(team), {"archived": "true"})
    assert [row["id"] for row in archived.data["results"]] == [str(merchant.pk)]

    assert client.delete(supplier_url(team, merchant)).status_code == 409

    restored = client.post(restore_url(team, merchant))
    assert restored.status_code == 200
    assert restored.data["is_active"] is True


def test_the_list_searches_name_contact_and_phone(api_client, team, leader, merchant):
    create_supplier(team=team, actor=leader, name="Beton zavodi")
    client = auth(api_client, leader)

    def names(search):
        response = client.get(suppliers_url(team), {"search": search})
        return [row["name"] for row in response.data["results"]]

    assert names("anvar") == [merchant.name]
    assert names("5556677") == [merchant.name]
    assert names("beton") == ["Beton zavodi"]


def test_a_patch_changes_only_what_it_names(api_client, team, leader, merchant):
    response = auth(api_client, leader).patch(
        supplier_url(team, merchant), {"note": "Delivers on Tuesdays."}, format="json"
    )
    assert response.status_code == 200
    assert response.data["note"] == "Delivers on Tuesdays."
    assert response.data["phone"] == MERCHANT_PHONE
    assert response.data["contact_name"] == "Anvar"


def test_a_supplier_cannot_be_replaced_wholesale(api_client, team, leader, merchant):
    response = auth(api_client, leader).put(
        supplier_url(team, merchant), {"name": "X"}, format="json"
    )
    assert response.status_code == 405


# --- the paywall ------------------------------------------------------------


@ENFORCED
def test_a_lapsed_team_reads_its_suppliers_and_cannot_add_one(api_client, team, leader, merchant):
    client = auth(api_client, leader)

    assert client.get(suppliers_url(team)).status_code == 200
    assert client.post(suppliers_url(team), {"name": "Beton"}, format="json").status_code == 402
    # Archiving is tidying up, not a payment lever.
    assert client.delete(supplier_url(team, merchant)).status_code == 204
