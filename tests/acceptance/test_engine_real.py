"""Spec: the engine and finalize on a REAL newdev validate-lead script (client 161, 17 questions).

tests/fixtures/validate_lead_real.json is a captured response with personal data replaced by a
consistent fake persona (Priya Sharma, 123 Main Street, Springfield, Illinois 62701,
priya.sharma@gmail.com, 1-217-555-0123, account 56320650-374-5). Shape and wording are real.

Order: 214973 statement | 214974 continue? (0/0) | 214975 name (open 0/0)
  | 214976 address (open, editable 1/0, field 2027) | 214978 phone (open 0/0)
  | 214977 account holder? (0/0) | 215006 email (open, editable 1/0, field 2026)
  | 215007 account number (open, editable 1/0, field 2028) | 214979 confirm account number (0/0)
  | 214980..214990 consents (all 0/0 except 214988 incentive 0/1)
"""

import asyncio
import json
from pathlib import Path

import pytest

from claire.domain.models import EditTagRequest, Expect, IdentityKind, Intent, Outcome, Turn
from claire.script import phrases as P
from claire.script.engine import CustomerEngine, EngineSettings
from claire.script.finalize import FinalStatus, finalize
from claire.script.loader import DispositionPolicy, load_lead
from claire.speech import say_email

RAW = json.loads((Path(__file__).parents[1] / "fixtures" / "validate_lead_real.json").read_text())
LEAD = 15368

YES = Turn(intent=Intent.YES, quote="yes")
NO = Turn(intent=Intent.NO, quote="no")

NAME_Q = "Please state your first and last name."
ADDR_Q = "Please state the full address where you wish to enroll your electricity supply service."
PHONE_Q = "Please state your complete telephone number."
HOLDER_Q = "Are you the account holder for the MD Indra energy account?"
EMAIL_Q = "Please state your email address."
ACCOUNT_Q = "Please state your account number."


def value(**fields) -> Turn:
    return Turn(intent=Intent.VALUE, fields=fields, quote=" ".join(fields.values()))


GOOD = {
    "name": value(name="Priya Sharma"),
    "address": value(street="123 Main Street", state="Illinois", zip="62701"),
    "phone": value(phone="two one seven five five five zero one two three"),
    "email": value(email="priya dot sharma at gmail dot com"),
    "account": value(account_number="five six three two zero six five zero three seven four five"),
}


@pytest.fixture
def engine():
    return CustomerEngine(load_lead(RAW), EngineSettings(vary_acknowledgements=False))


def answers(engine):
    return [(a.question_id, a.answer) for a in engine.staged]


def to(engine, stop: str):
    """Answer correctly up to (not including) the question named by stop."""
    engine.start()
    order = ["continue", "name", "address", "phone", "holder", "email", "account", "confirm"]
    step = None
    for k in order:
        if k == stop:
            return step
        step = engine.handle(GOOD.get(k, YES))
    return step


# ----------------------------------------------------------------- loading


def test_identity_questions_and_editable_fields_are_detected():
    s = load_lead(RAW)
    by_id = {q.question_id: q for q in s.questions}
    assert len(s.questions) == 17
    expected = {
        214975: (IdentityKind.NAME, "[ACCOUNT HOLDER FULL NAME]"),
        214976: (IdentityKind.ADDRESS, "[SERVICE AND BILLING ADDRESS]"),
        214978: (IdentityKind.PHONE, "[PHONE NUMBER]"),
        215006: (IdentityKind.EMAIL, "[EMAIL]"),
        215007: (IdentityKind.ACCOUNT_NUMBER, "[ACCOUNT NUMBER]"),
    }
    for qid, ident in expected.items():
        assert (by_id[qid].identity, by_id[qid].identity_tag) == ident
    assert by_id[214979].identity is None  # yes/no confirmation, not a capture
    assert [f.field_id for f in by_id[214976].editable_fields] == [2027]
    assert set(by_id[214976].editable_fields[0].metas) >= {
        "service_address_1",
        "service_city",
        "service_state",
        "service_zipcode",
    }


# ----------------------------------------------------------------- happy path


def test_full_call_verifies_and_never_speaks_a_hint(engine):
    step = engine.start()
    # The customer's name is not said before they have given and confirmed it.
    assert step.say.startswith("Hi. This verification is being conducted by TPV360")
    assert "Priya" not in step.say
    said = []
    for k in ["continue", "name", "address", "phone", "holder", "email", "account"]:
        said.append(step.say)
        step = engine.handle(GOOD.get(k, YES))
    while not step.done:
        said.append(step.say)
        step = engine.handle(YES)
    assert step.outcome == Outcome.VERIFIED
    assert len(engine.staged) == 16  # every question but the opening statement
    assert all(a.answer == "Yes" for a in engine.staged)
    assert {a.parent_lead_id for a in engine.staged} == {RAW["parentLeadId"]}
    for text in said + [a.question for a in engine.staged]:
        assert "([" not in text and "[" not in text  # no hint, no unrendered tag


def test_saved_question_text_is_the_rendered_spoken_text(engine):
    to(engine, "none")
    saved = {a.question_id: a.question for a in engine.staged}
    assert saved[214975] == NAME_Q
    assert saved[214977] == HOLDER_Q


def test_account_number_is_read_digit_by_digit_in_the_confirmation(engine):
    step = to(engine, "confirm")
    assert step.say.endswith("is 5 6 3 2 0 6 5 0, 3 7 4, 5.")


# ----------------------------------------------------------------- identity checks


def test_name_extension_is_not_a_match(engine):
    to(engine, "name")
    step = engine.handle(value(name="Priyanka Sharma"))
    assert step.say == P.ASK_SPELL.format(part="first name")


def test_phone_mismatch_on_stop_question_declines_after_three_tries(engine):
    to(engine, "phone")
    step = engine.handle(value(phone="217 555 0999"))
    assert step.say == P.REPEAT_VALUE.format(label="phone number")
    step = engine.handle(value(phone="217 555 0999"))
    assert step.say == P.REPEAT_VALUE_SLOW.format(label="phone number")
    step = engine.handle(value(phone="217 555 0999"))
    assert step.done and step.outcome == Outcome.DECLINED
    assert answers(engine)[-1] == (214978, "No")


def test_account_number_with_dashes_and_spoken_digits_matches(engine):
    step = to(engine, "confirm")
    assert answers(engine)[-1] == (215007, "Yes")
    assert step.question_key == f"{LEAD}:214979"


# ----------------------------------------------------------------- edits (1/0 open-ended)


def test_moved_address_is_read_back_and_edited_field_by_field(engine):
    to(engine, "address")
    step = engine.handle(value(street="45 Oak Avenue", state="IL", zip="62704"))
    # the state fits: one free ask for the full address
    assert step.say == P.ADDRESS_ASK_FULL.format(parts="street address, state and ZIP code")
    step = engine.handle(value(street="45 Oak Avenue", zip="62704"))
    assert step.say == P.ADDRESS_REPEAT.format(parts="street address and ZIP code")
    step = engine.handle(value(street="45 Oak Avenue", zip="62704"))
    assert step.say == P.ADDRESS_REPEAT_SLOW.format(parts="street address and ZIP code")
    step = engine.handle(value(street="45 Oak Avenue", zip="62704"))
    assert step.say == P.READBACK.format(value="45 Oak Avenue, Springfield, Illinois 6 2 7 0 4")
    assert "address_mismatch:15368:214976" in step.flags
    step = engine.handle(YES)
    assert step.say.startswith("Do I have your permission to update your address")
    step = engine.handle(YES)
    assert step.say == P.HOLD_EDIT and step.expect == Expect.NONE
    assert step.edits == [
        EditTagRequest(
            lead_id=LEAD, field_id=2027, meta_key="service_address_1", value="45 Oak Avenue"
        ),
        EditTagRequest(lead_id=LEAD, field_id=2027, meta_key="service_zipcode", value="62704"),
    ]  # fmt: skip  -- state "IL" == "Illinois": no edit, and record formatting is kept
    step = engine.on_edit_result(True)
    assert step.say == P.join(P.UPDATED, PHONE_Q)
    assert answers(engine)[-1] == (214976, "Yes")
    parts = engine.script.enrollment[LEAD]["[SERVICE AND BILLING ADDRESS]"].parts
    assert parts["service_address_1"] == "45 Oak Avenue" and parts["service_zipcode"] == "62704"


def test_new_state_is_written_in_the_records_format(engine):
    to(engine, "address")
    engine.handle(value(street="123 Main Street", state="WI", zip="62701"))
    engine.handle(value(state="Wisconsin"))  # after the free full-address ask
    engine.handle(value(state="Wisconsin"))
    step = engine.handle(value(state="Wisconsin"))
    engine.handle(YES)
    step = engine.handle(YES)
    assert step.edits == [
        EditTagRequest(lead_id=LEAD, field_id=2027, meta_key="service_state", value="Wisconsin")
    ]


def test_address_edit_failure_ends_incomplete_without_changing_the_record(engine):
    to(engine, "address")
    engine.handle(value(street="45 Oak Avenue", state="IL", zip="62701"))
    engine.handle(value(street="45 Oak Avenue"))  # after the free full-address ask
    engine.handle(value(street="45 Oak Avenue"))
    engine.handle(value(street="45 Oak Avenue"))
    engine.handle(YES)
    engine.handle(YES)
    step = engine.on_edit_result(False)
    assert step.done and step.outcome == Outcome.INCOMPLETE
    parts = engine.script.enrollment[LEAD]["[SERVICE AND BILLING ADDRESS]"].parts
    assert parts["service_address_1"] == "123 Main Street"


def test_different_email_is_spelled_then_edited_with_label_meta_key(engine):
    to(engine, "email")
    step = engine.handle(value(email="priya at yahoo dot com"))
    assert step.say == P.ASK_SPELL.format(part="email address")
    step = engine.handle(value(spelled="p r i y a at y a h o o dot com"))
    assert step.say == P.READBACK.format(value=say_email("priya@yahoo.com"))
    engine.handle(YES)
    step = engine.handle(YES)
    assert step.edits == [
        EditTagRequest(lead_id=LEAD, field_id=2026, meta_key="email", value="priya@yahoo.com")
    ]
    step = engine.on_edit_result(True)
    assert step.say == P.join(P.UPDATED, ACCOUNT_Q)
    assert engine.script.enrollment[LEAD]["[EMAIL]"].value == "priya@yahoo.com"


def test_refusing_the_email_update_on_a_stop_question_declines(engine):
    to(engine, "email")
    engine.handle(value(email="priya at yahoo dot com"))
    engine.handle(value(spelled="p r i y a at y a h o o dot com"))
    engine.handle(YES)
    step = engine.handle(NO)  # no permission; question is 1/0 -> decline
    assert step.done and step.outcome == Outcome.DECLINED
    assert answers(engine)[-1] == (215006, "No")


def test_wrong_account_number_is_reasked_then_read_back_for_correction(engine):
    to(engine, "account")
    step = engine.handle(value(account_number="1 2 3 4 5 6 7 8"))
    assert step.say == P.REPEAT_VALUE.format(label="account number")
    step = engine.handle(value(account_number="1 2 3 4 5 6 7 8"))
    assert step.say == P.REPEAT_VALUE_SLOW.format(label="account number")
    step = engine.handle(value(account_number="1 2 3 4 5 6 7 8"))
    assert step.say.startswith("Just to confirm, that's 1")
    engine.handle(YES)
    step = engine.handle(YES)
    assert step.edits == [
        EditTagRequest(lead_id=LEAD, field_id=2028, meta_key="account_number", value="12345678")
    ]


def test_incentive_question_continues_on_negative(engine):
    step = to(engine, "none")
    while step.question_key != f"{LEAD}:214988":
        step = engine.handle(YES)
    step = engine.handle(NO)
    assert step.question_key == f"{LEAD}:214989" and not step.done
    assert answers(engine)[-1] == (214988, "No")


def test_do_not_wish_to_continue_declines_immediately(engine):
    engine.start()
    step = engine.handle(NO)
    assert step.done and step.outcome == Outcome.DECLINED
    assert answers(engine) == [(214974, "No")]


# ----------------------------------------------------------------- finalize


class Port:
    def __init__(self):
        self.calls = []

    async def save_answer(self, answer) -> None:
        self.calls.append(("save", answer.question_id))

    async def verification(self, reference_id, call_id, disposition_id, call_dropped) -> None:
        self.calls.append(("verify", disposition_id, call_dropped))


def test_finalize_real_verified_closing_is_ready_for_speech(engine):
    to(engine, "none")
    while not engine.finished:
        engine.handle(YES)
    port = Port()
    res = asyncio.run(
        finalize(
            engine.script,
            engine.staged,
            engine.outcome,
            call_sid="CA1",
            lead_reference="1010000000222",
            port=port,
            policy=DispositionPolicy(),
        )
    )
    assert res.status == FinalStatus.FINALIZED and res.disposition_id == 279
    assert port.calls[-1] == ("verify", 279, "no")
    assert len(port.calls) == 17
    assert "verification code is W 0 0 0 0 0 0 0 0 2 2 1 7." in res.closing
    assert "call customer care at 1 8 0 0 6 7 5 8 8 7 7." in res.closing


def test_finalize_real_decline_uses_customer_disposition_never_agent():
    script = load_lead(RAW)
    port = Port()
    policy = DispositionPolicy(approved=True, descriptions={"decline": "Declined by customer"})
    res = asyncio.run(
        finalize(script, [], Outcome.DECLINED, call_sid="CA1", lead_reference="L",
                 port=port, policy=policy)
    )  # fmt: skip
    assert res.disposition_id == 281
    agent = DispositionPolicy(approved=True, descriptions={"decline": "Lead declined by Agent"})
    res = asyncio.run(
        finalize(script, [], Outcome.DECLINED, call_sid="CA1", lead_reference="L",
                 port=Port(), policy=agent)
    )  # fmt: skip
    assert res.status != FinalStatus.FINALIZED and res.disposition_id is None


# ----------------------------------------------------------------- update policy (email only)


@pytest.fixture
def email_only():
    return CustomerEngine(
        load_lead(RAW),
        EngineSettings(vary_acknowledgements=False, editable_kinds=frozenset({IdentityKind.EMAIL})),
    )


def test_email_only_policy_still_updates_a_new_email(email_only):
    to(email_only, "email")
    email_only.handle(value(email="priya at yahoo dot com"))
    email_only.handle(value(spelled="p r i y a at y a h o o dot com"))
    email_only.handle(YES)
    step = email_only.handle(YES)
    assert step.edits == [
        EditTagRequest(lead_id=LEAD, field_id=2026, meta_key="email", value="priya@yahoo.com")
    ]


def test_email_only_policy_declines_a_wrong_account_number_after_three_tries(email_only):
    to(email_only, "account")
    for _ in range(2):
        step = email_only.handle(value(account_number="1 2 3 4 5 6 7 8"))
        assert not step.done
    step = email_only.handle(value(account_number="1 2 3 4 5 6 7 8"))
    assert step.done and step.outcome == Outcome.DECLINED
    assert not step.edits
    assert answers(email_only)[-1] == (215007, "No")


def test_account_number_is_read_back_only_after_it_was_verified(engine):
    step = to(engine, "confirm")
    assert "5 6 3 2 0 6 5 0" in step.say  # verified on this call: may be said
    assert "[ACCOUNT NUMBER]" not in engine.withheld_tags()
    assert "[ACCOUNT HOLDER FULL NAME -> FIRST NAME]" not in engine.withheld_tags()


# ------------------------------------------- email: right first time, never a loop (15 Dec)

MISHEARD = value(spelled="p r i y a dot s h a r n a at gmail dot com")  # n for m
RIGHT = value(spelled="p r i y a dot s h a r m a at gmail dot com.")


def test_the_record_email_with_a_sentence_full_stop_passes_first_time(engine):
    to(engine, "email")
    step = engine.handle(value(email="Priya dot Sharma at Gmail dot com."))
    assert step.say == P.join(P.ACK, ACCOUNT_Q)


def test_the_record_email_spelled_again_at_the_read_back_passes(engine):
    to(engine, "email")
    engine.handle(value(email="priya at yahoo dot com"))
    step = engine.handle(MISHEARD)
    assert step.say == P.READBACK.format(value=say_email("priya.sharna@gmail.com"))
    step = engine.handle(RIGHT)  # the caller spells it again instead of yes / no
    assert step.say == P.join(P.ACK, ACCOUNT_Q)
    assert answers(engine)[-1] == (215006, "Yes")


def test_no_at_the_email_read_back_asks_to_spell_it_again(engine):
    to(engine, "email")
    engine.handle(value(email="priya at yahoo dot com"))
    engine.handle(MISHEARD)
    step = engine.handle(NO)
    assert step.say == P.ASK_SPELL_AGAIN.format(part="email address")
    assert step.expect == Expect.SPELLING
    step = engine.handle(RIGHT)
    assert step.say == P.join(P.ACK, ACCOUNT_Q)


def test_the_email_has_three_tries_in_all_then_declines(engine):
    """Said wrong (1), spelled and read back (2), spelled and read back (3): no more loops."""
    to(engine, "email")
    engine.handle(value(email="priya at yahoo dot com"))  # try 1
    engine.handle(MISHEARD)  # try 2: read back
    engine.handle(NO)
    step = engine.handle(MISHEARD)  # try 3: read back
    assert step.say.startswith("Just to confirm")
    step = engine.handle(NO)
    assert step.done and step.outcome == Outcome.DECLINED
    assert answers(engine)[-1] == (215006, "No")


def test_a_new_email_on_the_last_try_can_still_be_updated(engine):
    to(engine, "email")
    engine.handle(value(email="priya at yahoo dot com"))
    engine.handle(MISHEARD)
    engine.handle(NO)
    engine.handle(value(spelled="p r i y a at y a h o o dot com"))
    step = engine.handle(YES)
    assert step.say == P.PERMISSION.format(label="email", value=say_email("priya@yahoo.com"))


def test_a_correction_given_with_no_at_the_read_back_is_checked_as_a_spelling(engine):
    to(engine, "email")
    engine.handle(value(email="priya at yahoo dot com"))
    engine.handle(MISHEARD)
    step = engine.handle(
        Turn(intent=Intent.NO, value="p r i y a dot s h a r m a at gmail dot com", quote="no")
    )
    assert step.say == P.join(P.ACK, ACCOUNT_Q)


# ------------------------- the full name as shown is the record (live call 15 Dec, lead 227)


def _renamed(first_part: str, last_part: str, full: str) -> dict:
    """A lead edited in the TPV backend: the full name changed, the first/last fields not."""
    raw = json.loads(json.dumps(RAW))
    tag = raw["tags"]["15368"]["enrollment_tags"]["[ACCOUNT HOLDER FULL NAME]"]
    tag["value"] = full
    tag["field_details"][0]["meta_value"] = first_part
    tag["field_details"][1]["meta_value"] = last_part
    return raw


def test_the_full_name_as_shown_is_what_the_caller_must_say():
    engine = CustomerEngine(
        load_lead(_renamed("Priya", "Sharma", "Maria Lopez")),
        EngineSettings(vary_acknowledgements=False),
    )
    to(engine, "name")
    step = engine.handle(value(name="Maria Lopez"))
    assert step.say == P.join(P.ACK, ADDR_Q)
    assert "record_name_parts_differ:15368:214975" in engine.flags


def test_the_stale_first_and_last_fields_do_not_pass():
    engine = CustomerEngine(
        load_lead(_renamed("Priya", "Sharma", "Maria Lopez")),
        EngineSettings(vary_acknowledgements=False),
    )
    to(engine, "name")
    step = engine.handle(value(name="Priya Sharma"))
    assert step.say == P.ASK_SPELL.format(part="full name")
    step = engine.handle(value(spelled="M A R I A L O P E Z"))
    assert step.say == P.join(P.ACK, ADDR_Q)


def test_matching_full_name_and_fields_raise_no_flag(engine):
    to(engine, "name")
    engine.handle(value(name="Priya Sharma"))
    assert not any(f.startswith("record_name_parts_differ") for f in engine.flags)
