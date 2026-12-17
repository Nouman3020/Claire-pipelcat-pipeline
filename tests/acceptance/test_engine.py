"""Spec: the customer-stage engine (docs/FLOW.md, Customer stage). THIS IS THE SPEC IN CODE.

Implement claire/script/engine.py until every test passes. Never edit these tests to make them pass.
Fixture questions (tests/fixtures/validate_lead_synthetic.json):
  1 statement | 2 name (open, 0/0) | 3 address (open, 0/0)
  4 "Is your email [EMAIL]?" (editable, continue)
  5 plan consent (0/0) | 6 paperless (0/1) | 7 bills to email, only if 6 = yes (0/1) | 8 terms (0/0)
"""

import pytest

from claire.domain.models import EditTagRequest, Expect, Intent, Outcome, Turn
from claire.script import phrases as P
from claire.script.engine import CustomerEngine, EngineSettings
from claire.script.loader import load_lead
from claire.speech import say_email

YES = Turn(intent=Intent.YES, quote="yes")
NO = Turn(intent=Intent.NO, quote="no")
HUH = Turn(intent=Intent.UNCLEAR, quote="what?")

NAME_Q = "Can you please state your full name?"
ADDR_Q = "Can you please state your service address?"
EMAIL_Q = "Is your email address priya@gmail.com?"
PLAN_Q = "Do you authorize the switch to the 12 month plan at 11.9 cents per kilowatt hour?"
PAPER_Q = "Would you like paperless billing?"
TERMS_Q = "Do you agree to the terms explained to you today?"


def value(**fields) -> Turn:
    return Turn(intent=Intent.VALUE, fields=fields, quote=" ".join(fields.values()))


@pytest.fixture
def engine(raw_lead):
    return CustomerEngine(load_lead(raw_lead), EngineSettings(vary_acknowledgements=False))


def to_email(engine):
    engine.start()
    engine.handle(value(name="Priya Sharma"))
    return engine.handle(value(street="123 Main St", state="IL", zip="62701"))


def answers(engine):
    return [(a.question_id, a.answer) for a in engine.staged]


# ----------------------------------------------------------------- start


def test_start_speaks_statements_then_the_first_question(engine):
    step = engine.start()
    assert step.say == f"This call is recorded for quality and verification purposes. {NAME_Q}"
    assert step.expect == Expect.VALUE and step.question_key == "5001:2"


def test_introduction_is_spoken_first(raw_lead):
    eng = CustomerEngine(load_lead(raw_lead), EngineSettings(introduction="Hello, this is Claire."))
    assert eng.start().say.startswith("Hello, this is Claire. This call is recorded")


# ----------------------------------------------------------------- name


def test_similar_sounding_name_passes(engine):
    engine.start()
    step = engine.handle(value(name="Pria Sarma"))
    assert step.say == P.join(P.ACK, ADDR_Q)
    assert answers(engine) == [(2, "Verified")]


def test_way_off_name_asks_to_spell_then_passes_on_correct_spelling(engine):
    engine.start()
    step = engine.handle(value(name="Rahul Verma"))
    assert step.say == P.ASK_SPELL.format(part="full name")
    assert step.expect == Expect.SPELLING
    step = engine.handle(value(spelled="P R I Y A S H A R M A"))
    assert step.question_key == "5001:3"
    assert answers(engine) == [(2, "Verified")]


def test_one_weak_part_spells_only_that_part(engine):
    engine.start()
    step = engine.handle(value(name="Priya Shaw"))
    assert step.say == P.ASK_SPELL.format(part="last name")


def test_wrong_spelling_on_non_editable_stop_question_declines_after_three_tries(engine):
    """Three tries in all: the name, a spelling, one more spelling. Then decline."""
    engine.start()
    step = engine.handle(value(name="Rahul Verma"))
    assert step.say == P.ASK_SPELL.format(part="full name")
    step = engine.handle(value(spelled="R A H U L V E R M A"))
    assert step.say == P.ASK_SPELL_AGAIN.format(part="full name")
    assert not step.done
    step = engine.handle(value(spelled="R A H U L V E R M A"))
    assert step.done and step.outcome == Outcome.DECLINED
    assert step.say == P.HOLD_DECLINE
    assert answers(engine) == [(2, "Not Verified")]
    assert "name_mismatch:5001:2" in engine.flags


# The live recognizer is given the record's words as hints (keyterms) and can write the record's
# name for a different one ("Peter" -> "Steve"). The second recognizer gets no hints: the name
# passes only if it heard something close too (TPV360_NAME_CROSS_CHECK_THRESHOLD).


def named(name: str, independent: str | None = None) -> Turn:
    extra = {"independent": {"name": independent}} if independent is not None else {}
    return Turn(intent=Intent.VALUE, fields={"name": name}, quote=name, **extra)


def test_name_the_unhinted_recognizer_heard_differently_is_spelled(engine):
    engine.start()
    step = engine.handle(named("Priya Sharma", independent="Maria Sharma"))
    assert step.say == P.ASK_SPELL.format(part="first name")
    assert "name_cross_check:5001:2" in engine.flags
    step = engine.handle(value(spelled="P R I Y A"))
    assert step.question_key == "5001:3"


def test_wrong_name_written_as_the_record_declines_after_three_tries(engine):
    engine.start()
    step = engine.handle(named("Priya Sharma", independent="Rahul Verma"))
    assert step.say == P.ASK_SPELL.format(part="full name")
    step = engine.handle(value(spelled="R A H U L V E R M A"))
    assert step.say == P.ASK_SPELL_AGAIN.format(part="full name")
    step = engine.handle(value(spelled="R A H U L V E R M A"))
    assert step.outcome == Outcome.DECLINED


@pytest.mark.parametrize("independent", ["Pria Sharma", "my name is Priya Sherma", "", "Priya"])
def test_name_passes_when_the_unhinted_recognizer_agrees_or_has_nothing(engine, independent):
    """Close readings agree; an empty or partial second reading is no evidence either way."""
    engine.start()
    step = engine.handle(named("Priya Sharma", independent=independent))
    assert step.question_key == "5001:3"
    assert not any(f.startswith("name_cross_check") for f in engine.flags)


def test_spelling_the_full_name_when_asked_for_one_part_passes(engine):
    engine.start()
    step = engine.handle(value(name="Maria Sharma"))
    assert step.say == P.ASK_SPELL.format(part="first name")
    step = engine.handle(value(spelled="P R I Y A S H A R M A"))
    assert step.question_key == "5001:3"


def spelled(text: str, independent: str | None = None) -> Turn:
    extra = {"independent": {"name": independent}} if independent is not None else {}
    return Turn(intent=Intent.VALUE, fields={"spelled": text}, quote=text, **extra)


def test_at_the_spelling_a_word_needs_the_unhinted_recognizer_to_agree(engine):
    """Asked to spell, the caller says the name as a word: the hinted recognizer may have
    written the record's word. Letters said one by one need no cross-check."""
    engine.start()
    engine.handle(value(name="Maria Sharma"))
    step = engine.handle(spelled("Priya", independent="Maria"))
    assert step.say == P.ASK_SPELL_AGAIN.format(part="first name")
    step = engine.handle(spelled("P R I Y A", independent="Maria"))
    assert step.question_key == "5001:3"


@pytest.mark.parametrize("independent", ["Priya", "P R I Y A", ""])
def test_at_the_spelling_a_word_passes_when_the_unhinted_recognizer_agrees(engine, independent):
    engine.start()
    engine.handle(value(name="Maria Sharma"))
    step = engine.handle(spelled("Priya", independent=independent))
    assert step.question_key == "5001:3"


def test_first_name_only_asks_for_full_name(engine):
    engine.start()
    step = engine.handle(value(name="Priya"))
    assert step.say == P.ASK_FULL_NAME
    step = engine.handle(value(name="Priya Sharma"))
    assert step.question_key == "5001:3"


# ----------------------------------------------------------------- address


def test_part_of_the_address_that_fits_asks_once_for_the_full_address(engine):
    engine.start()
    engine.handle(value(name="Priya Sharma"))
    step = engine.handle(value(zip="62701"))
    assert step.say == P.ADDRESS_ASK_FULL.format(parts="street address, state and ZIP code")
    assert step.expect == Expect.VALUE and step.question_key == "5001:3"
    step = engine.handle(value(state="Illinois", street="one two three Main Street"))
    assert step.say == P.join(P.ACK, EMAIL_Q)
    assert answers(engine) == [(2, "Verified"), (3, "Verified")]


def test_address_in_one_go(engine):
    step = to_email(engine)
    assert step.question_key == "5001:4"


def test_address_mismatch_gets_three_tries_then_declines(engine):
    """A partly right first answer gets the free full-address ask; then three wrong tries."""
    engine.start()
    engine.handle(value(name="Priya Sharma"))
    step = engine.handle(value(street="125 Main St", state="IL", zip="62701"))
    assert step.say == P.ADDRESS_ASK_FULL.format(parts="street address, state and ZIP code")
    step = engine.handle(value(street="125 Main St"))
    assert step.say == P.ADDRESS_REPEAT.format(parts="street address")
    step = engine.handle(value(street="125 Main St"))
    assert step.say == P.ADDRESS_REPEAT_SLOW.format(parts="street address")
    assert not step.done
    step = engine.handle(value(street="125 Main St"))
    assert step.outcome == Outcome.DECLINED
    assert "address_mismatch:5001:3" in engine.flags


def test_optional_address_part_mismatch_is_flagged_not_blocking(engine):
    engine.start()
    engine.handle(value(name="Priya Sharma"))
    step = engine.handle(value(street="123 Main St", city="Chicago", state="IL", zip="62701"))
    assert step.question_key == "5001:4"
    assert "address_optional_mismatch:city" in engine.flags


# ----------------------------------------------------------------- editable + continue (1/1)


def test_editable_continue_no_offers_update_and_declining_offer_continues(engine):
    to_email(engine)
    step = engine.handle(NO)
    assert step.say == P.OFFER_UPDATE.format(label="email")
    step = engine.handle(NO)
    assert step.say == P.join(P.ACK, PLAN_Q)
    assert answers(engine)[-1] == (4, "No")


def test_full_correction_flow_calls_edit_tag_after_permission(engine):
    to_email(engine)
    step = engine.handle(Turn(intent=Intent.NO, value="priya dot s at yahoo dot com"))
    spelled = say_email("priya.s@yahoo.com")
    assert step.say == P.READBACK.format(value=spelled)
    step = engine.handle(YES)
    assert step.say == P.PERMISSION.format(label="email", value=spelled)
    step = engine.handle(YES)
    assert step.say == P.HOLD_EDIT and step.expect == Expect.NONE
    assert step.edits == [
        EditTagRequest(lead_id=5001, field_id=21, meta_key="email", value="priya.s@yahoo.com")
    ]
    with pytest.raises(RuntimeError):
        engine.handle(YES)  # must wait for the edit result
    step = engine.on_edit_result(True)
    assert step.say == P.join(P.UPDATED, PLAN_Q)
    assert answers(engine)[-1] == (4, "Yes")
    assert "edited:5001:4" in engine.flags
    engine.handle(YES)  # plan
    step = engine.handle(YES)  # paperless -> question 7 uses the NEW email
    assert step.say == P.join(P.ACK, "Can we send your bills to priya.s@yahoo.com?")


def test_offer_yes_asks_for_the_correct_value(engine):
    to_email(engine)
    engine.handle(NO)
    step = engine.handle(YES)
    assert step.say == P.ASK_CORRECT.format(label="email")
    assert step.expect == Expect.VALUE
    step = engine.handle(value(email="p@x.com"))
    assert step.say == P.READBACK.format(value=say_email("p@x.com"))


def test_permission_refused_stages_negative_and_continues(engine):
    to_email(engine)
    engine.handle(Turn(intent=Intent.NO, value="p@x.com"))
    engine.handle(YES)
    step = engine.handle(NO)
    assert step.say == P.join(P.ACK, PLAN_Q)
    assert answers(engine)[-1] == (4, "No")


def test_edit_failure_ends_the_call_incomplete(engine):
    to_email(engine)
    engine.handle(Turn(intent=Intent.NO, value="p@x.com"))
    engine.handle(YES)
    engine.handle(YES)
    step = engine.on_edit_result(False)
    assert step.done and step.outcome == Outcome.INCOMPLETE
    assert step.say == P.EDIT_FAILED
    assert engine.script.enrollment[5001]["[EMAIL]"].value == "priya@gmail.com"


def test_readback_rejections_are_bounded(engine):
    to_email(engine)
    engine.handle(Turn(intent=Intent.NO, value="a@x.com"))
    engine.handle(NO)  # attempt 1 -> ask correct value
    engine.handle(value(email="b@x.com"))
    engine.handle(NO)  # attempt 2
    engine.handle(value(email="c@x.com"))
    step = engine.handle(NO)  # attempt 3 = limit -> refused, continue (1/1)
    assert step.question_key == "5001:5"
    assert answers(engine)[-1] == (4, "No")


def test_saying_the_record_value_counts_as_yes(engine):
    to_email(engine)
    step = engine.handle(Turn(intent=Intent.VALUE, value="Priya at Gmail dot com"))
    assert step.question_key == "5001:5"
    assert answers(engine)[-1] == (4, "Yes")


# ----------------------------------------------------------------- editable + stop (1/0)


def test_editable_stop_requires_capture_and_refusal_declines(raw_lead):
    raw_lead["questions"][3]["continue_on_negative_answer"] = 0
    eng = CustomerEngine(load_lead(raw_lead), EngineSettings(vary_acknowledgements=False))
    to_email(eng)
    step = eng.handle(NO)
    assert step.say == P.ASK_CORRECT.format(label="email")
    step = eng.handle(NO)  # refuses to give it
    assert step.outcome == Outcome.DECLINED
    assert answers(eng)[-1] == (4, "No")


# ----------------------------------------------------------------- yes/no + conditions


def test_negative_with_continue_skips_conditioned_question(engine):
    to_email(engine)
    engine.handle(YES)  # email
    engine.handle(YES)  # plan
    step = engine.handle(NO)  # paperless: continue; question 7 needs paperless = yes -> skipped
    assert step.say == P.join(P.ACK, TERMS_Q)
    assert answers(engine)[-1] == (6, "No")


def test_negative_without_continue_declines(engine):
    to_email(engine)
    engine.handle(YES)
    step = engine.handle(NO)  # plan consent is 0/0
    assert step.done and step.outcome == Outcome.DECLINED
    assert answers(engine)[-1] == (5, "No")


def test_unclear_is_re_asked_then_treated_as_negative(engine):
    to_email(engine)
    engine.handle(YES)
    step = engine.handle(HUH)
    assert step.say == P.join(P.REASK_YES_NO, PLAN_Q)
    engine.handle(HUH)
    step = engine.handle(HUH)  # max_unclear = 3
    assert step.outcome == Outcome.DECLINED
    assert "unclear_exhausted:5001:5" in engine.flags


def test_repeat_does_not_count(engine):
    to_email(engine)
    engine.handle(YES)
    assert engine.repeat().say == PLAN_Q
    assert engine.handle(YES).question_key == "5001:6"


# ----------------------------------------------------------------- full call


def test_happy_path_verifies_and_stages_every_answer_in_order(engine):
    to_email(engine)
    for _ in range(5):
        step = engine.handle(YES)
    assert step.done and step.outcome == Outcome.VERIFIED
    assert step.say == P.HOLD_FINAL
    assert answers(engine) == [
        (2, "Verified"),
        (3, "Verified"),
        (4, "Yes"),
        (5, "Yes"),
        (6, "Yes"),
        (7, "Yes"),
        (8, "Yes"),
    ]
    assert engine.staged[3].question == PLAN_Q  # rendered text is saved
    assert all(a.parent_lead_id == 9001 for a in engine.staged)


def test_statements_are_never_staged(engine):
    to_email(engine)
    for _ in range(5):
        engine.handle(YES)
    assert 1 not in [a.question_id for a in engine.staged]


def test_abort_and_handle_after_finish(engine):
    to_email(engine)
    assert engine.abort() == Outcome.INCOMPLETE
    assert engine.finished
    with pytest.raises(RuntimeError):
        engine.handle(YES)


# ----------------------------------------------------------------- three tries, update policy


def test_name_right_on_the_third_try_passes(engine):
    engine.start()
    engine.handle(value(name="Rahul Verma"))
    engine.handle(value(spelled="R A H U L V E R M A"))
    step = engine.handle(value(spelled="P R I Y A S H A R M A"))
    assert step.question_key == "5001:3"
    assert answers(engine) == [(2, "Verified")]


def test_first_name_only_is_not_a_wrong_try(engine):
    engine.start()
    for _ in range(3):
        step = engine.handle(value(name="Priya"))
        assert step.say == P.ASK_FULL_NAME
    step = engine.handle(value(name="Priya Sharma"))
    assert step.question_key == "5001:3"


def test_missing_address_parts_are_not_wrong_tries(engine):
    engine.start()
    engine.handle(value(name="Priya Sharma"))
    step = engine.handle(value(zip="62701"))
    assert step.say == P.ADDRESS_ASK_FULL.format(parts="street address, state and ZIP code")
    step = engine.handle(value(state="Illinois"))
    assert step.say == P.ADDRESS_ASK_MISSING.format(parts="street address")
    step = engine.handle(value(street="125 Main St"))  # wrong street: try 1
    assert step.say == P.ADDRESS_REPEAT.format(parts="street address")
    step = engine.handle(value(street="123 Main Street"))
    assert step.question_key == "5001:4"


def test_a_missing_street_is_asked_for_again_in_plain_words(engine):
    engine.start()
    engine.handle(value(name="Priya Sharma"))
    step = engine.handle(value(state="IL", zip="62701"))
    assert step.say == P.ADDRESS_ASK_FULL.format(parts="street address, state and ZIP code")
    step = engine.handle(value(state="Illinois"))  # still no street: try 1
    assert step.say == P.ADDRESS_ASK_MISSING_AGAIN.format(parts="street address")
    step = engine.handle(value(street="123 Main Street"))
    assert step.question_key == "5001:4"


def test_a_zip_code_that_never_comes_through_is_asked_digit_by_digit_then_declines(engine):
    """The first ask is free; every ask after it for the same missing part is one of the
    three tries, so the address cannot loop for ever."""
    engine.start()
    engine.handle(value(name="Priya Sharma"))
    step = engine.handle(value(street="123 Main Street", state="IL"))
    assert step.say == P.ADDRESS_ASK_FULL.format(parts="street address, state and ZIP code")
    step = engine.handle(value(state="IL"))  # try 1
    assert step.say == P.ADDRESS_ZIP_AGAIN
    step = engine.handle(value(state="IL"))  # try 2
    assert step.say == P.ADDRESS_ZIP_AGAIN and not step.done
    step = engine.handle(value(state="IL"))  # try 3
    assert step.outcome == Outcome.DECLINED
    assert "address_incomplete:5001:3" in engine.flags


def test_a_close_street_name_alone_gets_the_full_address_ask_then_passes(engine):
    engine.start()
    engine.handle(value(name="Priya Sharma"))
    step = engine.handle(value(street="Main Street"))
    assert step.say == P.ADDRESS_ASK_FULL.format(parts="street address, state and ZIP code")
    assert not engine.flags
    step = engine.handle(value(street="123 Main Street", state="Illinois", zip="62701"))
    assert step.question_key == "5001:4"


def test_the_full_address_ask_keeps_the_parts_already_right(engine):
    engine.start()
    engine.handle(value(name="Priya Sharma"))
    step = engine.handle(value(street="123 Main Street"))
    assert step.say == P.ADDRESS_ASK_FULL.format(parts="street address, state and ZIP code")
    step = engine.handle(value(state="IL", zip="62701"))
    assert step.question_key == "5001:4"


def test_the_full_address_ask_is_asked_only_once(engine):
    engine.start()
    engine.handle(value(name="Priya Sharma"))
    engine.handle(value(zip="62701"))
    step = engine.handle(value(street="125 Main St", state="IL"))  # wrong number: try 1
    assert step.say == P.ADDRESS_REPEAT.format(parts="street address")


def test_an_address_where_nothing_fits_is_a_wrong_try_at_once(engine):
    engine.start()
    engine.handle(value(name="Priya Sharma"))
    step = engine.handle(value(street="45 N Oak Ave", state="TX", zip="75001"))
    assert step.say == P.ADDRESS_REPEAT.format(parts="street address, state and ZIP code")


def test_a_zip_code_heard_on_the_re_ask_passes(engine):
    engine.start()
    engine.handle(value(name="Priya Sharma"))
    engine.handle(value(street="123 Main Street", state="IL"))
    step = engine.handle(value(state="IL"))
    assert step.say == P.ADDRESS_ZIP_AGAIN
    step = engine.handle(value(zip="62701"))
    assert step.question_key == "5001:4"


def test_policy_can_refuse_address_updates_even_when_the_script_allows_them(raw_lead):
    from claire.domain.models import IdentityKind

    engine = CustomerEngine(
        load_lead(raw_lead),
        EngineSettings(vary_acknowledgements=False, editable_kinds=frozenset({IdentityKind.EMAIL})),
    )
    engine.start()
    engine.handle(value(name="Priya Sharma"))
    engine.handle(value(street="9 Elm Road", state="IL", zip="62701"))
    engine.handle(value(street="9 Elm Road"))  # after the free full-address ask
    engine.handle(value(street="9 Elm Road"))
    step = engine.handle(value(street="9 Elm Road"))
    assert step.done and step.outcome == Outcome.DECLINED  # no read-back, no update offer
    assert not step.edits


# ----------------------------------------------------------------- unverified details unsaid


def test_closing_leaves_out_a_name_that_was_not_verified(raw_lead):
    import asyncio

    from claire.script.finalize import finalize
    from claire.script.loader import DispositionPolicy

    class Port:
        async def save_answer(self, answer) -> None: ...

        async def verification(self, reference_id, call_id, disposition_id, call_dropped):
            return None

    engine = CustomerEngine(load_lead(raw_lead), EngineSettings(vary_acknowledgements=False))
    engine.start()
    assert engine.withheld_tags() >= {"[CUSTOMER_NAME]"}
    res = asyncio.run(
        finalize(engine.script, [], Outcome.VERIFIED, call_sid="CA1", lead_reference="L",
                 port=Port(), policy=DispositionPolicy(), withheld=engine.withheld_tags())
    )  # fmt: skip
    assert res.closing == "Thank you. Your enrollment is verified. Goodbye."
    engine.handle(value(name="Priya Sharma"))
    assert "[CUSTOMER_NAME]" not in engine.withheld_tags()
    res = asyncio.run(
        finalize(engine.script, [], Outcome.VERIFIED, call_sid="CA1", lead_reference="L",
                 port=Port(), policy=DispositionPolicy(), withheld=engine.withheld_tags())
    )  # fmt: skip
    assert res.closing.startswith("Thank you, Priya")
