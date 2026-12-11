"""Spoken ID normalization. No network, and no ID text in logs."""

from claire.runtime.ids import normalize_spoken_id


def test_digit_words_and_grouped_zeros() -> None:
    spoken = "one zero one zero zero zero zero zero zero zero two two two"
    grouped = "one oh one, seven zeros, two two two"
    dashed = "1-0-1-0000000222"
    assert normalize_spoken_id(spoken, "lead") == "1010000000222"
    assert normalize_spoken_id(grouped, "lead") == "1010000000222"
    assert normalize_spoken_id(dashed, "lead") == "1010000000222"


def test_letters_fillers_and_short_digits() -> None:
    assert normalize_spoken_id("it's A one three zero nine", "agent") == "A1309"
    assert normalize_spoken_id("A as in apple 1309", "agent") == "A1309"
    assert normalize_spoken_id("bravo tango two four eight", "agent") == "BT248"
    assert normalize_spoken_id("B as in Bravo T as in Tango 248", "agent") == "BT248"
    assert normalize_spoken_id("one six one", "client") == "161"
    assert normalize_spoken_id("one zero", "lead") == "10"
    assert normalize_spoken_id("abc", "client") == ""
