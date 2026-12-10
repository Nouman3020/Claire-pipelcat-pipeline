"""Spec: relaxed name matching (docs/FLOW.md, Name)."""

import pytest

from claire.matching.name import NameVerdict, match_name, match_spelled


@pytest.mark.parametrize(
    "record,heard",
    [
        ("Priya Sharma", "priya sharma"),
        ("Priya Sharma", "Pria Sarma"),  # sounds alike: accepted without spelling
        ("Priya Sharma", "Sharma Priya"),  # word order ignored
        ("Priya Kumari Sharma", "Priya Sharma"),  # middle name optional
        ("Priya Sharma", "Mrs. Priya Sharma"),  # titles ignored
        ("Catherine Smith", "Kathryn Smyth"),  # phonetic match
        ("Mohammed Khan", "Muhammad Khan"),
        ("John Doe", "Jon Doe"),
    ],
)
def test_similar_names_pass_without_spelling(record, heard):
    assert match_name(record, heard).verdict == NameVerdict.MATCH


def test_way_off_name_asks_to_spell_the_weak_parts():
    res = match_name("Priya Sharma", "Rahul Verma")
    assert res.verdict == NameVerdict.SPELL
    assert res.weak == ["Priya", "Sharma"]


def test_one_weak_part_asks_only_for_that_part():
    res = match_name("Priya Sharma", "Priya Shaw")
    assert res.verdict == NameVerdict.SPELL
    assert res.weak == ["Sharma"]


def test_first_name_only_is_incomplete():
    assert match_name("Priya Sharma", "Priya").verdict == NameVerdict.INCOMPLETE


def test_threshold_is_configurable():
    assert match_name("Priya Sharma", "Priya Shaw", threshold=0.80).verdict == NameVerdict.MATCH


@pytest.mark.parametrize("spelled", ["S H A R M A", "s-h-a-r-m-a", "Sharma"])
def test_spelled_letters_match(spelled):
    assert match_spelled("Sharma", spelled)


def test_spelled_letters_mismatch():
    assert not match_spelled("Sharma", "S H A W")


@pytest.mark.parametrize("record,heard", [("Priya", "Priyanka"), ("Jon", "Jonathan")])
def test_a_longer_name_that_only_extends_the_record_is_not_a_match(record, heard):
    assert match_name(f"{record} Sharma", f"{heard} Sharma").verdict == NameVerdict.SPELL
