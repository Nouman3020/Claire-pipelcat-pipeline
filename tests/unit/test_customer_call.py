"""Phase 6 end to end: the real script (client 161) through the real pipeline objects.

Persona in tests/fixtures/validate_lead_real.json (fake): Priya Sharma, 123 Main Street,
Springfield, Illinois 62701, 1-217-555-0123, priya.sharma@gmail.com, account 56320650-374-5.
"""

from __future__ import annotations

import asyncio

import pytest

from claire.script import phrases as P
from claire.tpv.ack import TPVUncertain
from tests.unit.customer_call_harness import READY, CustomerCall, customer_settings, identity

QUESTION_ORDER = [
    214974,
    214975,
    214976,
    214978,
    214977,
    215006,
    215007,
    214979,
    214980,
    214981,
    214982,
    214985,
    214986,
    214988,
    214989,
    214990,
]
CONSENTS = 9  # 214979 .. 214990, all yes/no


async def _to_email(call: CustomerCall) -> None:
    said = await call.turn("Hi, I'm the customer.", plan=READY)
    assert "This verification is being conducted by TPV360" in said
    await call.turn("yes")
    await call.turn("my name is Priya Sharma", plan=identity(name="Priya Sharma"))
    await call.turn(
        "123 Main Street, Springfield, Illinois 62701",
        plan=identity(street="123 Main Street", city="Springfield", state="Illinois", zip="62701"),
    )
    # The model retypes the phone wrong; code must use the transcript.
    await call.turn(
        "two one seven five five five zero one two three", plan=identity(phone="2175550000")
    )
    said = await call.turn("yes")
    assert "email address" in said


async def _to_account(call: CustomerCall) -> None:
    await _to_email(call)
    said = await call.turn(
        "priya dot sharma at gmail dot com", plan=identity(email="priya.sharma@gmail.com")
    )
    assert "account number" in said


async def _consents(call: CustomerCall) -> str:
    said = ""
    for _ in range(CONSENTS):
        said = await call.turn("yes")
    return said


@pytest.mark.asyncio
async def test_happy_path_saves_in_order_verifies_once_and_disconnects_once() -> None:
    async with CustomerCall() as call:
        await _to_account(call)
        await call.turn(
            "five six three two zero six five zero three seven four five",
            plan=identity(account_number="5632065374"),
        )
        closing = await _consents(call)
        await call.wait(lambda: call.ended)
        await asyncio.sleep(0.05)
        tpv = call.tpv
        assert [item[1] for item in tpv.of("save")] == QUESTION_ORDER
        assert all(item[2] == "Yes" for item in tpv.of("save"))
        assert tpv.of("verify") == [("verify", 279, "no")]
        assert tpv.of("event") == [("event", "disconnected", 279)]
        assert tpv.log.index(("verify", 279, "no")) == len(QUESTION_ORDER)
        assert "verification code is W 0 0 0 0 0 0 0 0 2 2 1 7" in closing
        assert call.calls.ended is not None
        assert call.calls.state.disposition_id == 279
        # Only the handover and the five value turns ran the LLM.
        assert call.llm.runs == 6


@pytest.mark.asyncio
async def test_a_clear_yes_runs_no_llm() -> None:
    async with CustomerCall() as call:
        await call.turn("Hi, I'm the customer.", plan=READY)
        runs = call.llm.runs
        said = await call.turn("yeah")
        assert "first and last name" in said
        assert call.llm.runs == runs


@pytest.mark.asyncio
async def test_account_number_flux_drops_a_digit_and_nova_is_right() -> None:
    async with CustomerCall() as call:
        await _to_account(call)
        said = await call.turn(
            "five six three two zero six five three seven four five",  # Flux lost a zero
            plan=identity(account_number="5632065374"),
            nova="56320650 374 5",
        )
        assert P.REPEAT_VALUE.format(label="account number") not in said
        assert "Please confirm that the MD Indra energy you wish to enroll is" in said
        assert ("edit",) not in [item[:1] for item in call.tpv.log]


@pytest.mark.asyncio
async def test_email_correction_edits_after_permission_then_continues() -> None:
    async with CustomerCall() as call:
        await _to_email(call)
        said = await call.turn("priya at yahoo dot com", plan=identity(email="priya@yahoo.com"))
        assert said.endswith(P.ASK_SPELL.format(part="email address"))
        said = await call.turn(
            "p r i y a at y a h o o dot com",
            plan=identity(spelled="p r i y a at y a h o o dot com"),
        )
        assert said.startswith("Just to confirm")
        said = await call.turn("yes")
        assert "permission" in said
        assert call.tpv.of("edit") == []
        said = await call.turn("yes")
        assert call.tpv.of("edit") == [("edit", 2026, "email", "priya@yahoo.com")]
        assert P.UPDATED in said and "account number" in said
        assert not call.ended


@pytest.mark.asyncio
async def test_customer_decline_uses_281_never_263() -> None:
    async with CustomerCall() as call:
        await call.turn("Hi, I'm the customer.", plan=READY)
        await call.turn("no")
        await call.wait(lambda: call.ended)
        await asyncio.sleep(0.05)
        tpv = call.tpv
        assert tpv.of("save") == [("save", 214974, "No")]
        assert tpv.of("verify") == [("verify", 281, "no")]
        assert tpv.of("event") == [("event", "disconnected", 281)]
        assert 263 not in [item[1] for item in tpv.of("verify")]


@pytest.mark.asyncio
async def test_hang_up_mid_script_sends_one_disconnected_and_no_writes() -> None:
    from claire.runtime.call import media_closed

    async with CustomerCall() as call:
        await call.turn("Hi, I'm the customer.", plan=READY)
        await call.turn("yes")
        await media_closed(call.flow)
        await media_closed(call.flow)  # Twilio can report the end twice
        tpv = call.tpv
        # The hang-up disposition is not approved yet (OPEN_ITEMS #3): nothing is written.
        assert tpv.of("save") == []
        assert tpv.of("verify") == []
        assert tpv.of("event") == [("event", "disconnected", None)]
        assert "disposition_unresolved" in call.calls.state.flags
        assert call.calls.state.outcome is not None
        assert call.calls.state.outcome.value == "incomplete"


@pytest.mark.asyncio
async def test_hang_up_during_finalize_writes_once() -> None:
    from claire.runtime.call import media_closed

    async with CustomerCall() as call:
        await _to_account(call)
        await call.turn(
            "five six three two zero six five zero three seven four five",
            plan=identity(account_number="5632065374"),
        )
        for _ in range(CONSENTS - 1):
            await call.turn("yes")
        call.tpv.verification_gate = asyncio.Event()
        await call.turn("yes", ready=lambda _mark: call.tpv.verification_started.is_set())
        hangup = asyncio.create_task(media_closed(call.flow))
        await asyncio.sleep(0.1)
        assert not hangup.done()  # the hang-up waits for the running close
        call.tpv.verification_gate.set()
        await asyncio.wait_for(hangup, 2)
        tpv = call.tpv
        assert len(tpv.of("save")) == len(QUESTION_ORDER)
        assert tpv.of("verify") == [("verify", 279, "no")]
        assert tpv.of("event") == [("event", "disconnected", 279)]


@pytest.mark.asyncio
async def test_edit_tag_failure_ends_politely_and_writes_nothing() -> None:
    async with CustomerCall() as call:
        await _to_email(call)
        call.tpv.edit_error = TPVUncertain("edit-tag timed out")
        await call.turn("priya at yahoo dot com", plan=identity(email="priya@yahoo.com"))
        await call.turn(
            "p r i y a at y a h o o dot com",
            plan=identity(spelled="p r i y a at y a h o o dot com"),
        )
        await call.turn("yes")
        said = await call.turn("yes", ready=lambda _mark: call.ended)
        await asyncio.sleep(0.05)
        tpv = call.tpv
        assert len(tpv.of("edit")) == 1  # never resent
        assert P.EDIT_FAILED in said
        assert tpv.of("save") == []
        assert tpv.of("verify") == []
        assert tpv.of("event") == [("event", "disconnected", None)]
        assert any(flag.startswith("edit_failed") for flag in call.calls.state.flags)


@pytest.mark.asyncio
async def test_edit_tag_unexpected_error_fails_closed() -> None:
    async with CustomerCall() as call:
        await _to_email(call)
        call.tpv.edit_error = RuntimeError("socket closed")
        await call.turn("priya at yahoo dot com", plan=identity(email="priya@yahoo.com"))
        await call.turn(
            "p r i y a at y a h o o dot com",
            plan=identity(spelled="p r i y a at y a h o o dot com"),
        )
        await call.turn("yes")
        said = await call.turn("yes", ready=lambda _mark: call.ended)
        assert P.EDIT_FAILED in said
        assert len(call.tpv.of("edit")) == 1
        assert call.tpv.of("event") == [("event", "disconnected", None)]


@pytest.mark.asyncio
async def test_hold_on_without_a_hold_phrase_repeats_the_question() -> None:
    async with CustomerCall() as call:
        await call.turn("Hi, I'm the customer.", plan=READY)
        await call.turn("yes")
        said = await call.turn("what do you mean", plan=("hold_on", {}), allow_repeat=True)
        assert P.TAKE_YOUR_TIME not in said
        assert "first and last name" in said
        assert call.flow.state.get("holding") is not True


@pytest.mark.asyncio
async def test_hold_timeout_says_goodbye_and_closes_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from claire.script.phrases import GENERIC_GOODBYE

    monkeypatch.setattr("claire.runtime.customer_stage.HOLD_SILENCE_SECONDS", 0.05)
    async with CustomerCall(customer_settings(idle_seconds=0.05)) as call:
        await call.turn("Hi, I'm the customer.", plan=READY)
        said = await call.turn("hold on a second", plan=("hold_on", {}))
        # The 0.05 s idle prompt may land in the same captured turn, after this line.
        assert said.startswith(P.TAKE_YOUR_TIME)
        await call.wait(lambda: call.ended, limit=3)
        assert GENERIC_GOODBYE in call.sink.spoken[-1]
        assert call.tpv.of("save") == []
        assert call.tpv.of("event") == [("event", "disconnected", None)]
        assert "idle_timeout" in call.calls.state.flags


@pytest.mark.asyncio
async def test_caller_asks_to_stop_ends_incomplete_without_writes() -> None:
    from claire.script.phrases import GENERIC_GOODBYE

    async with CustomerCall() as call:
        await call.turn("Hi, I'm the customer.", plan=READY)
        await call.turn("yes")
        said = await call.turn(
            "I want to speak to a real person",
            plan=("end_call_request", {"reason": "asked_for_human"}),
            ready=lambda _mark: call.ended,
        )
        assert GENERIC_GOODBYE in said
        assert call.tpv.of("save") == []
        assert call.tpv.of("verify") == []
        assert call.tpv.of("event") == [("event", "disconnected", None)]
        assert "end_call:asked_for_human" in call.calls.state.flags


@pytest.mark.asyncio
async def test_email_with_a_full_stop_and_a_lead_in_passes_in_one_turn() -> None:
    """Live call 15 Dec: the recognizer's sentence full stop failed a correct email."""
    async with CustomerCall() as call:
        await _to_email(call)
        said = await call.turn(
            "My email is priya dot sharma at gmail dot com.",
            plan=identity(email="My email is priya dot sharma at gmail dot com."),
        )
        assert "account number" in said
        assert P.ASK_SPELL.format(part="email address") not in said


@pytest.mark.asyncio
async def test_no_at_the_email_read_back_asks_to_spell_again_never_for_the_correct_email() -> None:
    async with CustomerCall() as call:
        await _to_email(call)
        said = await call.turn("priya at yahoo dot com", plan=identity(email="priya@yahoo.com"))
        assert P.ASK_SPELL.format(part="email address") in said
        said = await call.turn(
            "p r i y a dot s h a r n a at gmail dot com",
            plan=identity(spelled="p r i y a dot s h a r n a at gmail dot com"),
        )
        assert said.startswith("Just to confirm") and "at gmail dot com" in said
        said = await call.turn("no")
        assert P.ASK_SPELL_AGAIN.format(part="email address") in said
        assert "What is the correct" not in said
        said = await call.turn(
            "P, R, I, Y, A, dot, S, H, A, R, M, A, at gmail dot com.",
            plan=identity(spelled="P R I Y A . S H A R M A @ gmail.com"),
        )
        assert "account number" in said
        assert call.tpv.of("edit") == []
