"""Spec: what Claire's TTS receives for script text, codes and addresses."""

import pytest

from claire.matching.address import (
    Address,
    address_from_parts,
    format_address,
    meta_part,
    state_like,
)
from claire.speech import for_speech, pronounce


@pytest.mark.parametrize(
    "text,spoken",
    [
        ("please call 18006758877.", "please call 1 8 0 0 6 7 5 8 8 7 7."),
        ("code is W000000002217.", "code is W 0 0 0 0 0 0 0 0 2 2 1 7."),
        ("enroll is 56320650-374-5.", "enroll is 5 6 3 2 0 6 5 0, 3 7 4, 5."),
        ("at 1-217-555-0123 today", "at 1, 2 1 7, 5 5 5, 0 1 2 3 today"),
        ("rate 0.222 or 22.2 cents", "rate 0.222 or 22.2 cents"),
        ("a $50 card, $1000000 prize", "a $50 card, $1000000 prize"),
        ("an 11 month plan, 12-24 months", "an 11 month plan, 12-24 months"),
        ("Plan ABC12 and model X5", "Plan ABC12 and model X5"),
        ("utility  , and  ok .", "utility, and ok."),
    ],
)
def test_for_speech(text, spoken):
    assert for_speech(text) == spoken


def test_address_helpers_for_real_field_metas():
    parts = {
        "service_address_1": "123 Main Street",
        "service_address_2": "",
        "service_city": "Springfield",
        "service_state": "Illinois",
        "service_zipcode": "62701",
        "billing_address_1": "9 Other Road",
    }
    a = address_from_parts(parts)
    assert (a.street, a.city, a.state, a.zip) == (
        "123 Main Street",
        "Springfield",
        "Illinois",
        "62701",
    )
    assert format_address(a) == "123 Main Street, Springfield, Illinois 6 2 7 0 1"
    assert format_address(Address(street="1 A St", state="IL", zip="62701")) == (
        "1 A St, Illinois 6 2 7 0 1"
    )
    assert meta_part("service_zipcode") == "zip"
    assert meta_part("billing_address_1") == "street"
    assert meta_part("service_lat") is None
    assert state_like("Wisconsin", "IL") == "WI"
    assert state_like("wi", "Illinois") == "Wisconsin"


def test_an_email_read_back_spells_the_name_part_and_says_a_common_domain():
    from claire.speech import say_email, spell_out

    assert say_email("steve-parker7@gmail.com") == (
        spell_out("steve-parker7") + ", at gmail dot com"
    )
    assert say_email("a.b@yahoo.com").endswith(", at yahoo dot com")


def test_an_uncommon_email_domain_is_spelled_too():
    from claire.speech import say_email, spell_out

    assert say_email("a@xy.io") == spell_out("a") + ", at, " + spell_out("xy.io")


@pytest.mark.parametrize(
    "text,spoken",
    [
        ("This call is with TPV360.", "This call is with TPV three sixty."),
        ("TPV 360 is independent.", "TPV three sixty is independent."),
        ("tpv360's team", "TPV three sixty's team"),
        ("TPV-360", "TPV three sixty"),
        ("Call 360 times", "Call 360 times"),
        ("plain text", "plain text"),
    ],
)
def test_the_company_name_is_said_as_tpv_three_sixty(text, spoken):
    assert pronounce(text) == spoken
