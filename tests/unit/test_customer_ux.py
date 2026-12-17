"""Customer experience rules, end to end on the real script (client 161, fake persona Priya Sharma).

- No customer detail is said before the customer gave and confirmed it.
- Three tries for a wrong identity answer, then decline (281). Partial answers are not tries.
- Updates only for the policy's fields (default: email); a wrong address or account declines.
- Side questions get a fixed answer from the script, then the same question again.
"""

from __future__ import annotations

import asyncio

import pytest

from claire.script import phrases as P
from tests.unit.customer_call_harness import READY, CustomerCall, identity

WRONG_NAME = identity(name="Rahul Verma")
WRONG_SPELLING = identity(spelled="R A H U L V E R M A")


async def _to_name(call: CustomerCall) -> str:
    greeting = await call.turn("Hi, I'm the customer.", plan=READY)
    said = await call.turn("yes")
    assert "first and last name" in said
    return greeting


async def _to_address(call: CustomerCall) -> None:
    await _to_name(call)
    said = await call.turn("Priya Sharma", plan=identity(name="Priya Sharma"))
    assert "full address" in said


async def _declined(call: CustomerCall) -> None:
    await call.wait(lambda: call.ended)
    await asyncio.sleep(0.05)
    assert call.tpv.of("verify") == [("verify", 281, "no")]
    assert call.tpv.of("event") == [("event", "disconnected", 281)]


@pytest.mark.asyncio
async def test_greeting_never_says_the_customers_name() -> None:
    async with CustomerCall() as call:
        greeting = await _to_name(call)
        assert "Hi. This verification is being conducted by TPV360" in greeting
        assert "Priya" not in greeting


@pytest.mark.asyncio
async def test_wrong_name_three_times_declines() -> None:
    async with CustomerCall() as call:
        await _to_name(call)
        said = await call.turn("Rahul Verma", plan=WRONG_NAME)
        assert P.ASK_SPELL.format(part="full name") in said
        said = await call.turn("R A H U L V E R M A", plan=WRONG_SPELLING)
        assert P.ASK_SPELL_AGAIN.format(part="full name") in said
        assert not call.ended
        await call.turn("R A H U L V E R M A", plan=WRONG_SPELLING, ready=lambda _m: call.ended)
        await _declined(call)
        assert call.tpv.of("save") == [("save", 214974, "Yes"), ("save", 214975, "No")]


@pytest.mark.asyncio
async def test_name_right_on_the_third_try_continues() -> None:
    async with CustomerCall() as call:
        await _to_name(call)
        await call.turn("Rahul Verma", plan=WRONG_NAME)
        await call.turn("R A H U L V E R M A", plan=WRONG_SPELLING)
        said = await call.turn(
            "P R I Y A S H A R M A", plan=identity(spelled="P R I Y A S H A R M A")
        )
        assert "full address" in said
        assert not call.ended


@pytest.mark.asyncio
async def test_a_name_the_hinted_recognizer_wrote_as_the_record_is_spelled() -> None:
    """Live call 15 Dec: "Peter Parker" was written as the record's name by the recognizer
    that has the record's words as hints. Nova (no hints) heard a different first name."""
    async with CustomerCall() as call:
        await _to_name(call)
        said = await call.turn(
            "Priya Sharma", plan=identity(name="Priya Sharma"), nova="Maria Sharma"
        )
        assert P.ASK_SPELL.format(part="first name") in said
        assert "full address" not in said
        said = await call.turn("P R I Y A", plan=identity(spelled="P R I Y A"))
        assert "full address" in said


@pytest.mark.asyncio
async def test_a_spelling_said_naturally_passes() -> None:
    """Live call 15 Dec (lead 227): "Steve, S-T-E-V-E" failed twice and the call declined."""
    async with CustomerCall() as call:
        await _to_name(call)
        said = await call.turn("Maria Sharma", plan=identity(name="Maria Sharma"))
        assert P.ASK_SPELL.format(part="first name") in said
        said = await call.turn(
            "It's Priya, P-R-I-Y-A.",
            plan=identity(spelled="Priya, P-R-I-Y-A"),
            nova="Priya P R I Y A",
        )
        assert "full address" in said


@pytest.mark.asyncio
async def test_a_name_both_recognizers_heard_passes_at_once() -> None:
    async with CustomerCall() as call:
        await _to_name(call)
        said = await call.turn(
            "Priya Sharma", plan=identity(name="Priya Sharma"), nova="Pria Sharma"
        )
        assert "full address" in said


@pytest.mark.asyncio
async def test_part_of_the_address_asks_for_the_full_address_by_its_parts() -> None:
    async with CustomerCall() as call:
        await _to_address(call)
        said = await call.turn("six two seven zero one", plan=identity(zip="62701"))
        assert P.ADDRESS_ASK_FULL.format(parts="street address, state and ZIP code") in said
        said = await call.turn(
            "123 Main Street, Illinois", plan=identity(street="123 Main Street", state="Illinois")
        )
        assert "telephone number" in said


@pytest.mark.asyncio
async def test_a_street_name_without_its_number_asks_for_the_full_address() -> None:
    async with CustomerCall() as call:
        await _to_address(call)
        said = await call.turn("Main Street", plan=identity(street="Main Street"))
        assert P.ADDRESS_ASK_FULL.format(parts="street address, state and ZIP code") in said
        said = await call.turn(
            "123 Main Street, Illinois, 62701",
            plan=identity(street="123 Main Street", state="Illinois", zip="62701"),
        )
        assert "telephone number" in said


@pytest.mark.asyncio
async def test_address_with_a_spoken_zip_and_a_lead_in_passes_in_one_turn() -> None:
    """Live call 2026-12-15: a ZIP said as words with a full stop was lost and asked again.
    The model drops digits, so the ZIP must come from the transcript however it is said."""
    async with CustomerCall() as call:
        await _to_address(call)
        said = await call.turn(
            "It's 123 Main Street, Springfield, Illinois, six two seven, oh one.",
            plan=identity(street="It's 123 Main Street", city="Springfield", state="Illinois"),
        )
        assert "telephone number" in said
        assert P.ADDRESS_ASK_MISSING.format(parts="ZIP code") not in said


@pytest.mark.asyncio
async def test_a_zip_code_not_heard_is_asked_again_digit_by_digit() -> None:
    async with CustomerCall() as call:
        await _to_address(call)
        said = await call.turn(
            "123 Main Street, Illinois",
            plan=identity(street="123 Main Street", state="Illinois"),
        )
        assert P.ADDRESS_ASK_FULL.format(parts="street address, state and ZIP code") in said
        said = await call.turn("it's in Illinois", plan=identity(state="Illinois"))
        assert P.ADDRESS_ZIP_AGAIN in said
        said = await call.turn("six two seven zero one.", plan=identity())
        assert "telephone number" in said


@pytest.mark.asyncio
async def test_wrong_address_three_times_declines_without_offering_an_update() -> None:
    async with CustomerCall() as call:
        await _to_address(call)
        said = await call.turn(
            "9 Elm Road, Springfield, Illinois 62701",
            plan=identity(street="9 Elm Road", city="Springfield", state="Illinois", zip="62701"),
        )
        # city, state and ZIP fit: one free ask
        assert P.ADDRESS_ASK_FULL.format(parts="street address, state and ZIP code") in said
        said = await call.turn("9 Elm Road", plan=identity(street="9 Elm Road"))
        assert P.ADDRESS_REPEAT.format(parts="street address") in said
        said = await call.turn("9 Elm Road", plan=identity(street="9 Elm Road"))
        assert P.ADDRESS_REPEAT_SLOW.format(parts="street address") in said
        said = await call.turn(
            "9 Elm Road", plan=identity(street="9 Elm Road"), ready=lambda _m: call.ended
        )
        assert "Just to confirm" not in said and "permission" not in said
        await _declined(call)
        assert call.tpv.of("edit") == []


@pytest.mark.asyncio
async def test_side_question_gets_a_script_answer_then_the_question_again() -> None:
    async with CustomerCall() as call:
        await _to_name(call)
        said = await call.turn(
            "what's the rate on this?", plan=("answer_question", {"topic": "rate"})
        )
        assert "Your rate is 22.2 cents per kilowatt hour. It is a variable rate." in said
        assert said.endswith("Please state your first and last name.")
        said = await call.turn("how are you?", plan=("answer_question", {"topic": "small_talk"}))
        assert said.startswith("I'm doing well, thank you for asking.")
        said = await call.turn("Priya Sharma", plan=identity(name="Priya Sharma"))
        assert "full address" in said  # back on the script


@pytest.mark.asyncio
async def test_unknown_side_question_is_not_answered_from_imagination() -> None:
    async with CustomerCall() as call:
        await _to_name(call)
        said = await call.turn(
            "can you lower my bill?", plan=("answer_question", {"topic": "other"})
        )
        assert said.startswith("I'm sorry, I can't help with that on this call")
        assert "Indra Energy customer support can, at 9 4 0 0 4 3 1 1 2 6" in said
        said = await call.turn(
            "can you repeat that?", plan=("answer_question", {"topic": "repeat"})
        )
        assert said == "Please state your first and last name."


@pytest.mark.asyncio
async def test_after_three_side_questions_claire_steers_back() -> None:
    async with CustomerCall() as call:
        await _to_name(call)
        for _ in range(3):
            await call.turn("who are you?", plan=("answer_question", {"topic": "who"}))
        said = await call.turn("who are you?", plan=("answer_question", {"topic": "who"}))
        assert said.startswith(P.BACK_TO_SCRIPT)
