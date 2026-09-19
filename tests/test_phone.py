"""Phone normalisation, and the two places a bad number used to go wrong.

A number arriving without a leading ``+`` is ambiguous — typed by hand it is
national, sent by Telegram it is international with the plus stripped — and
both readings have to work. Getting this wrong is not cosmetic: it decides
whether two records are the same person.
"""

from __future__ import annotations

import pytest
from django.contrib.auth import authenticate, get_user_model
from django.test import override_settings

from apps.core.phone import InvalidPhoneNumber, normalize_phone, phones_match

User = get_user_model()

E164 = "+998901234567"


# --- national numbers, typed by hand ---------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "901234567",
        "90 123 45 67",
        "90-123-45-67",
        "  901234567  ",
    ],
)
def test_a_national_number_is_read_against_the_default_region(raw):
    """The regression. `DEFAULT_PHONE_REGION` is UZ, so these are UZ numbers.

    These used to raise: the old code prepended "+" unconditionally, which made
    `901234567` into the nonexistent `+901234567` and meant the region setting
    never applied to anything.
    """
    assert normalize_phone(raw) == E164


def test_the_region_argument_overrides_the_setting():
    # +1 202 555 0123 is a reserved US test number.
    assert normalize_phone("2025550123", region="US") == "+12025550123"


@override_settings(DEFAULT_PHONE_REGION="RU")
def test_the_region_setting_is_actually_consulted():
    assert normalize_phone("9161234567") == "+79161234567"


# --- international numbers, with or without the plus -----------------------


@pytest.mark.parametrize(
    "raw",
    [
        "+998901234567",
        "998901234567",  # Telegram strips the plus
        "+998 90 123 45 67",
        "998-90-123-45-67",
    ],
)
def test_an_international_number_survives_either_way(raw):
    assert normalize_phone(raw) == E164


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("12025550123", "+12025550123"),
        ("79161234567", "+79161234567"),
    ],
)
def test_a_foreign_number_without_a_plus_is_still_international(raw, expected):
    """Telegram sends these for anyone outside the default region.

    They cannot be read as national UZ numbers, so the international reading is
    the one that has to win.
    """
    assert normalize_phone(raw) == expected


def test_both_readings_agree_when_both_parse():
    """`998200064737` is valid read either way, and means the same thing.

    libphonenumber recognises the leading country code even in the national
    form, so trying national first costs nothing.
    """
    assert normalize_phone("998200064737") == normalize_phone("+998200064737")


# --- refusals ---------------------------------------------------------------


@pytest.mark.parametrize("raw", ["", "   ", None])
def test_an_empty_number_is_refused(raw):
    with pytest.raises(InvalidPhoneNumber):
        normalize_phone(raw)


@pytest.mark.parametrize("raw", ["12345", "+", "abcdefghi", "0901234567", "+9989012345678901"])
def test_a_number_that_cannot_be_dialled_is_refused(raw):
    with pytest.raises(InvalidPhoneNumber):
        normalize_phone(raw)


def test_phones_match_compares_across_shapes_without_raising():
    assert phones_match("901234567", "+998 90 123 45 67")
    assert phones_match("998901234567", E164)
    assert not phones_match("901234567", "901234568")
    # Never raises, whatever it is handed.
    assert not phones_match("nonsense", E164)


# --- the admin login form ---------------------------------------------------


@pytest.mark.django_db
def test_a_user_is_found_by_any_shape_of_their_number(user):
    for raw in ["+998901234567", "998901234567", "901234567", "90 123 45 67"]:
        assert User.objects.get_by_natural_key(raw) == user


@pytest.mark.django_db
def test_an_unparseable_number_is_no_such_user_rather_than_an_error():
    """The second half of the bug.

    `ModelBackend.authenticate` only catches `DoesNotExist`, so a
    `ValidationError` raised here escaped as a 500 from the admin login form.
    Typing a number wrong is a failed sign-in, not a server error.
    """
    with pytest.raises(User.DoesNotExist):
        User.objects.get_by_natural_key("not-a-phone")


@pytest.mark.django_db
def test_authenticate_refuses_a_bad_number_quietly(user):
    """What the admin form actually calls. It must return None, never raise."""
    user.set_password("correct-horse-battery-staple")
    user.save(update_fields=["password"])

    assert authenticate(username="not-a-phone", password="whatever") is None
    assert authenticate(username="12345", password="whatever") is None
    assert authenticate(username="+998999999999", password="whatever") is None


@pytest.mark.django_db
def test_authenticate_accepts_the_number_in_national_form(user):
    """Signing in to the admin with the number as it is normally written."""
    password = "correct-horse-battery-staple"
    user.set_password(password)
    user.is_staff = True
    user.save(update_fields=["password", "is_staff"])

    assert authenticate(username="901234567", password=password) == user
    assert authenticate(username="+998901234567", password=password) == user
