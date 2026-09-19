"""E.164 parsing.

Every phone in this system goes through :func:`normalize_phone` before it is
stored or compared, so the same number typed three ways has to come out as one
string — otherwise a client is added twice, an invite never matches the person
it was meant for, and a login compares two spellings of the same number and
refuses.
"""

import pytest
from django.test import override_settings

from apps.core.phone import InvalidPhoneNumber, normalize_phone, phones_match

E164 = "+998901234567"


@pytest.mark.parametrize(
    "written",
    [
        "+998901234567",
        "+998 90 123 45 67",
        "+998 90 123-45-67",
        # What Telegram sends: the full international number without a plus.
        "998901234567",
        # What an operator types when everybody they deal with is local.
        "901234567",
        "90 123 45 67",
        "  +998901234567  ",
    ],
)
def test_the_same_number_written_any_way_comes_out_once(written):
    assert normalize_phone(written) == E164


def test_a_local_number_is_read_against_the_configured_region():
    with override_settings(DEFAULT_PHONE_REGION="UZ"):
        assert normalize_phone("901234567") == E164


def test_a_plus_less_international_number_is_not_mistaken_for_a_local_one():
    """``998901234567`` is a whole number, not a Uzbek national one.

    International is tried first for exactly this case; the other order would
    mangle every number Telegram sends.
    """
    assert normalize_phone("998901234567") == E164


def test_a_number_from_another_country_survives_the_region_default():
    with override_settings(DEFAULT_PHONE_REGION="UZ"):
        assert normalize_phone("+442071838750") == "+442071838750"


@pytest.mark.parametrize("written", ["", "   ", None])
def test_a_missing_number_says_so(written):
    with pytest.raises(InvalidPhoneNumber) as exc:
        normalize_phone(written)
    assert "required" in str(exc.value)


@pytest.mark.parametrize(
    "written",
    ["12", "abc", "+998", "9012345", "99890123456789012", "+1", "not a phone"],
)
def test_anything_that_is_not_a_dialable_number_is_refused(written):
    with pytest.raises(InvalidPhoneNumber):
        normalize_phone(written)


def test_phones_match_compares_after_normalising():
    assert phones_match("+998 90 123 45 67", "998901234567")
    assert phones_match("90 123 45 67", E164)
    assert not phones_match(E164, "+998901234568")


def test_phones_match_never_raises_on_rubbish():
    assert not phones_match("abc", E164)
    assert not phones_match("", "")
