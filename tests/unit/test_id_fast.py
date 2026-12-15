"""ID turns skip the LLM. Holds and questions do not."""

from __future__ import annotations

import pytest
from pipecat.flows.types import NO_RESPONSE
from pipecat.frames.frames import TranscriptionFrame
from pipecat.processors.frame_processor import FrameDirection

from claire.runtime.id_fast import id_token_share, should_take_fast_path
from claire.runtime.pipeline import FastPathGate, IdFastPath
from claire.runtime.rep_stage import HOLD_LINE, REPEAT_FALLBACK, clarify, hold_on
from tests.unit.test_rep_stage import (
    ASK_CLIENT,
    FakeTPV,
    _flow,
    _lead_body,
    _queued_text,
    _release_lead,
)


def test_fast_path_examples() -> None:
    assert not should_take_fast_path("give me one second")
    assert not should_take_fast_path("who is this")
    assert should_take_fast_path("it's one six one")
    assert should_take_fast_path("my agent ID is A one three zero nine")
    assert id_token_share("A as in apple 1309") >= 0.6
    assert not should_take_fast_path("the client id is 161")


async def _drive(fm: object, text: str) -> list[object]:
    """Push the transcript, then drop the LLM frame and wait for the fast-path task."""
    from pipecat.frames.frames import LLMContextFrame
    from pipecat.processors.aggregators.llm_context import LLMContext

    path = IdFastPath(lambda: fm)
    gate = FastPathGate(lambda: fm)
    pushed: list[object] = []

    async def push(frame: object, direction: FrameDirection) -> None:
        del direction
        pushed.append(frame)

    path.push_frame = push  # type: ignore[method-assign]
    gate.push_frame = push  # type: ignore[method-assign]
    frame = TranscriptionFrame(text=text, user_id="", timestamp="t", finalized=True)
    await path.process_frame(frame, FrameDirection.DOWNSTREAM)
    if getattr(fm, "state", {}).get("suppress_llm"):
        await gate.process_frame(LLMContextFrame(LLMContext()), FrameDirection.DOWNSTREAM)
        tasks = list(fm.state.get("fast_tasks") or [])
        if tasks:
            await tasks[0]
    return pushed


@pytest.mark.asyncio
async def test_id_turn_makes_no_llm_call() -> None:
    tpv = FakeTPV([True])
    fm = _flow(tpv)
    fm.current_node = "client_id"
    seen: dict[str, object] = {}

    async def setter(node: dict) -> None:
        seen["node"] = node

    fm.set_node_from_config = setter
    pushed = await _drive(fm, "it's one six one")
    assert pushed
    assert not any(type(frame).__name__ == "LLMContextFrame" for frame in pushed)
    assert tpv.calls == [("client", 161)]
    assert fm.state["llm_skipped"] is True
    node = seen["node"]
    assert isinstance(node, dict)
    assert node["name"] == "agent_id"


@pytest.mark.asyncio
async def test_agent_id_phrase_uses_the_fast_path() -> None:
    tpv = FakeTPV([True])
    fm = _flow(tpv, client_id=161)
    fm.current_node = "agent_id"
    seen: dict[str, object] = {}

    async def setter(node: dict) -> None:
        seen["node"] = node

    fm.set_node_from_config = setter
    pushed = await _drive(fm, "my agent ID is A one three zero nine")
    assert pushed
    assert tpv.calls == [("agent", 161, "A1309")]
    assert isinstance(seen["node"], dict)


@pytest.mark.asyncio
async def test_hold_phrase_does_not_call_tpv_and_reaches_hold_on() -> None:
    tpv = FakeTPV([True])
    fm = _flow(tpv)
    fm.current_node = "lead_reference"
    pushed = await _drive(fm, "give me one second")
    assert len(pushed) == 1
    assert tpv.calls == []
    result, node = await hold_on({}, fm)
    assert result == {"status": "holding"}
    assert node is NO_RESPONSE
    assert HOLD_LINE in _queued_text(fm)
    assert tpv.calls == []


@pytest.mark.asyncio
async def test_question_reaches_clarify_and_does_not_call_tpv() -> None:
    tpv = FakeTPV([True])
    fm = _flow(tpv)
    fm.current_node = "opening"
    fm.state["pending_prompt"] = ASK_CLIENT
    pushed = await _drive(fm, "who is this")
    assert len(pushed) == 1
    result, node = await clarify({}, fm)
    assert node is NO_RESPONSE  # code spoke; no second LLM run
    assert result == {"status": "repeated"}
    assert REPEAT_FALLBACK in _queued_text(fm)
    assert ASK_CLIENT in _queued_text(fm)
    assert tpv.calls == []


@pytest.mark.asyncio
async def test_hold_on_without_a_phrase_does_not_hold() -> None:
    tpv = FakeTPV([])
    fm = _flow(tpv, last_transcript="hello there")
    fm.current_node = "client_id"
    result, node = await hold_on({}, fm)
    assert result["status"] != "holding"
    assert tpv.calls == []
    assert isinstance(node, dict)


@pytest.mark.asyncio
async def test_lead_fast_path_waits_out_the_continuation_window() -> None:
    tpv = FakeTPV([_lead_body(), False, False])
    fm = _flow(tpv, client_id=161, agent_id="AB1")
    fm.current_node = "lead_reference"
    pushed = await _drive(fm, "one zero one zero zero zero zero zero zero zero two two two")
    assert pushed
    assert tpv.calls == []
    assert fm.state.get("lead_hold_token") is not None
    await _release_lead(fm)
    assert ("lead", 161, "AB1", "1010000000222") in tpv.calls
    assert len(tpv.calls) <= 3
