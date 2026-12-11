"""Spec: natural behaviour around the fixed script (customer stage).

The script itself is never reworded. What varies: Claire's own acknowledgements (deterministic,
no randomness), "take your time" holds, and short side answers that always return to the
pending question word for word.
"""

import pytest

from claire.domain.models import Expect, Intent, Outcome, Turn
from claire.script import phrases as P
from claire.script.engine import CustomerEngine, EngineSettings
from claire.script.loader import load_lead

YES = Turn(intent=Intent.YES, quote="yes")
NO = Turn(intent=Intent.NO, quote="no")

NAME_Q = "Can you please state your full name?"
ADDR_Q = "Can you please state your service address?"
EMAIL_Q = "Is your email address priya@gmail.com?"
PLAN_Q = "Do you authorize the switch to the 12 month plan at 11.9 cents per kilowatt hour?"


def value(**fields) -> Turn:
    return Turn(intent=Intent.VALUE, fields=fields, quote=" ".join(fields.values()))


@pytest.fixture
def engine(raw_lead):
    return CustomerEngine(load_lead(raw_lead))  # default settings: varied acknowledgements


def to_email(engine):
    engine.start()
    engine.handle(value(name="Priya Sharma"))
    return engine.handle(value(street="123 Main St", state="IL", zip="62701"))


# ----------------------------------------------------------------- acknowledgements


def test_acknowledgements_vary_in_a_fixed_order(engine):
    engine.start()
    first = engine.handle(value(name="Priya Sharma"))
    second = engine.handle(value(street="123 Main St", state="IL", zip="62701"))
    third = engine.handle(YES)
    assert first.say == P.join(P.ACKS[0], ADDR_Q)
    assert second.say == P.join(P.ACKS[1], EMAIL_Q)
    assert third.say == P.join(P.ACKS[2], PLAN_Q)


def test_same_answers_give_the_same_wording_every_time(raw_lead):
    def run():
        eng = CustomerEngine(load_lead(raw_lead))
        said = [to_email(eng).say]
        while not eng.finished:
            said.append(eng.handle(YES).say)
        return said

    assert run() == run()  # deterministic: no randomness, reproducible in tests and audits


def test_a_refusal_that_continues_gets_a_neutral_acknowledgement(engine):
    to_email(engine)
    engine.handle(YES)  # email
    engine.handle(YES)  # plan
    step = engine.handle(NO)  # paperless: no, continues
    assert any(step.say.startswith(a) for a in P.NEUTRAL_ACKS)
    assert not any(step.say.startswith(a) for a in ("Perfect", "Great"))


def test_acknowledgements_can_be_pinned(raw_lead):
    eng = CustomerEngine(load_lead(raw_lead), EngineSettings(vary_acknowledgements=False))
    step = to_email(eng)
    assert step.say == P.join(P.ACK, EMAIL_Q)


def test_script_wording_is_never_changed_by_variety(engine):
    step = to_email(engine)
    assert step.say.endswith(EMAIL_Q)
    assert engine.staged[1].question == ADDR_Q


# ----------------------------------------------------------------- hold on


def test_hold_says_take_your_time_and_keeps_the_question(engine):
    to_email(engine)
    step = engine.hold()
    assert step.say == P.TAKE_YOUR_TIME
    assert step.waiting and step.expect == Expect.YES_NO
    assert step.question_key == "5001:4"
    assert engine.handle(YES).question_key == "5001:5"  # answer after the pause still counts


def test_hold_does_not_use_up_unclear_attempts(engine):
    to_email(engine)
    engine.handle(YES)
    for _ in range(5):
        engine.hold()
    engine.handle(Turn(intent=Intent.UNCLEAR, quote="hmm"))
    step = engine.handle(YES)
    assert step.question_key == "5001:6"


# ----------------------------------------------------------------- side questions


def test_side_question_is_answered_then_the_question_is_repeated(engine):
    to_email(engine)
    step = engine.aside("I'm Claire, calling to confirm your enrollment.")
    assert step.say == f"I'm Claire, calling to confirm your enrollment. {EMAIL_Q}"
    assert step.expect == Expect.YES_NO and not engine.staged[2:]  # nothing answered


def test_side_questions_are_bounded_then_claire_steers_back(engine):
    to_email(engine)
    for _ in range(3):
        engine.aside("Happy to help.")
    step = engine.aside("Happy to help.")
    assert step.say == P.join(P.BACK_TO_SCRIPT, EMAIL_Q)
    assert "aside_limit:5001:4" in step.flags
    step = engine.aside("Happy to help.")
    assert step.flags == []  # flagged once per question


def test_aside_limit_resets_on_the_next_question(engine):
    to_email(engine)
    for _ in range(4):
        engine.aside("Sure.")
    engine.handle(YES)
    step = engine.aside("Sure.")
    assert step.say == f"Sure. {PLAN_Q}"


def test_hold_and_aside_are_refused_while_an_edit_is_pending_or_after_the_end(engine):
    to_email(engine)
    engine.handle(Turn(intent=Intent.NO, value="p@x.com"))
    engine.handle(YES)
    engine.handle(YES)  # permission -> edit pending
    with pytest.raises(RuntimeError):
        engine.hold()
    with pytest.raises(RuntimeError):
        engine.aside("Sure.")
    engine.on_edit_result(False)
    assert engine.outcome == Outcome.INCOMPLETE
    with pytest.raises(RuntimeError):
        engine.hold()
