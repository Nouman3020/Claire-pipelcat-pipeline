"""Spec: local phone / email / date-of-birth checks (no TPV call)."""

import pytest

from claire.matching.identity import match_dob, match_email, match_phone, normalize_email


def test_phone_matches_on_last_ten_digits_and_spoken_words():
    assert match_phone("+1 (217) 555-0123", "two one seven five five five zero one two three")
    assert match_phone("+1 (217) 555-0123", "217 555 0123")
    assert match_phone("2175550123", "two one seven, triple five, oh one two three")
    assert not match_phone("+1 (217) 555-0123", "217 555 0124")


def test_email_spoken_forms():
    assert normalize_email("Priya dot S at Gmail dot com") == "priya.s@gmail.com"
    assert match_email("priya.s@gmail.com", "p r i y a . s @ g m a i l . c o m")
    assert not match_email("priya.s@gmail.com", "priya@gmail.com")


def test_dob_any_format():
    assert match_dob("1990-03-15", "March 15th, 1990")
    assert match_dob("03/15/1990", "15 March 1990")
    assert not match_dob("1990-03-15", "March 16th, 1990")
    assert not match_dob("1990-03-15", "I don't know")


def test_account_number_ignores_dashes_spaces_case_and_spoken_digits():
    from claire.matching.identity import match_account

    assert match_account("56320650-374-5", "5632 0650 3745")
    assert match_account(
        "56320650-374-5", "five six three two zero six five zero three seven four five"
    )
    assert match_account("ab-12", "A B 1 2")
    assert not match_account("56320650-374-5", "56320650-374-6")
    assert not match_account("", "")


def test_email_digits_said_as_words():
    record = "steve-parker7@gmail.com"
    assert match_email(record, "steve dash parker seven at gmail dot com")
    assert match_email(record, "s t e v e dash p a r k e r seven at gmail dot com")
    # Words that only contain a number word, and spelled letters "o", stay as they are.
    assert normalize_email("someone at x dot com") == "someone@x.com"
    assert normalize_email("j o h n at x dot com") == "john@x.com"


# ------------------------------------- emails as the recognizer writes them (live call 15 Dec)


RECORD_EMAIL = "steve-parker7@gmail.com"


@pytest.mark.parametrize(
    "heard",
    [
        "steve dash parker seven at gmail dot com.",  # sentence full stop
        "Steve-Parker7@gmail.com.",
        "S, T, E, V, E, dash, P, A, R, K, E, R, seven, at, gmail, dot, com.",
        "S. T. E. V. E. Dash. P. A. R. K. E. R. 7. At gmail dot com.",
        "S-T-E-V-E dash P-A-R-K-E-R 7 at gmail dot com",
        "steve dash parker seven at the rate gmail dot com",
        "steve dash parker seven at the rate of gmail dot com",
        "steve dash parker number seven at gmail dot com",
        "steve dash parker seven at sign gmail dot com",
        "steve hyphen parker 7 @ gmail . com?",
    ],
)
def test_the_record_email_however_it_is_transcribed_matches(heard):
    assert match_email(RECORD_EMAIL, heard), normalize_email(heard)


@pytest.mark.parametrize(
    "heard",
    [
        "steve parker seven at gmail dot com",  # no dash: a different address
        "steve dash parker at gmail dot com",  # no 7
        "steve dash parker seven at gmail dot co",
        "steve dash parker seventy at gmail dot com",
        "S-T-E-V-E-P-A-R-K-E-R-7 at gmail dot com",  # hyphens between letters are not a dash
    ],
)
def test_a_different_email_never_matches(heard):
    assert not match_email(RECORD_EMAIL, heard), normalize_email(heard)


@pytest.mark.parametrize(
    "heard",
    [
        "My email is steve dash parker seven at gmail dot com.",
        "my email address is steve-parker7@gmail.com",
        "It's steve-parker7@gmail.com",
        "Yeah, it is steve dash parker seven at gmail dot com",
        "Sure. The email is steve-parker7 at gmail dot com.",
    ],
)
def test_lead_in_words_before_an_email_are_ignored(heard):
    assert match_email(RECORD_EMAIL, heard), normalize_email(heard)


def test_an_email_that_starts_like_a_lead_in_is_kept():
    assert normalize_email("mymail at x dot com") == "mymail@x.com"
    assert normalize_email("its dot me at x dot com") == "its.me@x.com"
