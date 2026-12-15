"""Spec: two recognizers, one decision. A Turn may carry alternate readings of the same answer
(e.g. Deepgram Nova-3 next to Flux). The engine uses the first reading that matches the record,
primary first, and flags when an alternate was used. If none matches, the primary is used, so
the normal re-ask / spell / correction path runs on what the primary recognizer heard.

Uses the real newdev script (validate_lead_real.json): Priya Sharma, 123 Main Street,
Springfield, IL 62701, priya.sharma@gmail.com, 1-217-555-0123, account 56320650-374-5.
"""

import json
from pathlib import Path

import pytest

from claire.domain.models import Expect, Intent, Turn
from claire.script import phrases as P
from claire.script.engine import CustomerEngine, EngineSettings
from claire.script.loader import load_lead

RAW = json.loads((Path(__file__).parents[1] / "fixtures" / "validate_lead_real.json").read_text())
LEAD = 15368
YES = Turn(intent=Intent.YES, quote="yes")

GOOD = {
    "name": {"name": "Priya Sharma"},
    "address": {"street": "123 Main Street", "state": "Illinois", "zip": "62701"},
    "phone": {"phone": "2175550123"},
    "email": {"email": "priya.sharma@gmail.com"},
}


def value(primary: dict, *alternates: dict) -> Turn:
    return Turn(
        intent=Intent.VALUE,
        fields=primary,
        quote=" ".join(primary.values()),
        alternates=list(alternates),
    )


@pytest.fixture
def engine():
    eng = CustomerEngine(load_lead(RAW), EngineSettings(vary_acknowledgements=False))
    eng.start()
    return eng


def to(engine, stop: str):
    """Answer correctly up to (not including) the question named by stop."""
    order = ["continue", "name", "address", "phone", "holder", "email", "account"]
    step = None
    for k in order:
        if k == stop:
            return step
        step = engine.handle(value(GOOD[k]) if k in GOOD else YES)
    return step


def answered(engine):
    return engine.staged[-1].question_id, engine.staged[-1].answer


def test_alternate_account_number_is_used_when_the_primary_dropped_a_digit(engine):
    to(engine, "account")
    step = engine.handle(
        value({"account_number": "5632065374 5"}, {"account_number": "56320650 374 5"})
    )
    assert answered(engine) == (215007, "Yes")
    assert f"alternate_reading:{LEAD}:215007" in step.flags


def test_alternate_phone_is_used(engine):
    to(engine, "phone")
    step = engine.handle(value({"phone": "217 555 0128"}, {"phone": "217 555 0123"}))
    assert answered(engine) == (214978, "Yes")
    assert step.question_key == f"{LEAD}:214977"


def test_alternate_name_avoids_a_spelling_request(engine):
    to(engine, "name")
    step = engine.handle(value({"name": "Maria Sharma"}, {"name": "Priya Sharma"}))
    assert answered(engine) == (214975, "Yes")
    assert step.say != P.ASK_SPELL.format(part="first name")


def test_alternate_address_with_the_right_zip_matches(engine):
    to(engine, "address")
    step = engine.handle(
        value(
            {"street": "123 Main Street", "state": "Illinois", "zip": "62710"},
            {"street": "123 Main Street", "state": "Illinois", "zip": "62701"},
        )
    )
    assert answered(engine) == (214976, "Yes")
    assert f"alternate_reading:{LEAD}:214976" in step.flags


def test_alternate_spelling_of_the_email_matches(engine):
    to(engine, "email")
    step = engine.handle(value({"email": "priya at yahoo dot com"}))
    assert step.say == P.ASK_SPELL.format(part="email address")
    engine.handle(
        value(
            {"spelled": "p r i y a dot s h a r m a at g m a l dot com"},
            {"spelled": "p r i y a dot s h a r m a at g m a i l dot com"},
        )
    )
    assert answered(engine) == (215006, "Yes")


def test_primary_is_used_when_the_primary_already_matches(engine):
    to(engine, "phone")
    step = engine.handle(value({"phone": "2175550123"}, {"phone": "2175550999"}))
    assert answered(engine) == (214978, "Yes")
    assert not any(f.startswith("alternate_reading") for f in step.flags)


def test_when_no_reading_matches_the_primary_drives_the_reask(engine):
    to(engine, "phone")
    step = engine.handle(value({"phone": "2175550999"}, {"phone": "2175550888"}))
    assert step.say == P.REPEAT_VALUE.format(label="phone number")
    assert step.expect == Expect.VALUE
    assert not engine.staged[-1].question_id == 214978


def test_alternates_are_ignored_for_yes_and_no(engine):
    to(engine, "holder")
    turn = Turn(intent=Intent.NO, quote="no", alternates=[{"name": "Priya Sharma"}])
    step = engine.handle(turn)
    assert step.done  # 0/0 question: a "no" declines, whatever the alternates say
