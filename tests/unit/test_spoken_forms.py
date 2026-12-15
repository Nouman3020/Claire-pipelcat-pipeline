"""Bench: every identity field, as the recognizers actually write answers (live calls, 15 Dec).

Each answer goes through the same code as a live call (`identity_turn`: model fields, digits from
the transcript, Flux and Nova readings) and then the engine. A right answer must pass on the first
turn, however it is written; a wrong one must never pass. The model is "lazy" here: it copies the
transcript into the field, the worst case for the matchers.

Persona: the real script's synthetic customer Priya Sharma (tests/fixtures/validate_lead_real.json).
"""

from __future__ import annotations

import pytest

from claire.domain.models import Expect, IdentityKind, Step
from claire.runtime.customer_stage import identity_turn
from claire.script.engine import CustomerEngine, EngineSettings
from claire.script.loader import load_lead
from tests.acceptance.test_engine_real import RAW, to

FIELD = {  # field -> (stop name for `to`, identity kind, the question it asks)
    "name": ("name", IdentityKind.NAME, "15368:214975"),
    "address": ("address", IdentityKind.ADDRESS, "15368:214976"),
    "phone": ("phone", IdentityKind.PHONE, "15368:214978"),
    "email": ("email", IdentityKind.EMAIL, "15368:215006"),
    "account_number": ("account", IdentityKind.ACCOUNT_NUMBER, "15368:215007"),
}


def _answer(
    field: str, flux: str, llm: dict[str, str] | None = None, nova: str = ""
) -> tuple[Step, CustomerEngine]:
    stop, kind, key = FIELD[field]
    engine = CustomerEngine(
        load_lead(RAW),
        EngineSettings(vary_acknowledgements=False, editable_kinds=frozenset({IdentityKind.EMAIL})),
    )
    step = to(engine, stop)
    assert step.question_key == key
    fields = llm if llm is not None else {kind.value: flux}
    turn = identity_turn(kind, Expect.VALUE, fields, value=None, flux=flux, nova=nova)
    return engine.handle(turn), engine


def _passed(field: str, step: Step) -> bool:
    return step.question_key != FIELD[field][2] and not step.done


RIGHT = [
    ("name", "Priya Sharma.", None),
    ("name", "My name is Priya Sharma.", None),
    ("name", "It's Priya Sharma", None),
    ("name", "Priya, Sharma.", None),
    ("name", "Mrs. Priya Sharma", None),
    (
        "address",
        "123 Main Street, Springfield, Illinois 62701.",
        {"street": "123 Main Street", "city": "Springfield", "state": "Illinois"},
    ),
    (
        "address",
        "It's 123 Main Street, Springfield, Illinois, six two seven zero one.",
        {"street": "It's 123 Main Street", "city": "Springfield", "state": "Illinois"},
    ),
    (
        "address",
        "one two three Main Street Springfield Illinois 6 2 7 0 1",
        {"street": "one two three Main Street", "city": "Springfield", "state": "Illinois"},
    ),
    (
        "address",
        "123 Main St., Springfield, IL 62701",
        {"street": "123 Main St.", "city": "Springfield", "state": "IL"},
    ),
    (
        "address",
        "123 Main Street, Springfield, Illinois, 6 2 7, 0 1.",
        {"street": "123 Main Street", "state": "Illinois"},
    ),
    ("phone", "217-555-0123.", None),
    ("phone", "two one seven, five five five, zero one two three.", None),
    ("phone", "(217) 555-0123", None),
    ("phone", "2 1 7 5 5 5 0 1 2 3", None),
    ("phone", "two one seven five five five oh one two three", None),
    ("phone", "two one seven triple five zero one two three", None),
    ("phone", "plus one 217 555 0123", None),
    ("phone", "My number is 217 555 0123.", None),
    ("email", "priya dot sharma at gmail dot com.", None),
    ("email", "Priya.Sharma@gmail.com.", None),
    ("email", "My email is priya dot sharma at gmail dot com.", None),
    ("email", "It's priya.sharma@gmail.com", None),
    ("email", "P, R, I, Y, A, dot, S, H, A, R, M, A, at gmail dot com.", None),
    ("email", "priya dot sharma at the rate gmail dot com", None),
    ("account_number", "5632 0650 3745.", None),
    ("account_number", "five six three two zero six five zero three seven four five.", None),
    ("account_number", "56320650-3745", None),
    ("account_number", "My account number is 563206503745.", None),
    ("account_number", "It's 5632, 0650, 3745.", None),
]

WRONG = [
    ("name", "Rahul Verma.", None),
    ("name", "Priya Shaw", None),
    (
        "address",
        "125 Main Street, Springfield, Illinois 62701.",
        {"street": "125 Main Street", "city": "Springfield", "state": "Illinois"},
    ),
    (
        "address",
        "123 Main Street, Springfield, Illinois 62702.",
        {"street": "123 Main Street", "city": "Springfield", "state": "Illinois"},
    ),
    (
        "address",
        "123 Main Street, Springfield, Indiana 62701.",
        {"street": "123 Main Street", "city": "Springfield", "state": "Indiana"},
    ),
    ("phone", "217-555-0124.", None),
    ("phone", "two one seven five five five zero one two", None),
    ("email", "priya dot sharma at yahoo dot com.", None),
    ("email", "priya sharma at gmail dot com.", None),
    ("email", "My email is priya dot sharman at gmail dot com.", None),
    ("account_number", "5632 0650 3746.", None),
    ("account_number", "5632 0650 374", None),
]


@pytest.mark.parametrize(("field", "flux", "llm"), RIGHT)
def test_a_right_answer_passes_on_the_first_turn(field, flux, llm):
    step, engine = _answer(field, flux, llm)
    assert _passed(field, step), (field, step.say)
    assert not engine.flags or all(f.startswith("alternate_reading") for f in engine.flags)


@pytest.mark.parametrize(("field", "flux", "llm"), WRONG)
def test_a_wrong_answer_never_passes(field, flux, llm):
    step, _ = _answer(field, flux, llm)
    assert not _passed(field, step), (field, step.say)


def test_nova_rescues_a_value_flux_misheard():
    step, engine = _answer("phone", "217 555 012", nova="217 555 0123")
    assert _passed("phone", step)
    assert "alternate_reading:15368:214978" in engine.flags


# ------------------------------------------------------- spelling (live call 15 Dec, lead 227)


def _spell(flux: str) -> Step:
    """Wrong first name, then the spelling as the recognizer wrote it."""
    step, engine = _answer("name", "Maria Sharma.")
    assert step.expect == Expect.SPELLING
    turn = identity_turn(
        IdentityKind.NAME, Expect.SPELLING, {"spelled": flux}, value=None, flux=flux, nova=""
    )
    return engine.handle(turn)


@pytest.mark.parametrize(
    "flux",
    [
        "P R I Y A.",
        "Priya. P, R, I, Y, A.",
        "It's Priya, P-R-I-Y-A.",
        "My first name is P R I Y A",
        "P as in Peter, R, I, Y, A",
        "P R I Y A S H A R M A",
    ],
)
def test_a_right_spelling_passes_however_it_is_said(flux):
    assert _passed("name", _spell(flux))


@pytest.mark.parametrize("flux", ["P R I A", "M A R I A", "Priya. M A R I A"])
def test_a_wrong_spelling_never_passes(flux):
    assert not _passed("name", _spell(flux))
