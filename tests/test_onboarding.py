"""Applications for access from numbers the bot has refused."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.onboarding.models import AccessRequest
from apps.users.models import PhoneLoginSession

pytestmark = pytest.mark.django_db

APPLY = "onboarding:request-create"


def refused_session(
    phone: str = "+998901234567",
    *,
    reason: str = "not_provisioned",
    expired: bool = False,
) -> PhoneLoginSession:
    return PhoneLoginSession.objects.create(
        phone=phone,
        mode=PhoneLoginSession.Mode.LINK,
        nonce=PhoneLoginSession.new_nonce(),
        status=PhoneLoginSession.Status.FAILED,
        failure_reason=reason,
        telegram_id=555,
        expires_at=timezone.now()
        + (timedelta(seconds=-1) if expired else timedelta(seconds=600)),
    )


def apply(api_client, session: PhoneLoginSession, **fields):
    payload = {"session_id": str(session.id), **fields}
    return api_client.post(reverse(APPLY), payload, format="json")


def test_a_proved_number_can_apply(api_client):
    session = refused_session()

    response = apply(api_client, session, company_name="Brigade 7")

    assert response.status_code == 201, response.data
    application = AccessRequest.objects.get()
    assert application.company_name == "Brigade 7"
    assert application.status == AccessRequest.Status.PENDING
    assert application.telegram_id == 555


def test_the_phone_comes_from_the_session_not_the_form(api_client):
    """The form must not be able to apply for somebody else's number."""
    session = refused_session(phone="+998901234567")

    apply(api_client, session, company_name="Brigade 7", phone="+998900000000")

    assert AccessRequest.objects.get().phone == "+998901234567"


def test_the_optional_fields_are_kept(api_client):
    session = refused_session()

    apply(
        api_client,
        session,
        company_name="Brigade 7",
        first_name="Aziz",
        last_name="Karimov",
        email="aziz@example.uz",
        note="Three crews.",
    )

    application = AccessRequest.objects.get()
    assert application.full_name == "Aziz Karimov"
    assert application.email == "aziz@example.uz"
    assert application.note == "Three crews."


def test_a_session_refused_for_a_different_reason_cannot_apply(api_client):
    session = refused_session(reason="mismatch")

    response = apply(api_client, session, company_name="Brigade 7")

    assert response.status_code == 403
    assert response.data["error"]["code"] == "not_eligible"
    assert not AccessRequest.objects.exists()


def test_an_expired_refusal_cannot_apply(api_client):
    session = refused_session(expired=True)

    response = apply(api_client, session, company_name="Brigade 7")

    assert response.status_code == 403
    assert not AccessRequest.objects.exists()


def test_applying_again_updates_the_open_request(api_client):
    session = refused_session()

    first = apply(api_client, session, company_name="Brigade 7")
    second = apply(api_client, session, company_name="Brigade 8")

    assert first.status_code == 201
    assert second.status_code == 200
    assert AccessRequest.objects.count() == 1
    assert AccessRequest.objects.get().company_name == "Brigade 8"


def test_a_corrected_name_replaces_the_earlier_one(api_client):
    """First contact is not always the better name; the applicant may fix it."""
    session = refused_session()
    apply(api_client, session, company_name="Old")
    apply(api_client, session, company_name="New")

    assert AccessRequest.objects.get().company_name == "New"
