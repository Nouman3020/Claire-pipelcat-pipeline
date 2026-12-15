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
