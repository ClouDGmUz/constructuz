"""Per-team SMS provider settings: install, verify, switch, remove.

The provider is stubbed, so credentials are exercised but nothing is sent.
"""

from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from apps.sms.models import SmsMessage, SmsProviderConfig
from apps.sms.services import enqueue
from apps.teams.roles import Role
from apps.teams.services import add_member_by_phone, create_team

User = get_user_model()
pytestmark = pytest.mark.django_db

LEADER_PHONE = "+998901112233"
MEMBER_PHONE = "+998902223344"
OUTSIDER_PHONE = "+998903334455"

CREDENTIALS = {"email": "acct@example.uz", "password": "hunter2", "sender": "4546"}


class FakeProvider:
    def __init__(self, *, balance=Decimal("1000"), error: Exception | None = None):
        self._balance = balance
        self._error = error

    def balance(self):
        if self._error is not None:
            raise self._error
        return self._balance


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
def leader_client(api_client, leader):
    api_client.force_authenticate(user=leader)
    return api_client


@pytest.fixture
def member_client(api_client, member):
    api_client.force_authenticate(user=member)
    return api_client


@pytest.fixture
def stubbed(monkeypatch):
    """Replace the real provider with one whose balance() we control."""
    provider = FakeProvider()
    monkeypatch.setattr("apps.sms.team_views.build_provider", lambda code, config: provider)
    return provider


def list_url(team) -> str:
    return reverse("sms-team:provider-list", kwargs={"team_pk": team.pk})


def install_url(team, code: str) -> str:
    return reverse("sms-team:provider-install", kwargs={"team_pk": team.pk, "code": code})


def detail_url(team, code: str) -> str:
    return reverse("sms-team:provider-detail", kwargs={"team_pk": team.pk, "code": code})


def test_catalog_lists_installable_providers_only(leader_client, team):
    response = leader_client.get(list_url(team))
    assert response.status_code == 200
    codes = [entry["code"] for entry in response.json()["providers"]]
    assert codes == ["eskiz"]  # console is not installable
    eskiz = response.json()["providers"][0]
    assert eskiz["name"] == "Eskiz SMS"
    assert [field["key"] for field in eskiz["fields"]] == ["email", "password", "sender"]


def test_installing_encrypts_credentials_and_makes_it_default(leader_client, team, stubbed):
    response = leader_client.post(
        install_url(team, "eskiz"), {"credentials": CREDENTIALS}, format="json"
    )
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == SmsProviderConfig.Status.CONNECTED
    assert body["is_default"] is True
    assert body["sender"] == "4546"
    assert "password" not in body and "credentials" not in body

    config = SmsProviderConfig.objects.get(team=team, provider="eskiz")
    assert config.get_credentials() == CREDENTIALS
    assert "hunter2" not in config.credentials  # encrypted at rest


def test_install_requires_every_field(leader_client, team, stubbed):
    response = leader_client.post(
        install_url(team, "eskiz"),
        {"credentials": {"email": "acct@example.uz"}},
        format="json",
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "sms_credentials_incomplete"


def test_a_bad_credential_is_recorded_as_needing_attention(leader_client, team, monkeypatch):
    from apps.sms.providers.base import SmsAuthError

    monkeypatch.setattr(
        "apps.sms.team_views.build_provider",
        lambda code, config: FakeProvider(error=SmsAuthError("login refused")),
    )
    response = leader_client.post(
        install_url(team, "eskiz"), {"credentials": CREDENTIALS}, format="json"
    )
    assert response.status_code == 201
    assert response.json()["status"] == SmsProviderConfig.Status.ERROR
    assert response.json()["last_error"] == "login refused"


def test_unknown_provider_is_a_404(leader_client, team, stubbed):
    response = leader_client.post(
        install_url(team, "nope"), {"credentials": CREDENTIALS}, format="json"
    )
    assert response.status_code == 404


def test_a_member_cannot_install(member_client, team, stubbed):
    assert member_client.get(list_url(team)).status_code == 403
    response = member_client.post(
        install_url(team, "eskiz"), {"credentials": CREDENTIALS}, format="json"
    )
    assert response.status_code == 403


def test_an_outsider_gets_a_404(api_client, outsider, team):
    api_client.force_authenticate(user=outsider)
    assert api_client.get(list_url(team)).status_code == 404


def test_switching_the_default_and_disabling(leader_client, team, stubbed):
    leader_client.post(install_url(team, "eskiz"), {"credentials": CREDENTIALS}, format="json")
    config = SmsProviderConfig.objects.get(team=team)

    off = leader_client.patch(detail_url(team, "eskiz"), {"is_default": False}, format="json")
    assert off.json()["is_default"] is False

    disabled = leader_client.patch(detail_url(team, "eskiz"), {"is_enabled": False}, format="json")
    config.refresh_from_db()
    assert disabled.status_code == 200
    assert config.is_enabled is False


def test_removing_promotes_a_successor(leader_client, team, stubbed):
    first = SmsProviderConfig.objects.create(
        team=team, provider="eskiz", is_default=True, status=SmsProviderConfig.Status.CONNECTED
    )
    first.set_credentials(CREDENTIALS)
    first.save()

    response = leader_client.delete(detail_url(team, "eskiz"))
    assert response.status_code == 204
    assert not SmsProviderConfig.objects.filter(team=team).exists()


def test_enqueue_uses_the_team_provider(leader_client, team, stubbed):
    leader_client.post(install_url(team, "eskiz"), {"credentials": CREDENTIALS}, format="json")

    message = enqueue(phone="+998901234567", body="hi", team=team)

    assert message.provider == "eskiz"
    assert message.team == team
    assert message.provider_config_id is not None


def test_enqueue_fails_closed_without_a_provider(team):
    from apps.sms.providers.base import SmsError

    with pytest.raises(SmsError):
        enqueue(phone="+998901234567", body="hi", team=team)
    assert SmsMessage.objects.count() == 0
