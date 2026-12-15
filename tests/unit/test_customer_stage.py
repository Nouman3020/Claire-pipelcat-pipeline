"""Customer-stage pieces that do not need a pipeline."""

from __future__ import annotations

import pytest

from claire.domain.models import EditTagRequest, Expect, IdentityKind, Intent
from claire.runtime.customer_stage import fast_kind, primary_reading, yes_no_intent
from claire.tpv.client import edit_receipt_key


@pytest.mark.parametrize(
    "text",
    ["yes", "Yes.", "yeah", "yep", "correct", "that's right", "sure", "I do"],
)
def test_clear_yes(text: str) -> None:
    assert yes_no_intent(text) is Intent.YES


@pytest.mark.parametrize("text", ["no", "No.", "nope", "not really", "I don't"])
def test_clear_no(text: str) -> None:
    assert yes_no_intent(text) is Intent.NO


@pytest.mark.parametrize(
    "text", ["yes but what is this", "hold on", "what?", "no it's priya", "", "yes no"]
)
def test_anything_else_goes_to_the_llm(text: str) -> None:
    assert yes_no_intent(text) is None


def test_fast_path_only_on_yes_no_nodes() -> None:
    assert fast_kind("customer_yes_15368_214974", "yes") == "yesno"
    assert fast_kind("customer_value_15368_214975", "yes") == ""
    assert fast_kind("customer_yes_15368_214974", "maybe") == ""


def test_digits_come_from_the_transcript_never_the_model() -> None:
    reading = primary_reading(
        IdentityKind.ACCOUNT_NUMBER,
        Expect.VALUE,
        {"account_number": "5632065374"},
        "five six three two zero six five zero three seven four five",
    )
    assert reading == {"account_number": "563206503745"}


def test_names_keep_the_models_clean_reading() -> None:
    reading = primary_reading(
        IdentityKind.NAME, Expect.VALUE, {"name": "Priya Sharma"}, "my name is Priya Sharma"
    )
    assert reading == {"name": "Priya Sharma"}


def test_address_zip_comes_from_the_transcript() -> None:
    reading = primary_reading(
        IdentityKind.ADDRESS,
        Expect.VALUE,
        {"street": "123 Main Street", "state": "Illinois", "zip": "6270"},
        "123 Main Street Illinois six two seven zero one",
    )
    assert reading == {"street": "123 Main Street", "state": "Illinois", "zip": "62701"}


def test_edit_receipt_key_hashes_the_value() -> None:
    request = EditTagRequest(lead_id=15368, field_id=2026, meta_key="email", value="a@b.com")
    key = edit_receipt_key(request)
    assert key.startswith("edit:15368:2026:email:")
    assert "a@b.com" not in key
    assert len(key.rsplit(":", 1)[1]) == 12
    assert key == edit_receipt_key(request)
    other = request.model_copy(update={"value": "c@d.com"})
    assert edit_receipt_key(other) != key


def test_a_date_of_birth_said_digit_by_digit_matches() -> None:
    from claire.matching.identity import match_dob

    reading = primary_reading(
        IdentityKind.DOB, Expect.VALUE, {"dob": "1985"}, "zero three one five one nine eight five"
    )
    assert reading == {"dob": "03/15/1985"}
    assert match_dob("1985-03-15", reading["dob"])


# ------------------------------------------------- digits said the way people say them


def _zip_of(text: str) -> str | None:
    return primary_reading(IdentityKind.ADDRESS, Expect.VALUE, {}, text).get("zip")


@pytest.mark.parametrize(
    "text",
    [
        "Annapolis, Maryland 21401.",
        "two one four zero one",
        "two one four zero one.",
        "Two, one, four, zero, one.",
        "two-one-four-oh-one",
        "twenty one four oh one",
        "21 401",
        "214 01.",
        "my zip is two one four zero one, Maryland",
        "21401-1234",
        "two one four, oh one",
    ],
)
def test_a_zip_code_is_read_however_it_is_said(text: str) -> None:
    assert _zip_of(text) == "21401"


def test_double_digits_in_a_zip_code() -> None:
    assert _zip_of("six two seven double oh") == "62700"


def test_a_five_digit_house_number_is_not_the_zip_code() -> None:
    assert _zip_of("12345 Main Street, Springfield, Illinois 62701") == "62701"


@pytest.mark.parametrize("text", ["I moved to Maryland", "123 Main Street", "four or five", ""])
def test_no_zip_code_is_invented(text: str) -> None:
    assert _zip_of(text) is None


def test_to_and_for_are_words_unless_they_sit_between_digits() -> None:
    assert _zip_of("I moved to 21401") == "21401"
    assert _zip_of("six two to oh one") == "62201"


def test_the_raw_address_reading_drops_the_spoken_zip_from_the_street() -> None:
    from claire.runtime.customer_stage import _alternates

    text = "Maryland Renaissance Festival, Annapolis, Maryland, two one four zero one."
    readings = _alternates(IdentityKind.ADDRESS, Expect.VALUE, {}, text, "")
    assert readings == [
        {"street": "Maryland Renaissance Festival, Annapolis, Maryland", "zip": "21401"}
    ]


@pytest.mark.parametrize(
    "text",
    [
        "oh one, one five, one nine eight oh.",
        "zero one fifteen nineteen eighty",
        "0 1 1 5 1 9 8 0",
    ],
)
def test_a_date_of_birth_said_in_groups_matches(text: str) -> None:
    from claire.matching.identity import match_dob

    reading = primary_reading(IdentityKind.DOB, Expect.VALUE, {}, text)
    assert reading == {"dob": "01/15/1980"}
    assert match_dob("1980-01-15", reading["dob"])


def test_a_date_of_birth_said_as_a_date_still_matches() -> None:
    from claire.matching.identity import match_dob

    reading = primary_reading(IdentityKind.DOB, Expect.VALUE, {}, "January 15, 1980.")
    assert match_dob("1980-01-15", reading["dob"])


def test_the_raw_address_reading_keeps_the_parts_only_the_model_heard() -> None:
    """The model may leave a place name out of `street`; the raw reading supplies it and the
    model's state and city stay, so the answer can match in one turn."""
    from claire.runtime.customer_stage import _alternates

    text = "Lakeview Harvest Fair, Fairtown, Ohio 43001."
    primary = primary_reading(
        IdentityKind.ADDRESS, Expect.VALUE, {"city": "Fairtown", "state": "Ohio"}, text
    )
    readings = _alternates(IdentityKind.ADDRESS, Expect.VALUE, primary, text, "")
    assert readings == [
        {
            "city": "Fairtown",
            "state": "Ohio",
            "street": "Lakeview Harvest Fair, Fairtown, Ohio",
            "zip": "43001",
        }
    ]


@pytest.mark.parametrize(
    "text",
    [
        "My account number is 563206503745.",
        "Account number 5632 0650 3745",
        "yeah it's five six three two zero six five zero three seven four five",
        "the account number is 56320650-3745.",
    ],
)
def test_lead_in_words_before_an_account_number_are_dropped(text: str) -> None:
    reading = primary_reading(IdentityKind.ACCOUNT_NUMBER, Expect.VALUE, {}, text)
    assert reading == {"account_number": "563206503745"}


def test_nova_is_the_cross_check_for_a_spoken_or_spelled_name() -> None:
    from claire.runtime.customer_stage import _independent

    assert _independent(IdentityKind.NAME, Expect.VALUE, "Peter Parker") == {"name": "Peter Parker"}
    assert _independent(IdentityKind.NAME, Expect.SPELLING, "Peter") == {"name": "Peter"}
    assert _independent(IdentityKind.EMAIL, Expect.SPELLING, "x") == {}
    assert _independent(IdentityKind.NAME, Expect.SPELLING, " ") == {}
