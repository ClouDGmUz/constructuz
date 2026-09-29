"""Teams: roles, capabilities, and the leader invariants."""

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.urls import reverse

from apps.teams.models import Invite, Membership
from apps.teams.roles import CAPABILITIES, Role, capabilities_for, role_can
from apps.teams.services import (
    TeamError,
    accept_pending_invites,
    add_member_by_phone,
    create_team,
    remove_member,
    set_member_role,
    transfer_leadership,
)

User = get_user_model()
pytestmark = pytest.mark.django_db

LEADER_PHONE = "+998901112233"
MEMBER_PHONE = "+998902223344"
OUTSIDER_PHONE = "+998903334455"
NEWCOMER_PHONE = "+998904445566"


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
def team(leader):
    return create_team(name="Brigade 7", created_by=leader)


@pytest.fixture
def team_with_member(team, member, leader):
    add_member_by_phone(team=team, phone=MEMBER_PHONE, role=Role.MEMBER, actor=leader)
    return team


def auth(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


# --- capability table -------------------------------------------------------


def test_leader_has_every_capability():
    assert capabilities_for(Role.LEADER) == CAPABILITIES[Role.LEADER]
    assert role_can(Role.LEADER, "member.remove")
    assert role_can(Role.LEADER, "team.delete")


def test_member_can_only_view_the_team_keep_the_clients_and_read_prices_stock_and_buildings():
    assert capabilities_for(Role.MEMBER) == {
        "team.view",
        "member.view",
        "client.view",
        "client.create",
        "client.edit",
        "product.view",
        "supplier.view",
        "stock.view",
        "estate.view",
    }
    assert not role_can(Role.MEMBER, "member.add")
    assert not role_can(Role.MEMBER, "team.edit")
    assert not role_can(Role.MEMBER, "team.transfer")


def test_unknown_role_grants_nothing():
    assert capabilities_for("superuser") == frozenset()
    assert not role_can("", "team.view")


def test_membership_can_reflects_role(team_with_member, leader, member):
    assert team_with_member.membership_for(leader).can("member.add")
    assert not team_with_member.membership_for(member).can("member.add")


# --- creation ---------------------------------------------------------------


def test_creating_a_team_makes_the_creator_leader(leader):
    team = create_team(name="Site 12", created_by=leader)
    assert team.leader == leader
    assert team.memberships.get(user=leader).role == Role.LEADER


def test_a_team_always_has_exactly_one_leader(team):
    assert team.memberships.filter(role=Role.LEADER).count() == 1


def test_database_rejects_a_second_leader(team, member):
    """The partial unique index, not just the service layer."""
    with pytest.raises(IntegrityError), transaction.atomic():
        Membership.objects.create(team=team, user=member, role=Role.LEADER)


def test_database_rejects_a_duplicate_member(team, leader):
    with pytest.raises(IntegrityError), transaction.atomic():
        Membership.objects.create(team=team, user=leader, role=Role.MEMBER)


# --- adding people ----------------------------------------------------------


def test_adding_a_known_phone_creates_a_membership(team, member, leader):
    outcome = add_member_by_phone(team=team, phone=MEMBER_PHONE, role=Role.MEMBER, actor=leader)
    assert "membership" in outcome
    assert outcome["membership"].user == member
    assert outcome["membership"].added_by == leader


def test_adding_an_unknown_phone_creates_a_pending_invite(team, leader):
    outcome = add_member_by_phone(team=team, phone=NEWCOMER_PHONE, role=Role.MEMBER, actor=leader)
    assert "invite" in outcome
    assert outcome["invite"].status == Invite.Status.PENDING
    assert not Membership.objects.filter(team=team, user__phone=NEWCOMER_PHONE).exists()


def test_adding_the_same_phone_twice_does_not_duplicate_the_invite(team, leader):
    add_member_by_phone(team=team, phone=NEWCOMER_PHONE, role=Role.MEMBER, actor=leader)
    add_member_by_phone(team=team, phone=NEWCOMER_PHONE, role=Role.MEMBER, actor=leader)
    assert Invite.objects.filter(team=team, phone=NEWCOMER_PHONE).count() == 1


def test_adding_an_existing_member_is_refused(team_with_member, leader):
    with pytest.raises(TeamError, match="already on this team"):
        add_member_by_phone(
            team=team_with_member, phone=MEMBER_PHONE, role=Role.MEMBER, actor=leader
        )


def test_cannot_add_someone_straight_as_leader(team, leader):
    with pytest.raises(TeamError) as exc:
        add_member_by_phone(team=team, phone=NEWCOMER_PHONE, role=Role.LEADER, actor=leader)
    assert exc.value.code == "leader_exists"


def test_phone_is_normalised_before_matching(team, member, leader):
    outcome = add_member_by_phone(
        team=team, phone="998 90 222 33 44", role=Role.MEMBER, actor=leader
    )
    assert outcome["membership"].user == member


# --- invites attaching on sign-in -------------------------------------------


def test_pending_invite_becomes_a_membership_on_first_sign_in(team, leader):
    add_member_by_phone(team=team, phone=NEWCOMER_PHONE, role=Role.MEMBER, actor=leader)

    newcomer = User.objects.create_user(phone=NEWCOMER_PHONE)
    created = accept_pending_invites(user=newcomer)

    assert len(created) == 1
    assert Membership.objects.filter(team=team, user=newcomer).exists()
    assert Invite.objects.get(phone=NEWCOMER_PHONE).status == Invite.Status.ACCEPTED


def test_invites_from_several_teams_all_attach(leader):
    a = create_team(name="A", created_by=leader)
    b = create_team(name="B", created_by=leader)
    add_member_by_phone(team=a, phone=NEWCOMER_PHONE, role=Role.MEMBER, actor=leader)
    add_member_by_phone(team=b, phone=NEWCOMER_PHONE, role=Role.MEMBER, actor=leader)

    newcomer = User.objects.create_user(phone=NEWCOMER_PHONE)
    assert len(accept_pending_invites(user=newcomer)) == 2


def test_revoked_invite_does_not_attach(team, leader):
    add_member_by_phone(team=team, phone=NEWCOMER_PHONE, role=Role.MEMBER, actor=leader)
    Invite.objects.filter(phone=NEWCOMER_PHONE).update(status=Invite.Status.REVOKED)

    newcomer = User.objects.create_user(phone=NEWCOMER_PHONE)
    assert accept_pending_invites(user=newcomer) == []
    assert not Membership.objects.filter(user=newcomer).exists()


def test_telegram_confirmation_attaches_invites(team, leader, bot):
    """The signal path, not just the service called directly."""
    from apps.telegram.handlers import handle_update
    from apps.users.models import PhoneLoginSession
    from conftest import contact_payload, telegram_message

    add_member_by_phone(team=team, phone=NEWCOMER_PHONE, role=Role.MEMBER, actor=leader)

    session = PhoneLoginSession.objects.create(
        phone=NEWCOMER_PHONE,
        mode=PhoneLoginSession.Mode.LINK,
        nonce=PhoneLoginSession.new_nonce(),
    )
    handle_update(telegram_message(f"/start {session.nonce}", chat_id=777001))
    handle_update(telegram_message(contact=contact_payload(NEWCOMER_PHONE, 777001), chat_id=777001))

    newcomer = User.objects.get(phone=NEWCOMER_PHONE)
    assert Membership.objects.filter(team=team, user=newcomer).exists()


# --- leadership -------------------------------------------------------------


def test_leader_cannot_be_removed(team_with_member, leader):
    with pytest.raises(TeamError) as exc:
        remove_member(team=team_with_member, user=leader, actor=leader)
    assert exc.value.code == "leader_protected"
    assert team_with_member.leader == leader


def test_leader_cannot_be_demoted_directly(team_with_member, leader):
    with pytest.raises(TeamError) as exc:
        set_member_role(team=team_with_member, user=leader, role=Role.MEMBER, actor=leader)
    assert exc.value.code == "leader_protected"


def test_promoting_to_leader_via_set_role_is_refused(team_with_member, member, leader):
    with pytest.raises(TeamError) as exc:
        set_member_role(team=team_with_member, user=member, role=Role.LEADER, actor=leader)
    assert exc.value.code == "use_transfer"


def test_transfer_swaps_the_two_roles(team_with_member, leader, member):
    transfer_leadership(team=team_with_member, to_user=member, actor=leader)

    assert team_with_member.memberships.get(user=member).role == Role.LEADER
    assert team_with_member.memberships.get(user=leader).role == Role.MEMBER
    assert team_with_member.memberships.filter(role=Role.LEADER).count() == 1


def test_transfer_to_a_non_member_is_refused(team_with_member, outsider, leader):
    with pytest.raises(TeamError) as exc:
        transfer_leadership(team=team_with_member, to_user=outsider, actor=leader)
    assert exc.value.code == "not_a_member"


def test_transfer_to_the_current_leader_is_refused(team_with_member, leader):
    with pytest.raises(TeamError) as exc:
        transfer_leadership(team=team_with_member, to_user=leader, actor=leader)
    assert exc.value.code == "already_leader"


def test_member_can_be_removed(team_with_member, member, leader):
    remove_member(team=team_with_member, user=member, actor=leader)
    assert not Membership.objects.filter(team=team_with_member, user=member).exists()


def test_removing_a_non_member_is_refused(team, outsider, leader):
    with pytest.raises(TeamError) as exc:
        remove_member(team=team, user=outsider, actor=leader)
    assert exc.value.code == "not_a_member"


# --- multi-team -------------------------------------------------------------


def test_a_person_can_lead_one_team_and_serve_in_another(leader, member):
    a = create_team(name="A", created_by=leader)
    b = create_team(name="B", created_by=member)
    add_member_by_phone(team=b, phone=LEADER_PHONE, role=Role.MEMBER, actor=member)

    assert a.memberships.get(user=leader).role == Role.LEADER
    assert b.memberships.get(user=leader).role == Role.MEMBER
    assert leader.memberships.count() == 2


# --- API --------------------------------------------------------------------


def test_a_customer_cannot_create_a_team(api_client, leader):
    """A team arrives with the account, from the supplier's provisioning call.

    Nobody signs themselves up for this product, so there is no endpoint that
    would let somebody give themselves a second company.
    """
    response = auth(api_client, leader).post(reverse("teams:team-list"), {"name": "Crew 3"})
    assert response.status_code == 405


def test_list_only_returns_my_teams(api_client, leader, outsider):
    create_team(name="Mine", created_by=leader)
    create_team(name="Theirs", created_by=outsider)

    response = auth(api_client, leader).get(reverse("teams:team-list"))
    assert response.status_code == 200
    names = [t["name"] for t in response.data["results"]]
    assert names == ["Mine"]


def test_a_team_you_are_not_on_is_not_found(api_client, team, outsider):
    url = reverse("teams:team-detail", args=[team.id])
    assert auth(api_client, outsider).get(url).status_code == 404


def test_member_sees_the_team_but_cannot_edit_it(api_client, team_with_member, member):
    url = reverse("teams:team-detail", args=[team_with_member.id])
    client = auth(api_client, member)

    assert client.get(url).status_code == 200
    forbidden = client.patch(url, {"name": "Renamed"})
    assert forbidden.status_code == 403
    team_with_member.refresh_from_db()
    assert team_with_member.name == "Brigade 7"


def test_leader_can_edit_the_team(api_client, team, leader):
    url = reverse("teams:team-detail", args=[team.id])
    response = auth(api_client, leader).patch(url, {"name": "Brigade 9"})
    assert response.status_code == 200, response.data
    assert response.data["name"] == "Brigade 9"


def test_member_cannot_add_people(api_client, team_with_member, member):
    url = reverse("teams:member-list", args=[team_with_member.id])
    response = auth(api_client, member).post(url, {"phone": NEWCOMER_PHONE})
    assert response.status_code == 403


def test_leader_adds_an_existing_user(api_client, team, leader, member):
    url = reverse("teams:member-list", args=[team.id])
    response = auth(api_client, leader).post(url, {"phone": MEMBER_PHONE})
    assert response.status_code == 201, response.data
    assert response.data["result"] == "added"


def test_leader_adding_an_unknown_number_gets_202_and_an_invite(api_client, team, leader):
    url = reverse("teams:member-list", args=[team.id])
    response = auth(api_client, leader).post(url, {"phone": NEWCOMER_PHONE})
    assert response.status_code == 202, response.data
    assert response.data["result"] == "invited"
    assert response.data["invite"]["phone"] == NEWCOMER_PHONE


def test_add_member_rejects_a_bad_phone(api_client, team, leader):
    url = reverse("teams:member-list", args=[team.id])
    response = auth(api_client, leader).post(url, {"phone": "123"})
    assert response.status_code == 400
    assert "phone" in response.data["error"]["details"]


def test_members_list_shows_capabilities(api_client, team_with_member, leader):
    url = reverse("teams:member-list", args=[team_with_member.id])
    response = auth(api_client, leader).get(url)
    assert response.status_code == 200

    by_role = {m["role"]: m for m in response.data}
    assert "member.add" in by_role[Role.LEADER]["capabilities"]
    assert "member.add" not in by_role[Role.MEMBER]["capabilities"]


def test_leader_removes_a_member(api_client, team_with_member, leader, member):
    url = reverse("teams:member-detail", args=[team_with_member.id, member.id])
    assert auth(api_client, leader).delete(url).status_code == 204
    assert not Membership.objects.filter(team=team_with_member, user=member).exists()


def test_member_cannot_remove_anyone(api_client, team_with_member, member, leader):
    url = reverse("teams:member-detail", args=[team_with_member.id, leader.id])
    assert auth(api_client, member).delete(url).status_code == 403


def test_removing_the_leader_over_the_api_is_a_conflict(api_client, team_with_member, leader):
    url = reverse("teams:member-detail", args=[team_with_member.id, leader.id])
    response = auth(api_client, leader).delete(url)
    assert response.status_code == 409
    assert response.data["error"]["code"] == "leader_protected"


def test_transfer_endpoint(api_client, team_with_member, leader, member):
    url = reverse("teams:team-transfer", args=[team_with_member.id])
    response = auth(api_client, leader).post(url, {"user_id": str(member.id)})
    assert response.status_code == 200, response.data
    assert response.data["role"] == Role.LEADER
    assert team_with_member.leader == member


def test_member_cannot_transfer_leadership(api_client, team_with_member, member):
    url = reverse("teams:team-transfer", args=[team_with_member.id])
    response = auth(api_client, member).post(url, {"user_id": str(member.id)})
    assert response.status_code == 403


def test_invites_are_listed_and_revocable(api_client, team, leader):
    add_member_by_phone(team=team, phone=NEWCOMER_PHONE, role=Role.MEMBER, actor=leader)
    client = auth(api_client, leader)

    listed = client.get(reverse("teams:invite-list", args=[team.id]))
    assert listed.status_code == 200
    assert len(listed.data) == 1

    invite_id = listed.data[0]["id"]
    assert (
        client.delete(reverse("teams:invite-detail", args=[team.id, invite_id])).status_code == 204
    )
    assert Invite.objects.get(pk=invite_id).status == Invite.Status.REVOKED

    assert client.get(reverse("teams:invite-list", args=[team.id])).data == []


def test_member_cannot_see_invites(api_client, team_with_member, member):
    url = reverse("teams:invite-list", args=[team_with_member.id])
    assert auth(api_client, member).get(url).status_code == 403


def test_my_teams_lists_role_per_team(api_client, leader, member):
    a = create_team(name="Alpha", created_by=leader)
    b = create_team(name="Bravo", created_by=member)
    add_member_by_phone(team=b, phone=LEADER_PHONE, role=Role.MEMBER, actor=member)

    response = auth(api_client, leader).get(reverse("my-teams"))
    assert response.status_code == 200
    roles = {row["team"]["name"]: row["role"] for row in response.data}
    assert roles == {"Alpha": Role.LEADER, "Bravo": Role.MEMBER}
    assert {a.name, b.name} == set(roles)


def test_endpoints_require_authentication(api_client, team):
    assert api_client.get(reverse("teams:team-list")).status_code == 401
    assert api_client.get(reverse("teams:member-list", args=[team.id])).status_code == 401
