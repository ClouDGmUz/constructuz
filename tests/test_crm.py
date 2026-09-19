"""CRM: tenant scoping, the client invariants, and the capability table."""

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.billing.models import Plan
from apps.billing.money import Money
from apps.billing.services import mark_invoice_paid, subscribe
from apps.crm.models import Client, ClientContact, ClientNote, ClientStatus
from apps.crm.services import (
    CrmError,
    add_contact,
    add_note,
    archive_client,
    assign_owner,
    create_client,
    restore_client,
    set_primary_contact,
    update_client,
)
from apps.teams.roles import CLIENT_ASSIGN, CLIENT_VIEW, Role, capabilities_for, role_can
from apps.teams.services import add_member_by_phone, create_team

User = get_user_model()
pytestmark = pytest.mark.django_db

LEADER_PHONE = "+998901112233"
MEMBER_PHONE = "+998902223344"
OUTSIDER_PHONE = "+998903334455"

CLIENT_PHONE = "+998911112233"

# The paywall is off in the test settings; the CRM cases that care turn it on.
ENFORCED = override_settings(BILLING_ENFORCED=True)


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
    return create_team(name="Rivals", created_by=outsider)


@pytest.fixture
def client_obj(team, leader):
    return create_client(
        team=team,
        actor=leader,
        name="Nurafshon Qurilish",
        phone=CLIENT_PHONE,
        email="info@nurafshon.uz",
        region="Tashkent",
        district="Yunusobod",
        city="Tashkent",
        address_line="12 Amir Temur",
    )


def auth(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


def list_url(team):
    return reverse("crm:client-list", kwargs={"team_pk": team.pk})


def detail_url(team, client):
    return reverse("crm:client-detail", kwargs={"team_pk": team.pk, "pk": client.pk})


# --- capability table -------------------------------------------------------


def test_leader_may_do_everything_with_clients():
    assert role_can(Role.LEADER, CLIENT_VIEW)
    assert role_can(Role.LEADER, CLIENT_ASSIGN)
    assert role_can(Role.LEADER, "client.archive")


def test_member_may_keep_the_list_but_not_own_or_archive_it():
    caps = capabilities_for(Role.MEMBER)
    assert {"client.view", "client.create", "client.edit"} <= caps
    assert "client.assign" not in caps
    assert "client.archive" not in caps


# --- model invariants -------------------------------------------------------


def test_one_client_per_phone_per_team(team, client_obj):
    with pytest.raises(IntegrityError), transaction.atomic():
        Client.objects.create(team=team, name="Duplicate", phone=CLIENT_PHONE)


def test_the_same_phone_may_belong_to_two_teams(team, other_team, client_obj, outsider):
    twin = Client.objects.create(team=other_team, name="Same number", phone=CLIENT_PHONE)
    assert twin.pk != client_obj.pk


def test_blank_phones_do_not_collide(team):
    Client.objects.create(team=team, name="No number A")
    Client.objects.create(team=team, name="No number B")
    assert Client.objects.filter(team=team, phone="").count() == 2


def test_one_primary_contact_per_client(client_obj):
    ClientContact.objects.create(client=client_obj, name="Director", is_primary=True)
    with pytest.raises(IntegrityError), transaction.atomic():
        ClientContact.objects.create(client=client_obj, name="Foreman", is_primary=True)


def test_full_address_skips_blank_parts(client_obj):
    client_obj.postal_code = ""
    assert client_obj.full_address.startswith("12 Amir Temur, Yunusobod")
    assert ", ," not in client_obj.full_address


# --- services ---------------------------------------------------------------


def test_create_client_records_who_made_it(team, leader):
    client = create_client(team=team, actor=leader, name="Alfa")
    assert client.created_by == leader
    assert client.status == ClientStatus.LEAD
    assert client.owner is None


def test_create_client_needs_a_name(team, leader):
    with pytest.raises(CrmError) as exc:
        create_client(team=team, actor=leader, name="")
    assert exc.value.code == "name_required"


def test_duplicate_phone_is_a_named_refusal_not_an_integrity_error(team, leader, client_obj):
    with pytest.raises(CrmError) as exc:
        create_client(team=team, actor=leader, name="Twin", phone=CLIENT_PHONE)
    assert exc.value.code == "duplicate_phone"


def test_unknown_fields_cannot_be_written_through_the_service(team, leader):
    client = create_client(team=team, actor=leader, name="Alfa", archived_at=timezone.now())
    assert client.archived_at is None


def test_a_member_cannot_assign_an_owner(team, member, client_obj):
    with pytest.raises(CrmError) as exc:
        assign_owner(client=client_obj, owner=member, actor=member)
    assert exc.value.code == "assign_forbidden"


def test_an_owner_must_be_on_the_same_team(team, leader, outsider, client_obj):
    with pytest.raises(CrmError) as exc:
        assign_owner(client=client_obj, owner=outsider, actor=leader)
    assert exc.value.code == "owner_not_a_member"


def test_a_leader_may_assign_and_unassign(team, leader, member, client_obj):
    assign_owner(client=client_obj, owner=member, actor=leader)
    client_obj.refresh_from_db()
    assert client_obj.owner == member

    assign_owner(client=client_obj, owner=None, actor=leader)
    client_obj.refresh_from_db()
    assert client_obj.owner is None


def test_archiving_keeps_the_history(client_obj, leader):
    add_note(client=client_obj, author=leader, body="Called about the tender", kind="call")
    archive_client(client=client_obj, actor=leader)

    client_obj.refresh_from_db()
    assert client_obj.is_archived
    assert client_obj.archived_by == leader
    assert ClientNote.objects.filter(client=client_obj).count() == 1


def test_archived_clients_leave_the_default_list(team, client_obj, leader):
    archive_client(client=client_obj, actor=leader)
    assert Client.objects.for_team(team).live().count() == 0
    assert Client.objects.for_team(team).archived().count() == 1


def test_an_archived_client_cannot_be_edited(client_obj, leader):
    archive_client(client=client_obj, actor=leader)
    with pytest.raises(CrmError) as exc:
        update_client(client=client_obj, actor=leader, name="New name")
    assert exc.value.code == "client_archived"


def test_an_archived_client_keeps_its_number_reserved(team, leader, client_obj):
    # Re-entering the number is refused rather than quietly creating a second
    # copy of a customer somebody archived last month.
    archive_client(client=client_obj, actor=leader)

    with pytest.raises(CrmError) as exc:
        create_client(team=team, actor=leader, name="Newcomer", phone=CLIENT_PHONE)
    assert exc.value.code == "duplicate_phone"

    restore_client(client=client_obj)
    client_obj.refresh_from_db()
    assert not client_obj.is_archived


def test_promoting_a_contact_demotes_the_incumbent(client_obj):
    first = add_contact(client=client_obj, name="Director", is_primary=True)
    second = add_contact(client=client_obj, name="Foreman")

    set_primary_contact(contact=second)

    first.refresh_from_db()
    second.refresh_from_db()
    assert second.is_primary
    assert not first.is_primary


def test_a_note_needs_a_body(client_obj, leader):
    with pytest.raises(CrmError) as exc:
        add_note(client=client_obj, author=leader, body="   ", kind="note")
    assert exc.value.code == "body_required"


# --- API: scoping -----------------------------------------------------------


def test_a_member_sees_the_client_list(api_client, team, member, client_obj):
    response = auth(api_client, member).get(list_url(team))
    assert response.status_code == 200
    assert response.data["count"] == 1
    assert response.data["results"][0]["name"] == "Nurafshon Qurilish"


def test_an_outsider_gets_404_not_403(api_client, team, outsider, client_obj):
    # 404, so that the existence of another company's team is not disclosed.
    response = auth(api_client, outsider).get(list_url(team))
    assert response.status_code == 404


def test_a_client_of_another_team_is_invisible(api_client, team, other_team, leader, outsider):
    theirs = create_client(team=other_team, actor=outsider, name="Theirs")
    response = auth(api_client, leader).get(
        reverse("crm:client-detail", kwargs={"team_pk": team.pk, "pk": theirs.pk})
    )
    assert response.status_code == 404


def test_the_list_is_paginated_and_searchable(api_client, team, leader):
    for index in range(3):
        create_client(team=team, actor=leader, name=f"Company {index}")
    create_client(team=team, actor=leader, name="Qurilish Servis", phone=CLIENT_PHONE)

    client = auth(api_client, leader)
    assert client.get(list_url(team)).data["count"] == 4
    assert client.get(list_url(team), {"search": "qurilish"}).data["count"] == 1
    assert client.get(list_url(team), {"search": "911114"}).data["count"] == 0


def test_filters_narrow_the_list(api_client, team, leader, member, client_obj):
    lost = create_client(team=team, actor=leader, name="Gone", status=ClientStatus.LOST)
    assign_owner(client=lost, owner=member, actor=leader)

    client = auth(api_client, leader)
    assert client.get(list_url(team), {"status": "lost"}).data["count"] == 1
    assert client.get(list_url(team), {"owner": str(member.pk)}).data["count"] == 1
    assert client.get(list_url(team), {"unassigned": "true"}).data["count"] == 1
    assert client.get(list_url(team), {"has_email": "true"}).data["count"] == 1
    assert client.get(list_url(team), {"district": "yunusobod"}).data["count"] == 1


def test_archived_clients_are_hidden_until_asked_for(api_client, team, leader, client_obj):
    archive_client(client=client_obj, actor=leader)
    client = auth(api_client, leader)
    assert client.get(list_url(team)).data["count"] == 0
    assert client.get(list_url(team), {"archived": "true"}).data["count"] == 1


# --- API: writes ------------------------------------------------------------


def test_create_normalises_the_phone_number(api_client, team, leader):
    response = auth(api_client, leader).post(
        list_url(team),
        {"name": "Yangi Qurilish", "phone": "+998 90 111-22-33", "email": "a@b.uz"},
    )
    assert response.status_code == 201
    assert response.data["phone"] == "+998901112233"
    assert response.data["country"] == "UZ"


def test_create_rejects_an_unparseable_phone(api_client, team, leader):
    response = auth(api_client, leader).post(list_url(team), {"name": "X", "phone": "12"})
    assert response.status_code == 400


def test_a_duplicate_phone_answers_409(api_client, team, leader, client_obj):
    response = auth(api_client, leader).post(
        list_url(team), {"name": "Twin", "phone": CLIENT_PHONE}
    )
    assert response.status_code == 409
    assert response.data["error"]["code"] == "duplicate_phone"


def test_a_member_may_add_and_edit_a_client(api_client, team, member):
    client = auth(api_client, member)
    created = client.post(list_url(team), {"name": "Found on site"})
    assert created.status_code == 201

    updated = client.patch(
        detail_url(team, Client.objects.get(pk=created.data["id"])),
        {"status": ClientStatus.ACTIVE},
    )
    assert updated.status_code == 200
    assert updated.data["status"] == "active"


def test_a_member_may_not_assign_an_owner(api_client, team, member, client_obj):
    response = auth(api_client, member).post(
        reverse("crm:client-assign", kwargs={"team_pk": team.pk, "pk": client_obj.pk}),
        {"owner_id": str(member.pk)},
    )
    assert response.status_code == 403


def test_a_member_may_not_archive_a_client(api_client, team, member, client_obj):
    response = auth(api_client, member).delete(detail_url(team, client_obj))
    assert response.status_code == 403
    client_obj.refresh_from_db()
    assert not client_obj.is_archived


def test_delete_archives_and_restore_brings_it_back(api_client, team, leader, client_obj):
    client = auth(api_client, leader)
    assert client.delete(detail_url(team, client_obj)).status_code == 204

    client_obj.refresh_from_db()
    assert client_obj.is_archived

    restored = client.post(
        reverse("crm:client-restore", kwargs={"team_pk": team.pk, "pk": client_obj.pk})
    )
    assert restored.status_code == 200
    assert restored.data["is_archived"] is False


def test_assigning_an_owner_from_another_team_is_refused(
    api_client, team, leader, outsider, client_obj
):
    response = auth(api_client, leader).post(
        reverse("crm:client-assign", kwargs={"team_pk": team.pk, "pk": client_obj.pk}),
        {"owner_id": str(outsider.pk)},
    )
    assert response.status_code == 400
    assert response.data["error"]["code"] == "owner_not_a_member"


def test_a_leader_may_set_the_owner_while_editing(api_client, team, leader, member, client_obj):
    response = auth(api_client, leader).patch(
        detail_url(team, client_obj),
        {"owner_id": str(member.pk), "city": "Chirchiq"},
    )
    assert response.status_code == 200
    assert response.data["owner"]["id"] == str(member.pk)
    assert response.data["city"] == "Chirchiq"
    assert response.data["full_address"].endswith("Chirchiq, Tashkent, UZ")


def test_a_member_editing_with_an_owner_id_is_refused_rather_than_ignored(
    api_client, team, member, client_obj
):
    response = auth(api_client, member).patch(
        detail_url(team, client_obj), {"owner_id": str(member.pk)}
    )
    assert response.status_code == 403
    client_obj.refresh_from_db()
    assert client_obj.owner is None


def test_a_contact_can_be_demoted(api_client, team, leader, client_obj):
    contact = add_contact(client=client_obj, name="Director", is_primary=True)
    url = reverse(
        "crm:contact-detail",
        kwargs={"team_pk": team.pk, "client_pk": client_obj.pk, "pk": contact.pk},
    )
    response = auth(api_client, leader).patch(url, {"is_primary": False, "position": "Director"})
    assert response.status_code == 200
    assert response.data["is_primary"] is False
    assert response.data["position"] == "Director"


def test_an_unknown_owner_id_is_a_404(api_client, team, leader, client_obj):
    response = auth(api_client, leader).post(
        reverse("crm:client-assign", kwargs={"team_pk": team.pk, "pk": client_obj.pk}),
        {"owner_id": "00000000-0000-0000-0000-000000000000"},
    )
    assert response.status_code == 404


# --- API: contacts and notes ------------------------------------------------


def test_contacts_round_trip_and_only_one_is_primary(api_client, team, leader, client_obj):
    client = auth(api_client, leader)
    url = reverse("crm:contact-list", kwargs={"team_pk": team.pk, "client_pk": client_obj.pk})

    first = client.post(url, {"name": "Director", "phone": "+998 90 111 22 33", "is_primary": True})
    assert first.status_code == 201
    assert first.data["phone"] == "+998901112233"

    second = client.post(url, {"name": "Foreman"})
    promoted = client.post(
        reverse(
            "crm:contact-primary",
            kwargs={"team_pk": team.pk, "client_pk": client_obj.pk, "pk": second.data["id"]},
        )
    )
    assert promoted.status_code == 200
    assert promoted.data["is_primary"] is True
    assert ClientContact.objects.filter(client=client_obj, is_primary=True).count() == 1


def test_the_primary_contact_shows_on_the_client(api_client, team, leader, client_obj):
    add_contact(client=client_obj, name="Director", is_primary=True)
    add_contact(client=client_obj, name="Foreman")

    response = auth(api_client, leader).get(detail_url(team, client_obj))
    assert response.data["primary_contact"]["name"] == "Director"
    assert response.data["contact_count"] == 2


def test_notes_are_logged_against_their_author(api_client, team, member, client_obj):
    url = reverse("crm:note-list", kwargs={"team_pk": team.pk, "client_pk": client_obj.pk})
    client = auth(api_client, member)

    created = client.post(url, {"kind": "call", "body": "Wants a quote for 200m2"})
    assert created.status_code == 201
    assert created.data["author"]["id"] == str(member.pk)

    listed = client.get(url)
    assert listed.data["count"] == 1


def test_notes_cannot_be_edited(api_client, team, leader, client_obj):
    note = add_note(client=client_obj, author=leader, body="Said yes", kind="note")
    url = reverse(
        "crm:note-detail",
        kwargs={"team_pk": team.pk, "client_pk": client_obj.pk, "pk": note.pk},
    )
    assert auth(api_client, leader).patch(url, {"body": "Said no"}).status_code == 405


def test_a_note_on_another_teams_client_is_a_404(api_client, team, other_team, leader, outsider):
    theirs = create_client(team=other_team, actor=outsider, name="Theirs")
    url = reverse("crm:note-list", kwargs={"team_pk": team.pk, "client_pk": theirs.pk})
    assert auth(api_client, leader).get(url).status_code == 404


# --- the paywall ------------------------------------------------------------


@ENFORCED
def test_an_unpaid_team_can_still_read_and_tidy_its_clients(api_client, team, leader, client_obj):
    """A lapsed licence must never lock a customer out of its own data."""
    client = auth(api_client, leader)

    assert client.get(list_url(team)).status_code == 200
    assert client.get(detail_url(team, client_obj)).status_code == 200
    assert client.delete(detail_url(team, client_obj)).status_code == 204


@ENFORCED
def test_an_unpaid_team_cannot_add_a_client(api_client, team, leader):
    response = auth(api_client, leader).post(list_url(team), {"name": "New lead"})
    assert response.status_code == 402
    assert response.data["error"]["code"] == "subscription_required"


@ENFORCED
def test_a_paid_team_may_add_clients(api_client, team, leader, plan):
    invoice = subscribe(team=team, plan=plan, actor=leader)
    mark_invoice_paid(invoice=invoice, gateway="manual", external_id="tx-crm")

    response = auth(api_client, leader).post(list_url(team), {"name": "New lead"})
    assert response.status_code == 201


def test_the_list_costs_the_same_whatever_its_length(api_client, team, leader):
    """The guard on the joins in ClientViewSet.get_queryset.

    Ten clients, each with a contact and a note, must cost exactly what three
    cost. That is the difference between a list that works at 50 clients and
    one that works at 50 000.
    """

    def populate(count, offset=0):
        for index in range(offset, offset + count):
            client = create_client(team=team, actor=leader, name=f"Company {index}")
            add_contact(client=client, name=f"Director {index}", is_primary=True)
            add_note(client=client, author=leader, body="Spoke", kind="call")

    http = auth(api_client, leader)

    populate(3)
    with CaptureQueriesContext(connection) as small:
        response = http.get(list_url(team))
    assert response.data["count"] == 3

    populate(7, offset=3)
    with CaptureQueriesContext(connection) as large:
        response = http.get(list_url(team))
    assert response.data["count"] == 10
    assert response.data["results"][0]["primary_contact"]["name"] == "Director 0"

    assert len(large) == len(small)
