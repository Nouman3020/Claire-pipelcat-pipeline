"""Rep-stage handlers: fake TPV client, fake FlowManager state. No network."""

from __future__ import annotations

import asyncio
import json
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pipecat.flows.types import NO_RESPONSE, ContextStrategy
from pipecat.frames.frames import EndFrame, STTUpdateSettingsFrame, TTSSpeakFrame

from claire.config import Settings
from claire.domain.models import Outcome
from claire.runtime.rep_stage import (
    ACKS,
    AGENT_SPELL,
    ASK_AGENT,
    ASK_CLIENT,
    ASK_LEAD,
    FILLER,
    HANDOVER_LINE,
    HANDOVER_STILL,
    HOLD_LINE,
    HOLD_STILL,
    LEAD_GROUPS,
    NOT_CAUGHT,
    NOT_FOUND,
    PREFLIGHT_LINE,
    TOO_SHORT,
    UNCERTAIN_LINE,
    arm_handover,
    clarify,
    clarify_facts,
    customer_ready,
    enrollment_keyterms,
    filler_schedule,
    hold_on,
    opening_node,
    recover_capture_silence,
    submit_agent_id,
    submit_client_id,
    submit_lead_reference,
)
from claire.script.finalize import FinalStatus
from claire.script.loader import ScriptPreflightError, load_lead
from claire.script.phrases import GENERIC_GOODBYE
from claire.store.calls import CallState, Stage

_FIXTURE = Path(__file__).parents[1] / "fixtures" / "validate_lead_synthetic.json"


class FakeTPV:
    def __init__(self, results: list[Any]) -> None:
        self._results = list(results)
        self.calls: list[tuple[Any, ...]] = []
        self.events: list[tuple[str, int | None]] = []

    async def call_event(self, event_type: str, disposition_id: int | None = None) -> None:
        self.events.append((event_type, disposition_id))

    async def validate_client(self, client_id: int) -> bool:
        self.calls.append(("client", client_id))
        return await self._next()

    async def validate_agent(self, client_id: int, agent_id: str) -> bool:
        self.calls.append(("agent", client_id, agent_id))
        return await self._next()

    async def validate_lead(self, client_id: int, agent_id: str, lead_reference: str) -> dict:
        self.calls.append(("lead", client_id, agent_id, lead_reference))
        return await self._next()

    async def _next(self) -> Any:
        item = self._results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class MemoryCalls:
    def __init__(self) -> None:
        now = datetime.now(UTC)
        self.state = CallState(
            correlation_id="corr",
            call_sid="CA1",
            created_at=now,
            updated_at=now,
        )
        self.ended: tuple[Any, ...] | None = None
        self.finalize_claims = 0
        self.disconnect_claims = 0

    async def claim_finalize(self, call_sid: str) -> bool:
        assert call_sid == "CA1"
        self.finalize_claims += 1
        return self.finalize_claims == 1

    async def claim_disconnect_event(self, call_sid: str) -> bool:
        assert call_sid == "CA1"
        self.disconnect_claims += 1
        return self.disconnect_claims == 1

    async def get(self, call_sid: str) -> CallState:
        assert call_sid == "CA1"
        return self.state

    async def update(self, call_sid: str, fn) -> CallState:
        assert call_sid == "CA1"
        fn(self.state)
        return self.state

    async def end(self, call_sid: str, outcome, final_status, disposition_id) -> CallState:
        assert call_sid == "CA1"
        self.ended = (outcome, final_status, disposition_id)
        self.state.outcome = outcome
        self.state.final_status = final_status
        self.state.disposition_id = disposition_id
        self.state.stage = Stage.ENDED
        self.state.ended_at = datetime.now(UTC)
        return self.state


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "rep_max_attempts": 3,
        "filler_after_ms": 60_000,
        "customer_handover_wait_seconds": 30,
        "opening_text": "Hello from the test.",
        "data_dir": Path(tempfile.mkdtemp(prefix="claire-rep-")),
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def _flow(tpv: FakeTPV, settings: Settings | None = None, **state: object) -> SimpleNamespace:
    worker = AsyncMock()
    fm = SimpleNamespace()
    fm.state = {
        "call_sid": "CA1",
        "worker": worker,
        "mute": SimpleNamespace(protected=False, clear_after_speech=False),
        "settings": settings or _settings(),
        "tpv": tpv,
        "calls": MemoryCalls(),
        "attempts": {},
    }
    fm.state.update(state)
    return fm


def _spoken(node: dict) -> str:
    for action in node.get("pre_actions", []):
        if action.get("type") in {"tts_say", "end_conversation"}:
            return action["text"]
    return ""


def _lead_body() -> dict:
    return json.loads(_FIXTURE.read_text())


async def _release_lead(fm: SimpleNamespace) -> tuple[dict[str, str], dict]:
    from claire.runtime.rep_stage import expire_lead_hold

    token = fm.state.get("lead_hold_token")
    assert token is not None
    await expire_lead_hold(fm, token)
    outcome = fm.state.get("lead_outcome")
    assert isinstance(outcome, tuple)
    return outcome


@pytest.mark.asyncio
async def test_client_id_valid() -> None:
    tpv = FakeTPV([True])
    fm = _flow(tpv)
    result, node = await submit_client_id({"client_id": "one six one", "confirmed": True}, fm)
    assert result == {"status": "ok"}
    assert node["name"] == "agent_id"
    assert _spoken(node) == f"{ACKS[0]} {ASK_AGENT}"
    assert tpv.calls == [("client", 161)]
    assert fm.state["client_id"] == 161
    assert fm.state["calls"].state.client_id == 161
    assert fm.state["calls"].state.stage is Stage.REP_AGENT
    assert node["respond_immediately"] is False
    assert node["context_strategy"].strategy is ContextStrategy.RESET
    assert len(node["functions"]) <= 5


@pytest.mark.asyncio
async def test_client_id_invalid_then_valid() -> None:
    tpv = FakeTPV([False, True])
    fm = _flow(tpv)
    result, node = await submit_client_id({"client_id": "161", "confirmed": True}, fm)
    assert result == {"status": "invalid"}
    assert _spoken(node) == NOT_FOUND.format(field="Client ID")
    assert "161" not in _spoken(node)
    assert fm.state["attempts"]["client_id"] == 1
    result, node = await submit_client_id({"client_id": "162", "confirmed": True}, fm)
    assert result == {"status": "ok"}
    assert node["name"] == "agent_id"
    assert tpv.calls == [("client", 161), ("client", 162)]


@pytest.mark.asyncio
async def test_client_id_attempts_exhausted() -> None:
    tpv = FakeTPV([False, False])
    fm = _flow(tpv, _settings(rep_max_attempts=2))
    await submit_client_id({"client_id": "161", "confirmed": True}, fm)
    result, node = await submit_client_id({"client_id": "162", "confirmed": True}, fm)
    assert result == {"status": "ended"}
    assert node["name"] == "end"
    assert _spoken(node) == GENERIC_GOODBYE
    assert fm.state["calls"].state.flags == ["failed_gate"]
    assert fm.state["calls"].ended[0] is Outcome.INCOMPLETE
    assert fm.state["calls"].ended[1] is FinalStatus.SKIPPED
    assert len(tpv.calls) == 2


@pytest.mark.asyncio
async def test_client_id_uncertain_is_not_resent() -> None:
    from claire.tpv.ack import TPVUncertain

    tpv = FakeTPV([TPVUncertain("timed out")])
    fm = _flow(tpv)
    result, node = await submit_client_id({"client_id": "161", "confirmed": True}, fm)
    assert result == {"status": "ended"}
    assert _spoken(node) == UNCERTAIN_LINE
    assert tpv.calls == [("client", 161)]
    assert "tpv_uncertain" in fm.state["calls"].state.flags


@pytest.mark.asyncio
async def test_client_id_bad_format_skips_tpv() -> None:
    tpv = FakeTPV([])
    fm = _flow(tpv)
    result, node = await submit_client_id({"client_id": "abc", "confirmed": True}, fm)
    assert result == {"status": "repeat"}
    assert _spoken(node) == NOT_CAUGHT.format(field="Client ID")
    assert tpv.calls == []
    assert "client_id" not in fm.state["attempts"]
    assert "Got it." not in _spoken(node)


@pytest.mark.asyncio
async def test_agent_id_valid() -> None:
    tpv = FakeTPV([True])
    fm = _flow(tpv, client_id=161)
    result, node = await submit_agent_id({"agent_id": "A one two five", "confirmed": True}, fm)
    assert result == {"status": "ok"}
    assert node["name"] == "lead_reference"
    assert _spoken(node) == f"{ACKS[0]} {ASK_LEAD}"
    assert tpv.calls == [("agent", 161, "A125")]
    assert fm.state["calls"].state.stage is Stage.REP_LEAD


@pytest.mark.asyncio
async def test_agent_id_invalid_then_valid() -> None:
    tpv = FakeTPV([False, True])
    fm = _flow(tpv, client_id=161)
    result, node = await submit_agent_id({"agent_id": "AB1", "confirmed": True}, fm)
    assert result == {"status": "invalid"}
    assert _spoken(node) == NOT_FOUND.format(field="Agent ID")  # no letter hint on the first miss
    result, node = await submit_agent_id({"agent_id": "AB2", "confirmed": True}, fm)
    assert result == {"status": "ok"}
    assert fm.state["agent_id"] == "AB2"
    assert tpv.calls == [("agent", 161, "AB1"), ("agent", 161, "AB2")]


@pytest.mark.asyncio
async def test_agent_id_attempts_exhausted() -> None:
    tpv = FakeTPV([False, False])
    fm = _flow(tpv, _settings(rep_max_attempts=2), client_id=161)
    await submit_agent_id({"agent_id": "AB1", "confirmed": True}, fm)
    result, node = await submit_agent_id({"agent_id": "AB2", "confirmed": True}, fm)
    assert result == {"status": "ended"}
    assert _spoken(node) == GENERIC_GOODBYE
    assert "failed_gate" in fm.state["calls"].state.flags


@pytest.mark.asyncio
async def test_agent_id_uncertain_is_not_resent() -> None:
    from claire.tpv.ack import TPVUncertain

    tpv = FakeTPV([TPVUncertain("down")])
    fm = _flow(tpv, client_id=161)
    result, node = await submit_agent_id({"agent_id": "AB1", "confirmed": True}, fm)
    assert _spoken(node) == UNCERTAIN_LINE
    assert result == {"status": "ended"}
    assert len(tpv.calls) == 1


@pytest.mark.asyncio
async def test_lead_reference_valid_sets_script_and_keyterms() -> None:
    body = _lead_body()
    tpv = FakeTPV([body])
    fm = _flow(tpv, client_id=161, agent_id="AB1")
    held, _holding = await submit_lead_reference(
        {"lead_reference": "L one two three", "confirmed": True}, fm
    )
    assert held == {"status": "holding"}
    assert tpv.calls == []
    result, node = await _release_lead(fm)
    assert result == {"status": "ok"}
    assert node["name"] == "handover"
    assert _spoken(node) == HANDOVER_LINE
    assert node["respond_immediately"] is False
    assert node["pre_actions"][0]["patient"] is False
    assert node["pre_actions"][-1]["type"] == "arm_handover"
    assert tpv.calls == [("lead", 161, "AB1", "L123")]
    assert fm.state["script"].parent_lead_id == body["parentLeadId"]
    terms = fm.state["keyterms"]
    assert "Priya" in terms
    assert "Sharma" in terms
    assert "Springfield" in terms
    assert "123 Main Street" in terms
    assert "priya@gmail.com" in terms
    assert not any("555" in term for term in terms)
    frames = [call.args[0] for call in fm.state["worker"].queue_frame.await_args_list]
    assert any(isinstance(frame, STTUpdateSettingsFrame) for frame in frames)
    assert fm.state["calls"].state.stage is Stage.HANDOVER
    assert fm.state["calls"].state.lead_reference == "L123"


@pytest.mark.asyncio
async def test_lead_reference_invalid_then_valid() -> None:
    body = _lead_body()
    tpv = FakeTPV([{"isValid": False, "status": "success"}, body, {"isValid": False}])
    fm = _flow(tpv, client_id=161, agent_id="AB1")
    await submit_lead_reference({"lead_reference": "ZZ9", "confirmed": True}, fm)
    result, node = await _release_lead(fm)
    assert result == {"status": "invalid"}
    assert _spoken(node) == LEAD_GROUPS
    await submit_lead_reference({"lead_reference": "L123", "confirmed": True}, fm)
    result, node = await _release_lead(fm)
    assert result == {"status": "ok"}
    assert node["name"] == "handover"
    assert ("lead", 161, "AB1", "L123") in tpv.calls
    assert fm.state["lead_reference"] == "L123"
    assert len(tpv.calls) <= 3


@pytest.mark.asyncio
async def test_lead_reference_attempts_exhausted() -> None:
    tpv = FakeTPV([{"isValid": False}] * 6)
    fm = _flow(tpv, _settings(rep_max_attempts=2), client_id=161, agent_id="AB1")
    await submit_lead_reference({"lead_reference": "L111", "confirmed": True}, fm)
    await _release_lead(fm)
    await submit_lead_reference({"lead_reference": "L222", "confirmed": True}, fm)
    result, node = await _release_lead(fm)
    assert result == {"status": "ended"}
    assert _spoken(node) == GENERIC_GOODBYE
    assert "failed_gate" in fm.state["calls"].state.flags
    assert "script" not in fm.state


@pytest.mark.asyncio
async def test_lead_reference_uncertain_is_not_resent() -> None:
    from claire.tpv.ack import TPVUncertain

    tpv = FakeTPV([TPVUncertain("down")])
    fm = _flow(tpv, client_id=161, agent_id="AB1")
    await submit_lead_reference({"lead_reference": "L123", "confirmed": True}, fm)
    result, node = await _release_lead(fm)
    assert result == {"status": "ended"}
    assert _spoken(node) == UNCERTAIN_LINE
    assert len(tpv.calls) == 1
    assert "script" not in fm.state


@pytest.mark.asyncio
async def test_lead_reference_preflight_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(_raw: dict) -> None:
        raise ScriptPreflightError("shape")

    monkeypatch.setattr("claire.runtime.rep_stage.load_lead", explode)
    tpv = FakeTPV([{"isValid": True, "status": "success"}])
    fm = _flow(tpv, client_id=161, agent_id="AB1")
    await submit_lead_reference({"lead_reference": "L123", "confirmed": True}, fm)
    result, node = await _release_lead(fm)
    assert result == {"status": "ended"}
    assert _spoken(node) == PREFLIGHT_LINE
    assert "script_preflight_failed" in fm.state["calls"].state.flags
    assert "script" not in fm.state
    assert len(tpv.calls) == 1


@pytest.mark.asyncio
async def test_filler_is_spoken_when_tpv_is_slow() -> None:
    started = asyncio.Event()

    class Slow(FakeTPV):
        async def _next(self) -> Any:
            await started.wait()
            return True

    tpv = Slow([])
    fm = _flow(tpv, _settings(filler_after_ms=0))

    async def queue_frame(frame: object) -> None:
        if isinstance(frame, TTSSpeakFrame) and frame.text == FILLER:
            started.set()

    fm.state["worker"].queue_frame.side_effect = queue_frame
    result, node = await asyncio.wait_for(
        submit_client_id({"client_id": "161", "confirmed": True}, fm),
        timeout=2,
    )
    assert result == {"status": "ok"}
    assert node["name"] == "agent_id"
    assert started.is_set()


@pytest.mark.asyncio
async def test_handover_timeout_ends_the_call() -> None:
    fm = _flow(FakeTPV([]), _settings(customer_handover_wait_seconds=0))
    await arm_handover({}, fm)
    await asyncio.wait_for(fm.state["handover_task"], timeout=1)
    frames = [
        frame for call in fm.state["worker"].queue_frames.await_args_list for frame in call.args[0]
    ]
    texts = [frame.text for frame in frames if isinstance(frame, TTSSpeakFrame)]
    assert GENERIC_GOODBYE in texts
    assert any(isinstance(frame, EndFrame) for frame in frames)
    assert "handover_timeout" in fm.state["calls"].state.flags


@pytest.mark.asyncio
async def test_customer_ready_cancels_the_handover_timer() -> None:
    fm = _flow(FakeTPV([]), _settings(customer_handover_wait_seconds=30))
    fm.state["script"] = load_lead(_lead_body())
    await arm_handover({}, fm)
    task = fm.state["handover_task"]
    result, node = await customer_ready({}, fm)
    assert result == {"status": "ok"}
    assert node["name"].startswith("customer_")
    assert _spoken(node)
    assert task.cancelled()
    assert fm.state["customer_ready"] is True
    assert fm.state["calls"].state.stage is Stage.CUSTOMER


@pytest.mark.asyncio
async def test_customer_ready_without_a_script_ends_with_the_preflight_line() -> None:
    fm = _flow(FakeTPV([]))
    result, node = await customer_ready({}, fm)
    assert result == {"status": "ended"}
    assert _spoken(node) == PREFLIGHT_LINE
    assert "script_preflight_failed" in fm.state["calls"].state.flags


@pytest.mark.asyncio
async def test_opening_mutes_barge_in_and_id_nodes_are_patient() -> None:
    fm = _flow(FakeTPV([]))
    node = opening_node(fm.state["settings"])
    protect = node["pre_actions"][1]
    tune = node["pre_actions"][0]
    assert protect["protected"] is True
    assert tune["patient"] is True
    assert "role_message" not in node
    assert "role_messages" not in node
    assert {item.name for item in node["functions"]} >= {"clarify", "hold_on"}
    await protect["handler"](protect, fm)
    assert fm.state["mute"].protected is True
    assert fm.state["mute"].clear_after_speech is True


@pytest.mark.asyncio
async def test_format_misses_do_not_count_until_the_cap() -> None:
    tpv = FakeTPV([])
    fm = _flow(tpv)
    for _ in range(2):
        result, node = await submit_client_id({"client_id": "abc", "confirmed": True}, fm)
        assert result == {"status": "repeat"}
        assert _spoken(node) == NOT_CAUGHT.format(field="Client ID")
    result, node = await submit_client_id({"client_id": "nope", "confirmed": True}, fm)
    assert result == {"status": "ended"}
    assert _spoken(node) == GENERIC_GOODBYE
    assert "rep_format_exhausted" in fm.state["calls"].state.flags
    assert "client_id" not in fm.state["attempts"]
    assert tpv.calls == []
    assert tpv.events == [("disconnected", None)]


@pytest.mark.asyncio
async def test_acks_rotate_by_successful_turn() -> None:
    tpv = FakeTPV([True, True])
    fm = _flow(tpv)
    _, agent = await submit_client_id({"client_id": "161", "confirmed": True}, fm)
    fm.state["client_id"] = 161
    _, lead = await submit_agent_id({"agent_id": "AB1", "confirmed": True}, fm)
    assert _spoken(agent) == f"{ACKS[0]} {ASK_AGENT}"
    assert _spoken(lead) == f"{ACKS[1]} {ASK_LEAD}"


@pytest.mark.asyncio
async def test_handover_nudges_once_at_the_halfway_point() -> None:
    fm = _flow(FakeTPV([]), _settings(customer_handover_wait_seconds=1))
    await arm_handover({}, fm)
    await asyncio.sleep(0.6)
    early = _queued_text(fm)
    assert HANDOVER_STILL in early
    assert GENERIC_GOODBYE not in early
    await asyncio.wait_for(fm.state["handover_task"], timeout=1)
    later = _queued_text(fm)
    assert later.count(HANDOVER_STILL) == 1
    assert GENERIC_GOODBYE in later


@pytest.mark.asyncio
async def test_customer_ready_speaks_the_introduction_when_set() -> None:
    fm = _flow(FakeTPV([]), _settings(tpv360_customer_introduction="Welcome, this is Claire."))
    fm.state["script"] = load_lead(_lead_body())
    result, node = await customer_ready({}, fm)
    assert result == {"status": "ok"}
    assert _spoken(node).startswith("Welcome, this is Claire. ")


@pytest.mark.asyncio
async def test_clarify_uses_opening_text_for_the_recording_fact() -> None:
    quiet = _settings(opening_text="Hello from the test.")
    recorded = _settings(opening_text="This call is recorded for quality.")
    assert "recording" not in clarify_facts(quiet)
    assert "recording" in clarify_facts(recorded)
    fm = _flow(FakeTPV([]), quiet)
    fm.state["pending_prompt"] = ASK_CLIENT
    result, node = await clarify({"question": "who is this"}, fm)
    assert node is NO_RESPONSE  # code spoke; no second LLM run
    assert result["facts"]["who"].startswith("Claire is")
    spoken = [call.args[0].text for call in fm.state["worker"].queue_frame.await_args_list]
    assert spoken == [result["facts"]["why_ids"], ASK_CLIENT]
    assert "recorded" not in spoken[0].casefold()


@pytest.mark.asyncio
async def test_hold_on_nudges_then_closes_after_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("claire.runtime.rep_stage.HOLD_SILENCE_SECONDS", 0.01)
    fm = _flow(FakeTPV([]), _settings(idle_seconds=0.01), last_transcript="hold on")
    result, node = await hold_on({}, fm)
    assert result == {"status": "holding"}
    assert node is NO_RESPONSE
    await asyncio.wait_for(fm.state["hold_task"], timeout=1)
    texts = _queued_text(fm)
    assert HOLD_LINE in texts
    assert HOLD_STILL in texts
    assert GENERIC_GOODBYE in texts
    assert "idle_timeout" in fm.state["calls"].state.flags


def _queued_text(fm: SimpleNamespace) -> list[str]:
    frames = [
        frame for call in fm.state["worker"].queue_frames.await_args_list for frame in call.args[0]
    ]
    frames.extend(call.args[0] for call in fm.state["worker"].queue_frame.await_args_list)
    return [frame.text for frame in frames if isinstance(frame, TTSSpeakFrame)]


@pytest.mark.asyncio
async def test_invalid_value_never_acks_and_calls_tpv_once() -> None:
    tpv = FakeTPV([False, False, {"isValid": False}, {"isValid": False}, {"isValid": False}])
    fm = _flow(tpv, client_id=161, agent_id="AB1")
    _, client = await submit_client_id({"client_id": "161"}, fm)
    _, agent = await submit_agent_id({"agent_id": "AB1"}, fm)
    await submit_lead_reference({"lead_reference": "L111"}, fm)
    _, lead = await _release_lead(fm)
    expected = {
        "Client ID": NOT_FOUND.format(field="Client ID"),
        "Agent ID": NOT_FOUND.format(field="Agent ID"),
        "Lead Reference": LEAD_GROUPS,
    }
    for node, field, nxt in (
        (client, "Client ID", ASK_AGENT),
        (agent, "Agent ID", ASK_LEAD),
        (lead, "Lead Reference", HANDOVER_LINE),
    ):
        spoken = _spoken(node)
        assert spoken == expected[field]
        assert "Got it." not in spoken
        assert nxt not in spoken
    assert ("client", 161) in tpv.calls
    assert ("agent", 161, "AB1") in tpv.calls
    assert ("lead", 161, "AB1", "L111") in tpv.calls
    assert len(tpv.calls) <= 5


@pytest.mark.asyncio
async def test_transcript_wins_and_log_has_lengths_only(capsys: pytest.CaptureFixture[str]) -> None:
    from loguru import logger

    from claire.observability import setup_logging

    setup_logging(level="INFO", log_format="json", stderr_is_tty=False)
    spoken = "one zero one zero zero zero zero zero zero zero two two two"
    tpv = FakeTPV([_lead_body(), False, False])
    fm = _flow(tpv, client_id=161, agent_id="AB1", last_transcript=spoken)
    try:
        await submit_lead_reference({"lead_reference": "101000222"}, fm)
        result, node = await _release_lead(fm)
    finally:
        logger.remove()
    assert result == {"status": "ok"}
    assert node["name"] == "handover"
    assert ("lead", 161, "AB1", "1010000000222") in tpv.calls
    assert len(tpv.calls) <= 3
    logged = capsys.readouterr().err
    assert "id_source=transcript" in logged
    assert "transcript_len=13" in logged
    assert "argument_len=9" in logged
    assert "1010000000222" not in logged
    assert "101000222" not in logged
    assert spoken not in logged


@pytest.mark.asyncio
async def test_short_id_skips_tpv() -> None:
    tpv = FakeTPV([])
    fm = _flow(tpv, client_id=161)
    result, node = await submit_agent_id({"agent_id": "A1"}, fm)
    assert result == {"status": "repeat"}
    assert _spoken(node) == TOO_SHORT.format(field="Agent ID")
    assert tpv.calls == []


@pytest.mark.asyncio
async def test_text_only_llm_end_submits_transcript_once() -> None:
    tpv = FakeTPV([True])
    fm = _flow(tpv, last_transcript="one six one")
    seen: dict[str, object] = {}

    async def setter(node: dict) -> None:
        seen["node"] = node

    fm.set_node_from_config = setter
    await recover_capture_silence(fm, "client_id")
    assert tpv.calls == [("client", 161)]
    node = seen["node"]
    assert isinstance(node, dict)
    assert node["name"] == "agent_id"
    assert "Got it." in _spoken(node)


@pytest.mark.asyncio
async def test_text_only_without_an_id_is_not_silence() -> None:
    tpv = FakeTPV([])
    fm = _flow(tpv, last_transcript="could you hold on")
    seen: dict[str, object] = {}

    async def setter(node: dict) -> None:
        seen["node"] = node

    fm.set_node_from_config = setter
    await recover_capture_silence(fm, "opening")
    assert tpv.calls == []
    node = seen["node"]
    assert isinstance(node, dict)
    assert _spoken(node) == NOT_CAUGHT.format(field="Client ID")


@pytest.mark.asyncio
async def test_gate_drops_speech_and_skips_recover_after_a_tool() -> None:
    from pipecat.frames.frames import (
        FunctionCallsStartedFrame,
        LLMFullResponseEndFrame,
        LLMFullResponseStartFrame,
        LLMTextFrame,
    )
    from pipecat.processors.frame_processor import FrameDirection

    from claire.runtime.pipeline import CaptureSpeechGate

    tpv = FakeTPV([True])
    fm = _flow(tpv, last_transcript="one six one")
    fm.current_node = "client_id"
    gate = CaptureSpeechGate(lambda: fm)
    gate.push_frame = AsyncMock()
    text = LLMTextFrame(text="Got it.")
    start = LLMFullResponseStartFrame()
    end = LLMFullResponseEndFrame()
    down = FrameDirection.DOWNSTREAM
    await gate.process_frame(start, down)
    await gate.process_frame(text, down)
    await gate.process_frame(FunctionCallsStartedFrame(function_calls=[object()]), down)
    await gate.process_frame(end, down)
    assert text.skip_tts is True
    assert start.skip_tts is True
    assert end.skip_tts is True
    assert tpv.calls == []


def _hearing(
    kind: str,
    nova: str,
    flux: str,
    *,
    nova_confidence: float,
    flux_confidence: float,
) -> dict:
    return {
        "kind": kind,
        "nova_text": nova,
        "nova_confidence": nova_confidence,
        "flux_text": flux,
        "flux_confidence": flux_confidence,
        "nova_late": False,
        "nova_finalize_ms": 40,
        "nova_word_confidence": [nova_confidence],
        "flux_word_confidence": [flux_confidence],
    }


@pytest.mark.asyncio
async def test_candidates_stop_at_the_first_valid_and_count_one_attempt() -> None:
    tpv = FakeTPV([True])
    hearing = _hearing("agent", "A1309", "A1309", nova_confidence=0.95, flux_confidence=0.4)
    fm = _flow(tpv, client_id=161, id_hearing=hearing)
    result, node = await submit_agent_id({"agent_id": "wrong"}, fm)
    assert result == {"status": "ok"}
    assert node["name"] == "lead_reference"
    assert tpv.calls == [("agent", 161, "A1309")]
    assert "agent_id" not in fm.state["attempts"]


@pytest.mark.asyncio
async def test_three_invalid_candidates_call_tpv_three_times_and_one_attempt() -> None:
    tpv = FakeTPV([False, False, False])
    hearing = _hearing("agent", "AB1", "AB2", nova_confidence=0.2, flux_confidence=0.9)
    fm = _flow(tpv, client_id=161, id_hearing=hearing)
    result, node = await submit_agent_id({"agent_id": "nope"}, fm)
    assert result == {"status": "invalid"}
    assert tpv.calls == [("agent", 161, "AB2"), ("agent", 161, "AB1"), ("agent", 161, "ABU")]
    assert fm.state["attempts"]["agent_id"] == 1
    assert _spoken(node) == NOT_FOUND.format(field="Agent ID")
    assert "Got it." not in _spoken(node)


@pytest.mark.asyncio
async def test_uncertain_does_not_try_the_next_candidate() -> None:
    from claire.tpv.ack import TPVUncertain

    tpv = FakeTPV([TPVUncertain(), True])
    hearing = _hearing("agent", "A1309", "A1309", nova_confidence=0.9, flux_confidence=0.2)
    fm = _flow(tpv, client_id=161, id_hearing=hearing)
    result, node = await submit_agent_id({"agent_id": "A1309"}, fm)
    assert result == {"status": "ended"}
    assert len(tpv.calls) == 1
    assert _spoken(node) == UNCERTAIN_LINE


@pytest.mark.asyncio
async def test_client_and_agent_validate_immediately() -> None:
    tpv = FakeTPV([True])
    fm = _flow(tpv, lead_reference_length=13)
    fm.state["settings"] = _settings(lead_reference_length=13)
    fm.state["id_hearing"] = _hearing(
        "client", "161", "161", nova_confidence=0.8, flux_confidence=0.2
    )
    result, _node = await submit_client_id({"client_id": "1"}, fm)
    assert result == {"status": "ok"}
    assert tpv.calls == [("client", 161)]
    assert "lead_buffer" not in fm.state


@pytest.mark.asyncio
async def test_short_agent_does_not_call_tpv_or_hold() -> None:
    tpv = FakeTPV([True])
    fm = _flow(tpv, client_id=161)
    fm.state["id_hearing"] = _hearing("agent", "A1", "A1", nova_confidence=0.9, flux_confidence=0.1)
    _result, node = await submit_agent_id({"agent_id": "A1"}, fm)
    assert tpv.calls == []
    assert _spoken(node) == TOO_SHORT.format(field="Agent ID")
    assert "lead_buffer" not in fm.state


@pytest.mark.asyncio
async def test_lead_chunks_join_before_validation() -> None:
    from claire.runtime.rep_stage import _cancel_lead_hold

    tpv = FakeTPV([_lead_body(), False, False])
    fm = _flow(tpv, client_id=161, agent_id="AB1")
    fm.state["settings"] = _settings(lead_reference_length=13)
    try:
        for piece in ("101", "0000000", "222"):
            fm.state["id_hearing"] = _hearing(
                "lead", piece, piece, nova_confidence=0.8, flux_confidence=0.2
            )
            result, node = await submit_lead_reference({"lead_reference": "x"}, fm)
        assert result == {"status": "ok"}
        assert node["name"] == "handover"
        assert ("lead", 161, "AB1", "1010000000222") in tpv.calls
        assert len(tpv.calls) <= 3
    finally:
        _cancel_lead_hold(fm)


@pytest.mark.asyncio
async def test_nova_rehear_does_not_replace_joined_lead_chunks() -> None:
    from claire.runtime.rep_stage import _cancel_lead_hold

    tpv = FakeTPV([_lead_body(), False, False])
    fm = _flow(tpv, client_id=161, agent_id="AB1")
    fm.state["settings"] = _settings(lead_reference_length=13)
    turns = (
        ("101", "101", 0.9, 0.2),
        ("0000000", "0000000", 0.9, 0.2),
        ("1010000000222", "222", 0.99, 0.4),
    )
    try:
        for nova, flux, nova_confidence, flux_confidence in turns:
            fm.state["id_hearing"] = _hearing(
                "lead",
                nova,
                flux,
                nova_confidence=nova_confidence,
                flux_confidence=flux_confidence,
            )
            result, node = await submit_lead_reference({"lead_reference": "x"}, fm)
        assert result == {"status": "ok"}
        assert node["name"] == "handover"
        assert ("lead", 161, "AB1", "1010000000222") in tpv.calls
        assert len(tpv.calls) <= 3
    finally:
        _cancel_lead_hold(fm)


@pytest.mark.asyncio
async def test_short_lead_with_known_length_says_go_on_and_does_not_validate() -> None:
    from claire.runtime.rep_stage import GO_ON, expire_lead_hold

    tpv = FakeTPV([_lead_body()])
    fm = _flow(tpv, client_id=161, agent_id="AB1")
    fm.state["settings"] = _settings(lead_reference_length=13)
    fm.state["id_hearing"] = _hearing(
        "lead", "101", "101", nova_confidence=0.9, flux_confidence=0.1
    )
    result, _node = await submit_lead_reference({"lead_reference": "101"}, fm)
    assert result == {"status": "holding"}
    assert fm.state["lead_hold_delay"] == 1.5
    assert tpv.calls == []
    token = fm.state["lead_hold_token"]
    await expire_lead_hold(fm, token)
    spoken = fm.state["worker"].queue_frame.await_args.args[0].text
    assert spoken == GO_ON
    assert tpv.calls == []
    from claire.runtime.rep_stage import _cancel_lead_hold

    _cancel_lead_hold(fm)


@pytest.mark.asyncio
async def test_unknown_length_holds_and_joins_speech_inside_the_window() -> None:
    from claire.runtime.rep_stage import LEAD_CONTINUATION_S

    tpv = FakeTPV([_lead_body(), False, False])
    fm = _flow(tpv, client_id=161, agent_id="AB1")
    first, _node = await submit_lead_reference({"lead_reference": "101"}, fm)
    assert first == {"status": "holding"}
    assert fm.state["lead_hold_delay"] == LEAD_CONTINUATION_S
    assert tpv.calls == []
    second, _node = await submit_lead_reference({"lead_reference": "0000000222"}, fm)
    assert second == {"status": "holding"}
    assert tpv.calls == []
    result, node = await _release_lead(fm)
    assert result == {"status": "ok"}
    assert node["name"] == "handover"
    assert ("lead", 161, "AB1", "1010000000222") in tpv.calls
    assert len(tpv.calls) <= 3


@pytest.mark.asyncio
async def test_rejected_lead_joins_the_next_turn_within_four_seconds() -> None:
    tpv = FakeTPV([{"isValid": False}, {"isValid": False}, _lead_body(), {"isValid": False}])
    fm = _flow(tpv, client_id=161, agent_id="AB1")
    await submit_lead_reference({"lead_reference": "101"}, fm)
    await _release_lead(fm)
    await submit_lead_reference({"lead_reference": "0000000222"}, fm)
    result, node = await _release_lead(fm)
    assert result == {"status": "ok"}
    assert node["name"] == "handover"
    assert tpv.calls[:3] == [
        ("lead", 161, "AB1", "101"),
        ("lead", 161, "AB1", "0000000222"),
        ("lead", 161, "AB1", "1010000000222"),
    ]
    assert len(tpv.calls) <= 4
    assert fm.state["attempts"]["lead_reference"] == 1


@pytest.mark.asyncio
async def test_rejected_lead_is_not_joined_after_four_seconds() -> None:
    import time

    tpv = FakeTPV([{"isValid": False}] * 4)
    fm = _flow(tpv, client_id=161, agent_id="AB1")
    await submit_lead_reference({"lead_reference": "101"}, fm)
    await _release_lead(fm)
    fm.state["lead_rejected_at"] = time.monotonic() - 4.1
    await submit_lead_reference({"lead_reference": "0000000222"}, fm)
    result, node = await _release_lead(fm)
    assert result == {"status": "invalid"}
    assert _spoken(node) == LEAD_GROUPS
    assert tpv.calls[0] == ("lead", 161, "AB1", "101")
    assert ("lead", 161, "AB1", "0000000222") in tpv.calls
    assert len(tpv.calls) <= 4


@pytest.mark.asyncio
async def test_retry_join_keeps_recognizer_variants_inside_three_calls() -> None:
    tpv = FakeTPV([{"isValid": False}, {"isValid": False}, {"isValid": False}, _lead_body()])
    fm = _flow(tpv, client_id=161, agent_id="AB1")
    await submit_lead_reference({"lead_reference": "101"}, fm)
    await _release_lead(fm)
    fm.state["id_hearing"] = _hearing(
        "lead", "2222", "3333", nova_confidence=0.9, flux_confidence=0.2
    )
    await submit_lead_reference({"lead_reference": "x"}, fm)
    result, _node = await _release_lead(fm)
    assert result == {"status": "ok"}
    assert tpv.calls == [
        ("lead", 161, "AB1", "101"),
        ("lead", 161, "AB1", "2222"),
        ("lead", 161, "AB1", "3333"),
        ("lead", 161, "AB1", "1012222"),
    ]


@pytest.mark.asyncio
async def test_nova_final_is_a_lead_base_when_flux_is_wrong_and_has_no_digit_run(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nova correct, Flux wrong, no repeated digits. A late flush must not drop Nova."""
    from loguru import logger

    from claire.observability import setup_logging

    setup_logging(level="DEBUG", log_format="pretty", stderr_is_tty=False)
    nova = "45123"
    flux = "67890"
    tpv = ValueTPV(
        {
            ("lead", nova): _lead_body(),
            ("lead", flux): {"isValid": False},
        }
    )
    hearing = _hearing("lead", nova, flux, nova_confidence=0.4, flux_confidence=0.95)
    hearing["nova_late"] = True
    hearing["nova_final_present"] = True
    fm = _flow(
        tpv,
        _settings(debug_log_rep_ids=True, log_level="DEBUG"),
        client_id=161,
        agent_id="AB1",
        id_hearing=hearing,
    )
    try:
        await submit_lead_reference({"lead_reference": "x"}, fm)
        result, node = await _release_lead(fm)
    finally:
        logger.remove()
    assert result == {"status": "ok"}
    assert node["name"] == "handover"
    assert fm.state["lead_reference"] == nova
    assert ("lead", 161, "AB1", nova) in tpv.calls
    assert ("lead", 161, "AB1", flux) in tpv.calls
    logged = capsys.readouterr().err
    assert "rep id accepted" in logged
    assert "variant=none" in logged
    assert "variant=run_plus" not in logged
    assert nova in logged
    assert flux in logged


@pytest.mark.asyncio
async def test_joined_lead_keeps_both_recognizers_not_only_the_best_piece() -> None:
    nova = "45123"
    flux = "46123"
    tpv = ValueTPV(
        {
            ("lead", nova): _lead_body(),
            ("lead", flux): {"isValid": False},
        }
    )
    fm = _flow(tpv, client_id=161, agent_id="AB1")
    fm.state["id_hearing"] = _hearing("lead", "45", "46", nova_confidence=0.2, flux_confidence=0.9)
    await submit_lead_reference({"lead_reference": "x"}, fm)
    fm.state["id_hearing"] = _hearing(
        "lead", "123", "123", nova_confidence=0.9, flux_confidence=0.2
    )
    await submit_lead_reference({"lead_reference": "x"}, fm)
    result, _node = await _release_lead(fm)
    assert result == {"status": "ok"}
    assert fm.state["lead_reference"] == nova
    assert ("lead", 161, "AB1", nova) in tpv.calls
    assert ("lead", 161, "AB1", flux) in tpv.calls


def _words(*pairs: tuple[str, float]) -> list[dict[str, float | str]]:
    return [{"word": word, "confidence": score} for word, score in pairs]


class ValueTPV:
    def __init__(
        self,
        results: dict[tuple[str, str], Any],
        *,
        delays: dict[str, float] | None = None,
    ) -> None:
        self._results = results
        self._delays = delays or {}
        self.calls: list[tuple[Any, ...]] = []
        self.started: list[float] = []
        self.events: list[tuple[str, int | None]] = []

    async def call_event(self, event_type: str, disposition_id: int | None = None) -> None:
        self.events.append((event_type, disposition_id))

    async def validate_client(self, client_id: int) -> bool:
        return await self._call(("client", str(client_id)), ("client", client_id))

    async def validate_agent(self, client_id: int, agent_id: str) -> bool:
        return await self._call(("agent", agent_id), ("agent", client_id, agent_id))

    async def validate_lead(
        self, client_id: int, agent_id: str, lead_reference: str
    ) -> dict[str, Any]:
        return await self._call(
            ("lead", lead_reference),
            ("lead", client_id, agent_id, lead_reference),
        )

    async def _call(self, key: tuple[str, str], recorded: tuple[Any, ...]) -> Any:
        import time

        self.started.append(time.monotonic())
        self.calls.append(recorded)
        await asyncio.sleep(self._delays.get(key[1], 0))
        item = self._results[key]
        if isinstance(item, Exception):
            raise item
        return item


@pytest.mark.asyncio
async def test_short_zero_run_accepts_plus_one_and_logs_the_variant(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from loguru import logger

    from claire.observability import setup_logging

    setup_logging(level="INFO", log_format="pretty", stderr_is_tty=False)
    heard = "101000000222"
    corrected = "1010000000222"
    tpv = ValueTPV(
        {
            ("lead", heard): {"isValid": False},
            ("lead", corrected): _lead_body(),
            ("lead", "10100000222"): {"isValid": False},
        }
    )
    fm = _flow(tpv, client_id=161, agent_id="AB1", last_transcript=heard)
    try:
        await submit_lead_reference({"lead_reference": heard}, fm)
        result, node = await _release_lead(fm)
    finally:
        logger.remove()
    assert result == {"status": "ok"}
    assert node["name"] == "handover"
    assert fm.state["lead_reference"] == corrected
    assert "marker" not in fm.state["lead_payload"]
    assert len(tpv.calls) <= 3
    logged = capsys.readouterr().err
    assert "variant=run_plus" in logged
    assert heard not in logged
    assert corrected not in logged


@pytest.mark.asyncio
async def test_low_confidence_eight_accepts_a_and_a_faster_lower_rank_does_not_win() -> None:
    import time

    tpv = ValueTPV(
        {("agent", "81309"): True, ("agent", "A1309"): True, ("agent", "J1309"): True},
        delays={"81309": 0.25, "A1309": 0.05, "J1309": 0.05},
    )
    hearing = _hearing("agent", "81309", "81309", nova_confidence=0.9, flux_confidence=0.7)
    hearing["flux_words"] = _words(("8", 0.46), ("1", 0.95), ("3", 0.95), ("0", 0.95), ("9", 0.95))
    fm = _flow(tpv, client_id=161, id_hearing=hearing)
    started = time.monotonic()
    result, node = await submit_agent_id({"agent_id": "wrong"}, fm)
    elapsed = time.monotonic() - started
    assert result == {"status": "ok"}
    assert node["name"] == "lead_reference"
    assert fm.state["agent_id"] == "81309"
    assert len(tpv.calls) == 3
    assert max(tpv.started) - min(tpv.started) < 0.05
    assert 0.24 <= elapsed < 0.32


@pytest.mark.asyncio
async def test_low_confidence_d_accepts_bt248() -> None:
    tpv = ValueTPV({("agent", "DT248"): False, ("agent", "BT248"): True, ("agent", "CT248"): False})
    hearing = _hearing("agent", "DT248", "DT248", nova_confidence=0.8, flux_confidence=0.8)
    hearing["flux_words"] = _words(("D", 0.4), ("T", 0.95), ("2", 0.99), ("4", 0.99), ("8", 0.99))
    fm = _flow(tpv, client_id=161, id_hearing=hearing)
    result, _node = await submit_agent_id({"agent_id": "nope"}, fm)
    assert result == {"status": "ok"}
    assert fm.state["agent_id"] == "BT248"
    assert len(tpv.calls) <= 3


@pytest.mark.asyncio
async def test_higher_uncertain_fails_closed_even_if_a_lower_candidate_is_valid() -> None:
    from claire.tpv.ack import TPVUncertain

    tpv = ValueTPV(
        {("agent", "81309"): TPVUncertain(), ("agent", "A1309"): True, ("agent", "J1309"): True}
    )
    hearing = _hearing("agent", "81309", "81309", nova_confidence=0.9, flux_confidence=0.7)
    hearing["flux_words"] = _words(("8", 0.46), ("1", 0.95), ("3", 0.95), ("0", 0.95), ("9", 0.95))
    fm = _flow(tpv, client_id=161, id_hearing=hearing)
    result, node = await submit_agent_id({"agent_id": "81309"}, fm)
    assert result == {"status": "ended"}
    assert _spoken(node) == UNCERTAIN_LINE
    assert "agent_id" not in fm.state
    assert len(tpv.calls) == 3


@pytest.mark.asyncio
async def test_only_the_accepted_lead_payload_is_kept() -> None:
    heard = "101000000222"
    corrected = "1010000000222"
    other = _lead_body() | {"marker": "low"}
    tpv = ValueTPV(
        {
            ("lead", heard): {"isValid": False},
            ("lead", corrected): _lead_body(),
            ("lead", "10100000222"): other,
        },
        delays={heard: 0.01, corrected: 0.2, "10100000222": 0.01},
    )
    fm = _flow(tpv, client_id=161, agent_id="AB1", last_transcript=heard)
    await submit_lead_reference({"lead_reference": heard}, fm)
    result, _node = await _release_lead(fm)
    assert result == {"status": "ok"}
    assert "marker" not in fm.state["lead_payload"]
    assert fm.state["lead_reference"] == corrected
    assert len(tpv.calls) == 3


@pytest.mark.asyncio
async def test_a_rejected_id_is_not_sent_again() -> None:
    tpv = ValueTPV(
        {
            ("agent", "81309"): False,
            ("agent", "A1309"): False,
            ("agent", "J1309"): False,
            ("agent", "K1309"): False,
            ("agent", "H1309"): False,
        }
    )
    hearing = _hearing("agent", "81309", "81309", nova_confidence=0.9, flux_confidence=0.7)
    hearing["flux_words"] = _words(("8", 0.46), ("1", 0.95), ("3", 0.95), ("0", 0.95), ("9", 0.95))
    fm = _flow(tpv, client_id=161, id_hearing=hearing)
    await submit_agent_id({"agent_id": "81309"}, fm)
    first = [call[2] for call in tpv.calls]
    assert first == ["81309", "A1309", "J1309"]
    fm.state["id_hearing"] = hearing
    _result, node = await submit_agent_id({"agent_id": "81309"}, fm)
    second = [call[2] for call in tpv.calls[len(first) :]]
    assert second
    assert not set(first) & set(second)
    assert len(second) <= 3
    assert _spoken(node) == AGENT_SPELL


def test_id_prompt_opens_nova_before_it_is_spoken() -> None:
    node = opening_node(_settings())
    types = [action["type"] for action in node["pre_actions"]]
    assert types.index("arm_nova") < types.index("tts_say")
    assert types[0] == "tune_capture"
    assert types[1] == "protect_reads"


def test_filler_schedule_and_keyterms() -> None:
    assert filler_schedule(700) == [(0.7, FILLER), (4.0, "Still checking, thank you for waiting.")]
    script = load_lead(_lead_body())
    terms = enrollment_keyterms(script)
    assert "priya@gmail.com" in terms
    assert "62701" not in terms


def test_keyterms_leave_out_name_fields_that_differ_from_the_full_name() -> None:
    """A lead edited in the TPV backend: stale first/last fields must not bias the recognizer."""
    body = _lead_body()
    for block in body["tags"].values():
        for tag, meta in (block.get("enrollment_tags") or {}).items():
            if "NAME" in tag and meta.get("field_details"):
                meta["value"] = "Maria Lopez"
    terms = enrollment_keyterms(load_lead(body))
    assert "Maria Lopez" in terms
    assert "Priya" not in terms and "Sharma" not in terms


@pytest.mark.asyncio
async def test_agent_letter_hint_comes_only_after_two_misses() -> None:
    tpv = FakeTPV([False, False, True])
    fm = _flow(tpv, client_id=161)
    _result, node = await submit_agent_id({"agent_id": "AB1", "confirmed": True}, fm)
    assert _spoken(node) == NOT_FOUND.format(field="Agent ID")
    _result, node = await submit_agent_id({"agent_id": "AB2", "confirmed": True}, fm)
    assert _spoken(node) == AGENT_SPELL
    result, _node = await submit_agent_id({"agent_id": "AB3", "confirmed": True}, fm)
    assert result == {"status": "ok"}


@pytest.mark.asyncio
async def test_an_agent_id_not_heard_then_not_found_gets_the_letter_hint() -> None:
    """Two misses of any kind (not heard, then not found) before the letter hint."""
    tpv = FakeTPV([False])
    fm = _flow(tpv, client_id=161)
    result, node = await submit_agent_id({"agent_id": "A#", "confirmed": True}, fm)
    assert result == {"status": "repeat"}
    assert AGENT_SPELL != _spoken(node)
    result, node = await submit_agent_id({"agent_id": "AB1", "confirmed": True}, fm)
    assert result == {"status": "invalid"}
    assert _spoken(node) == AGENT_SPELL


@pytest.mark.asyncio
async def test_an_agent_id_not_heard_twice_gets_the_letter_hint() -> None:
    fm = _flow(FakeTPV([]), client_id=161)
    await submit_agent_id({"agent_id": "A#", "confirmed": True}, fm)
    result, node = await submit_agent_id({"agent_id": "A#", "confirmed": True}, fm)
    assert result == {"status": "repeat"}
    assert _spoken(node) == AGENT_SPELL
