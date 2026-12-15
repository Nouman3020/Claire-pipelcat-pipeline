"""Spec: local phone / email / date-of-birth checks (no TPV call)."""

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
