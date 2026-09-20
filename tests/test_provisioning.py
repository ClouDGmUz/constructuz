"""How somebody gets onto the product, and how they do not.

The rule these pin down is the shape of the business: this is sold, not signed
up for. An account exists because the supplier provisioned it, or because a
team leader held a place for that number. Confirming a phone in Telegram proves
who you are; it does not create anything.
"""

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from apps.teams.models import Invite, Membership, Team
from apps.teams.roles import Role
from apps.teams.services import add_member_by_phone, create_team
from apps.telegram.handlers import handle_update
from apps.users.models import PhoneLoginSession
from conftest import PHONE, contact_payload, telegram_message

User = get_user_model()
pytestmark = pytest.mark.django_db

STRANGER = "+998905550011"
STRANGER_TELEGRAM_ID = 777000111

ACCOUNTS_URL = reverse("ops:provision-account")


@pytest.fixture
def staff(db):
    return User.objects.create_user(phone="+998909990000", is_staff=True)


def auth(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


def start_login(api_client, phone: str) -> PhoneLoginSession:
    response = api_client.post(reverse("users:phone-start"), {"phone": phone})
    assert response.status_code == 200, response.data
    return PhoneLoginSession.objects.get(pk=response.data["session_id"])


def confirm(session: PhoneLoginSession, phone: str, telegram_id: int) -> None:
    handle_update(telegram_message(f"/start {session.nonce}", chat_id=telegram_id))
    handle_update(
        telegram_message(
            contact=contact_payload(phone, telegram_id),
            chat_id=telegram_id,
        )
    )


# --- the door ---------------------------------------------------------------


def test_an_unprovisioned_number_gets_no_account(api_client, bot):
    session = start_login(api_client, STRANGER)
    confirm(session, STRANGER, STRANGER_TELEGRAM_ID)

    # No row, not even a half-made one to clean up later.
    assert not User.objects.filter(phone=STRANGER).exists()
    session.refresh_from_db()
    assert session.status == PhoneLoginSession.Status.FAILED


def test_the_stranger_is_told_what_to_do_about_it(api_client, bot):
    session = start_login(api_client, STRANGER)
    confirm(session, STRANGER, STRANGER_TELEGRAM_ID)

    said = " ".join(str(call.args) for call in bot.send_message.call_args_list)
    assert "isn't set up yet" in said
    assert STRANGER in said


def test_a_refused_login_never_hands_out_tokens(api_client, bot):
    session = start_login(api_client, STRANGER)
    confirm(session, STRANGER, STRANGER_TELEGRAM_ID)

    polled = api_client.post(reverse("users:phone-poll"), {"session_id": str(session.id)})
    assert polled.data["status"] != "confirmed"
    assert "access" not in polled.data


def test_the_login_form_does_not_disclose_who_is_a_customer(api_client, bot):
    """Starting a login looks identical for a stranger and for a customer.

    The refusal happens in Telegram, where the person has already proved the
    number is theirs. Refusing at the form instead would turn it into a way to
    ask "is this company one of yours?" one number at a time.
    """
    stranger = api_client.post(reverse("users:phone-start"), {"phone": STRANGER})
    User.objects.create_user(phone=PHONE)
    customer = api_client.post(reverse("users:phone-start"), {"phone": PHONE})

    assert stranger.status_code == customer.status_code == 200
    assert set(stranger.data) == set(customer.data)


def test_an_invited_number_may_sign_in_and_lands_on_the_team(api_client, bot):
    """The one account created outside provisioning: somebody's invited crew.

    A leader has already decided this person belongs, and making them wait for
    a second person to act would strand somebody who was told to install the
    app.
    """
    leader = User.objects.create_user(phone=PHONE, first_name="Lead")
    team = create_team(name="Brigade 7", created_by=leader)
    add_member_by_phone(team=team, phone=STRANGER, role=Role.MEMBER, actor=leader)
    assert Invite.objects.filter(phone=STRANGER, status=Invite.Status.PENDING).exists()

    session = start_login(api_client, STRANGER)
    confirm(session, STRANGER, STRANGER_TELEGRAM_ID)

    user = User.objects.get(phone=STRANGER)
    assert user.is_phone_verified
    assert Membership.objects.filter(team=team, user=user, role=Role.MEMBER).exists()


def test_a_revoked_invite_does_not_open_the_door(api_client, bot):
    leader = User.objects.create_user(phone=PHONE, first_name="Lead")
    team = create_team(name="Brigade 7", created_by=leader)
    add_member_by_phone(team=team, phone=STRANGER, role=Role.MEMBER, actor=leader)
    Invite.objects.filter(phone=STRANGER).update(status=Invite.Status.REVOKED)

    session = start_login(api_client, STRANGER)
    confirm(session, STRANGER, STRANGER_TELEGRAM_ID)

    assert not User.objects.filter(phone=STRANGER).exists()


# --- provisioning -----------------------------------------------------------


def test_provisioning_creates_the_account_the_team_and_the_leader(api_client, staff):
    response = auth(api_client, staff).post(
        ACCOUNTS_URL,
        {"phone": "90 555 00 11", "company_name": "Nurafshon Qurilish", "first_name": "Alisher"},
    )

    assert response.status_code == 201, response.data
    assert response.data["user"]["phone"] == STRANGER
    assert response.data["team"]["name"] == "Nurafshon Qurilish"
    assert response.data["user_created"] is True

    user = User.objects.get(phone=STRANGER)
    assert user.first_name == "Alisher"
    # Telegram is the way in, so there is no password to lose.
    assert not user.has_usable_password()
    assert Membership.objects.get(user=user).role == Role.LEADER


def test_a_provisioned_number_can_then_sign_in(api_client, staff, bot):
    auth(api_client, staff).post(
        ACCOUNTS_URL, {"phone": STRANGER, "company_name": "Nurafshon Qurilish"}
    )
    api_client.force_authenticate(user=None)

    session = start_login(api_client, STRANGER)
    confirm(session, STRANGER, STRANGER_TELEGRAM_ID)

    session.refresh_from_db()
    assert session.status == PhoneLoginSession.Status.CONFIRMED


def test_an_existing_member_can_be_given_a_company_of_their_own(api_client, staff):
    """Somebody who labours on one crew and then sets up on their own.

    The account keeps its history rather than being duplicated under a second
    number nobody would know to call.
    """
    leader = User.objects.create_user(phone=PHONE, first_name="Lead")
    crew = create_team(name="Brigade 7", created_by=leader)
    worker = User.objects.create_user(phone=STRANGER, first_name="Alisher")
    add_member_by_phone(team=crew, phone=STRANGER, role=Role.MEMBER, actor=leader)

    response = auth(api_client, staff).post(
        ACCOUNTS_URL, {"phone": STRANGER, "company_name": "Alisher Qurilish"}
    )

    assert response.status_code == 201, response.data
    assert response.data["user_created"] is False
    assert User.objects.filter(phone=STRANGER).count() == 1
    assert Membership.objects.filter(user=worker).count() == 2
    assert Membership.objects.get(user=worker, role=Role.LEADER).team.name == "Alisher Qurilish"


def test_one_login_does_not_get_two_companies(api_client, staff):
    auth(api_client, staff).post(
        ACCOUNTS_URL, {"phone": STRANGER, "company_name": "Nurafshon Qurilish"}
    )
    again = auth(api_client, staff).post(
        ACCOUNTS_URL, {"phone": STRANGER, "company_name": "Second Firm"}
    )

    assert again.status_code == 409
    assert again.data["error"]["code"] == "already_leads_a_team"
    assert Team.objects.count() == 1


def test_the_phone_is_normalised_before_anything_is_created(api_client, staff):
    auth(api_client, staff).post(
        ACCOUNTS_URL, {"phone": "+998 90 555-00-11", "company_name": "Nurafshon Qurilish"}
    )
    assert User.objects.filter(phone=STRANGER).exists()


def test_an_unparseable_number_is_refused(api_client, staff):
    response = auth(api_client, staff).post(
        ACCOUNTS_URL, {"phone": "12", "company_name": "Nurafshon Qurilish"}
    )
    assert response.status_code == 400
    assert not Team.objects.exists()


def test_a_company_name_is_required(api_client, staff):
    response = auth(api_client, staff).post(ACCOUNTS_URL, {"phone": STRANGER})
    assert response.status_code == 400
    assert not User.objects.filter(phone=STRANGER).exists()


def test_provisioning_is_staff_only(api_client):
    customer = User.objects.create_user(phone=PHONE)
    response = auth(api_client, customer).post(
        ACCOUNTS_URL, {"phone": STRANGER, "company_name": "Nurafshon Qurilish"}
    )
    assert response.status_code == 403
    assert not User.objects.filter(phone=STRANGER).exists()


def test_provisioning_requires_signing_in(api_client):
    assert (
        api_client.post(ACCOUNTS_URL, {"phone": STRANGER, "company_name": "X"}).status_code == 401
    )
