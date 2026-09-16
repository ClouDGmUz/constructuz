"""Profile, password, and token-lifecycle endpoints."""

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from conftest import PHONE

User = get_user_model()
pytestmark = pytest.mark.django_db

PASSWORD = "Str0ng-Passw0rd!"


def test_me_requires_authentication(api_client):
    assert api_client.get(reverse("users:me")).status_code == 401


def test_me_returns_current_user(auth_client, user):
    response = auth_client.get(reverse("users:me"))
    assert response.status_code == 200
    assert response.data["phone"] == PHONE
    assert response.data["has_telegram"] is False


def test_me_updates_profile_but_not_phone(auth_client, user):
    response = auth_client.patch(
        reverse("users:me"), {"first_name": "Renamed", "phone": "+12025550175"}
    )
    assert response.status_code == 200
    user.refresh_from_db()
    assert user.first_name == "Renamed"
    assert user.phone == PHONE  # phone is read-only; only Telegram can change it


def test_error_envelope_shape(api_client):
    response = api_client.get(reverse("users:me"))
    assert set(response.data["error"]) == {"code", "message", "details"}


# --- passwords --------------------------------------------------------------


def test_telegram_only_user_can_set_a_first_password(auth_client, user):
    assert not user.has_usable_password()
    response = auth_client.post(reverse("users:password-set"), {"new_password": PASSWORD})
    assert response.status_code == 204, response.data
    user.refresh_from_db()
    assert user.check_password(PASSWORD)


def test_changing_an_existing_password_requires_the_current_one(auth_client, user):
    user.set_password(PASSWORD)
    user.save()

    missing = auth_client.post(reverse("users:password-set"), {"new_password": "An0ther-Pass!"})
    assert missing.status_code == 400
    assert "current_password" in missing.data["error"]["details"]

    ok = auth_client.post(
        reverse("users:password-set"),
        {"current_password": PASSWORD, "new_password": "An0ther-Pass!"},
    )
    assert ok.status_code == 204


def test_weak_password_is_rejected(auth_client, user):
    response = auth_client.post(reverse("users:password-set"), {"new_password": "12345"})
    assert response.status_code == 400
    assert "new_password" in response.data["error"]["details"]


# --- password login (staff path) -------------------------------------------


def test_password_login_with_phone(api_client, user):
    user.set_password(PASSWORD)
    user.save()

    response = api_client.post(reverse("users:login"), {"phone": PHONE, "password": PASSWORD})
    assert response.status_code == 200, response.data
    assert response.data["access"]
    assert response.data["user"]["phone"] == PHONE


def test_password_login_accepts_unnormalised_phone(api_client, user):
    user.set_password(PASSWORD)
    user.save()

    response = api_client.post(
        reverse("users:login"), {"phone": "998 90 123 45 67", "password": PASSWORD}
    )
    assert response.status_code == 200, response.data


def test_password_login_blocked_for_telegram_only_accounts(api_client, user):
    response = api_client.post(reverse("users:login"), {"phone": PHONE, "password": PASSWORD})
    assert response.status_code == 401


# --- token lifecycle --------------------------------------------------------


def test_refresh_and_logout(api_client, user):
    user.set_password(PASSWORD)
    user.save()
    tokens = api_client.post(
        reverse("users:login"), {"phone": PHONE, "password": PASSWORD}
    ).data

    refreshed = api_client.post(reverse("users:token-refresh"), {"refresh": tokens["refresh"]})
    assert refreshed.status_code == 200

    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
    logout = api_client.post(reverse("users:logout"), {"refresh": refreshed.data["refresh"]})
    assert logout.status_code == 205

    replay = api_client.post(reverse("users:token-refresh"), {"refresh": refreshed.data["refresh"]})
    assert replay.status_code == 401


# --- model rules ------------------------------------------------------------


def test_create_user_normalises_phone_and_disables_password(db):
    user = User.objects.create_user(phone="998901234567")
    assert user.phone == PHONE
    assert not user.has_usable_password()


def test_superuser_requires_a_password(db):
    with pytest.raises(ValueError, match="must have a password"):
        User.objects.create_superuser(phone=PHONE)


def test_superuser_is_created_verified(db):
    admin = User.objects.create_superuser(phone=PHONE, password=PASSWORD)
    assert admin.is_staff and admin.is_superuser and admin.is_phone_verified


def test_multiple_users_may_have_no_email(db):
    User.objects.create_user(phone=PHONE)
    User.objects.create_user(phone="+998907654321")
    assert User.objects.filter(email__isnull=True).count() == 2


def test_email_is_unique_when_set(db):
    from django.db import IntegrityError

    User.objects.create_user(phone=PHONE, email="dup@example.com")
    with pytest.raises(IntegrityError):
        User.objects.create_user(phone="+998907654321", email="dup@example.com")
