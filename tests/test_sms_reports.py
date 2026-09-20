"""The SMS log: summary, filters, CSV, and the status sync."""

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from apps.sms.models import SmsMessage, SmsTemplate
from apps.sms.providers.base import StatusResult
from apps.teams.roles import Role
from apps.teams.services import add_member_by_phone, create_team

User = get_user_model()
pytestmark = pytest.mark.django_db

Status = SmsMessage.Status


@pytest.fixture
def leader(db):
    return User.objects.create_user(phone="+998901112233", first_name="Lead")


@pytest.fixture
def team(leader):
    return create_team(name="Brigade 7", created_by=leader)


@pytest.fixture
def template(db):
    return SmsTemplate.objects.create(
        code="payment_due_today", name="Due", body="Hi {{ client_name }}"
    )


@pytest.fixture
def leader_client(api_client, leader):
    api_client.force_authenticate(user=leader)
    return api_client


def make_message(team, *, status=Status.SENT, template=None, **fields) -> SmsMessage:
    return SmsMessage.objects.create(
        team=team,
        to_phone=fields.pop("to_phone", "+998901234567"),
        body=fields.pop("body", "Hi"),
        provider=fields.pop("provider", "console"),
        status=status,
        template=template,
        **fields,
    )


def summary_url(team) -> str:
    return reverse("sms-team:summary", kwargs={"team_pk": team.pk})


def list_url(team) -> str:
    return reverse("sms-team:message-list", kwargs={"team_pk": team.pk})


def export_url(team) -> str:
    return reverse("sms-team:message-export", kwargs={"team_pk": team.pk})


# --- summary ----------------------------------------------------------------


def test_summary_counts_delivery_and_cost(leader_client, team, template):
    now = timezone.now()
    make_message(team, delivered_at=now, cost=30000, cost_currency="UZS", template=template)
    make_message(team, delivered_at=now, cost=30000, cost_currency="UZS", template=template)
    make_message(team, status=Status.QUEUED)
    make_message(team, status=Status.FAILED)

    body = leader_client.get(summary_url(team)).json()

    assert body["total"] == 4
    assert body["sent"] == 2
    assert body["delivered"] == 2
    assert body["queued"] == 1
    assert body["failed"] == 1
    assert body["delivery_rate"] == 100.0
    assert body["cost"] == 60000
    assert body["cost_currency"] == "UZS"
    assert {"template": "payment_due_today", "count": 2} in body["by_template"]


def test_summary_respects_the_date_range(leader_client, team):
    old = make_message(team)
    SmsMessage.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=90))
    make_message(team)

    body = leader_client.get(summary_url(team)).json()
    assert body["total"] == 1


# --- the log ----------------------------------------------------------------


def test_list_filters_by_status_and_phone(leader_client, team):
    make_message(team, to_phone="+998901111111")
    make_message(team, status=Status.FAILED, to_phone="+998902222222")

    failed = leader_client.get(f"{list_url(team)}?status=failed").json()
    assert failed["count"] == 1
    assert failed["results"][0]["to_phone"] == "+998902222222"

    by_phone = leader_client.get(f"{list_url(team)}?phone=1111").json()
    assert by_phone["count"] == 1


def test_list_is_scoped_to_the_team(leader_client, team, db):
    other_team = create_team(
        name="Other", created_by=User.objects.create_user(phone="+998907000000")
    )
    make_message(team)
    make_message(other_team)

    assert leader_client.get(list_url(team)).json()["count"] == 1


def test_a_member_cannot_read_the_log(api_client, leader, team):
    member = User.objects.create_user(phone="+998905556677")
    add_member_by_phone(team=team, phone=member.phone, role=Role.MEMBER, actor=leader)
    api_client.force_authenticate(user=member)
    assert api_client.get(list_url(team)).status_code == 403


def test_an_outsider_is_a_404(api_client, team):
    outsider = User.objects.create_user(phone="+998909998877")
    api_client.force_authenticate(user=outsider)
    assert api_client.get(list_url(team)).status_code == 404


# --- export -----------------------------------------------------------------


def test_export_streams_the_filtered_csv(leader_client, team):
    make_message(team, to_phone="+998901111111", body="Hello")
    make_message(team, status=Status.FAILED, to_phone="+998902222222")

    response = leader_client.get(f"{export_url(team)}?status=sent")
    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/csv")

    text = b"".join(response.streaming_content).decode()
    lines = text.strip().splitlines()
    assert lines[0].startswith("created_at,to_phone,template,status")
    assert len(lines) == 2  # header + the one matching row
    assert "+998901111111" in lines[1]


# --- status sync ------------------------------------------------------------


class StubProvider:
    def __init__(self, result):
        self.result = result

    def status_detail(self, provider_message_id):
        return self.result


def test_sync_fills_delivery_parts_and_cost(monkeypatch, team):
    message = make_message(
        team,
        provider_message_id="req-1",
        sent_at=timezone.now(),
    )
    result = StatusResult(status="DELIVRD", parts=2, cost=60000, currency="UZS")
    monkeypatch.setattr(
        "apps.sms.management.commands.sms_sync_status.provider_for_message",
        lambda message: StubProvider(result),
    )

    call_command("sms_sync_status")

    message.refresh_from_db()
    assert message.provider_status == "DELIVRD"
    assert message.parts_count == 2
    assert message.cost == 60000
    assert message.cost_currency == "UZS"
    assert message.delivered_at is not None


def test_sync_skips_messages_without_a_provider_id(monkeypatch, team):
    make_message(team, sent_at=timezone.now())  # no provider_message_id

    def explode(message):  # pragma: no cover - must never run
        raise AssertionError("nothing should be polled")

    monkeypatch.setattr(
        "apps.sms.management.commands.sms_sync_status.provider_for_message", explode
    )
    call_command("sms_sync_status")
