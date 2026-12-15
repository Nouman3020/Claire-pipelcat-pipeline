"""A customer-stage call through real Pipecat objects. Only the network edges are fake.

Real: FlowManager, LLMContextAggregatorPair (user and assistant), NovaFinalizeGate, IdFastPath,
FastPathGate, CaptureSpeechGate, ProtectedReads, SpeechWatch, and LLMService's own
function-call machinery (`run_function_calls`, result frames, Flows transitions).
Fake: the LLM's choice of tool (scripted), Nova's text, TPV360, Redis (MemoryCalls), TTS.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pipecat.flows.manager import FlowManager
from pipecat.frames.frames import (
    EndFrame,
    Frame,
    FunctionCallFromLLM,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    StartFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.llm_service import LLMService
from pipecat.workers.runner import WorkerRunner

from claire.config import Settings
from claire.domain.models import EditTagRequest, SaveAnswer
from claire.runtime.pipeline import (
    CaptureSpeechGate,
    FastPathGate,
    IdFastPath,
    NovaFinalizeGate,
    ProtectedReads,
    SpeechWatch,
    aggregator_params,
    attach_turn_events,
)
from claire.runtime.rep_stage import REPEAT_FALLBACK
from claire.runtime.turn_guard import SILENCE_LINE
from claire.script.loader import load_lead
from tests.unit.test_rep_stage import MemoryCalls

REAL_LEAD = Path(__file__).parents[1] / "fixtures" / "validate_lead_real.json"
LEAD_REFERENCE = "1010000000222"

Plan = tuple[str, dict[str, Any]]


class ScriptedLLM(LLMService):
    """Answers each inference with the next scripted tool call, through the real call path."""

    def __init__(self) -> None:
        super().__init__()
        self.plans: list[Plan] = []
        self.runs = 0

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if not isinstance(frame, LLMContextFrame):
            await self.push_frame(frame, direction)
            return
        if frame.speculation:
            return
        self.runs += 1
        await self.push_frame(LLMFullResponseStartFrame())
        if self.plans:
            name, args = self.plans.pop(0)
            await self.run_function_calls(
                [
                    FunctionCallFromLLM(
                        function_name=name,
                        tool_call_id=f"call-{self.runs}",
                        arguments=args,
                        context=frame.context,
                    )
                ]
            )
        await self.push_frame(LLMFullResponseEndFrame())


class FakeNova:
    """Side recognizer. `next_text` is what Nova heard on the next finalized turn."""

    def __init__(self) -> None:
        self.next_text = ""
        self.open = False
        self.stops = 0

    async def start(self, node: str) -> None:
        del node
        self.open = True

    async def stop(self) -> None:
        self.open = False
        self.stops += 1

    async def finalize(self, kind: str) -> dict[str, Any]:
        text, self.next_text = self.next_text, ""
        return {
            "kind": kind,
            "nova_text": text,
            "nova_confidence": 0.9 if text else 0.0,
            "nova_word_confidence": [],
            "nova_words": [],
            "nova_late": False,
            "nova_final_present": bool(text),
            "nova_finalize_ms": 1,
        }


class CustomerTPV:
    """Records every TPV360 call in order. Exceptions are raised where configured."""

    def __init__(self) -> None:
        self.log: list[tuple[Any, ...]] = []
        self.edit_error: Exception | None = None
        self.verification_gate: asyncio.Event | None = None
        self.verification_started = asyncio.Event()

    async def call_event(self, event_type: str, disposition_id: int | None = None) -> None:
        self.log.append(("event", event_type, disposition_id))

    async def save_answer(self, answer: SaveAnswer) -> None:
        self.log.append(("save", answer.question_id, answer.answer))

    async def verification(
        self, reference_id: str, call_id: str, disposition_id: int, call_dropped: str
    ) -> None:
        del reference_id, call_id
        self.verification_started.set()
        if self.verification_gate is not None:
            await self.verification_gate.wait()
        self.log.append(("verify", disposition_id, call_dropped))

    async def edit_tag(self, request: EditTagRequest, **_: object) -> None:
        self.log.append(("edit", request.field_id, request.meta_key, request.value))
        if self.edit_error is not None:
            raise self.edit_error

    def of(self, kind: str) -> list[tuple[Any, ...]]:
        return [item for item in self.log if item[0] == kind]


class Sink(FrameProcessor):
    """Stands in for TTS and the transport output."""

    def __init__(self, speech: SpeechWatch) -> None:
        super().__init__()
        self.speech = speech
        self.frames: list[Frame] = []
        self.arrived = asyncio.Event()

    @property
    def spoken(self) -> list[str]:
        return [frame.text for frame in self.frames if isinstance(frame, TTSSpeakFrame)]

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        self.frames.append(frame)
        if isinstance(frame, TTSSpeakFrame):
            self.speech.mark_started()
        self.arrived.set()
        await self.push_frame(frame, direction)


def customer_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "filler_after_ms": 60_000,
        "idle_seconds": 60,
        "customer_handover_wait_seconds": 600,
        "opening_text": "Hello from the test.",
        "commit_mode": "finalize",
        "tpv360_disposition_policy_approved": True,
        "tpv360_disposition_policy": {"decline": "Declined by customer"},
        "data_dir": Path(tempfile.mkdtemp(prefix="claire-customer-")),
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


class CustomerCall:
    """Start at the handover node, as after a valid Lead Reference."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or customer_settings()
        self.tpv = CustomerTPV()
        self.calls = MemoryCalls()
        self.nova = FakeNova()
        self.llm = ScriptedLLM()
        self.speech = SpeechWatch()
        self.mute = ProtectedReads()
        self.sink = Sink(self.speech)
        self.holder: dict[str, FlowManager | None] = {"flow": None}
        self.pair = LLMContextAggregatorPair(
            LLMContext(),
            user_params=aggregator_params(self.mute, idle_seconds=self.settings.idle_seconds),
        )
        flow = lambda: self.holder["flow"]  # noqa: E731
        self.worker = PipelineWorker(
            Pipeline(
                [
                    NovaFinalizeGate(self.nova, flow),
                    IdFastPath(flow),
                    self.pair.user(),
                    FastPathGate(flow),
                    self.llm,
                    CaptureSpeechGate(flow),
                    self.sink,
                    self.pair.assistant(),
                ]
            ),
            params=PipelineParams(audio_in_sample_rate=8000, audio_out_sample_rate=8000),
            cancel_on_idle_timeout=False,
        )
        self.runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
        self._run: asyncio.Task[None] | None = None
        self.flow: FlowManager

    async def __aenter__(self) -> CustomerCall:
        from claire.runtime.rep_stage import _handover_node

        self._run = asyncio.create_task(self.runner.run())
        await self.runner.add_workers(self.worker)
        await self.wait(lambda: any(isinstance(f, StartFrame) for f in self.sink.frames))
        self.flow = FlowManager(
            worker=self.worker,
            llm=self.llm,
            context_aggregator=self.pair,
            transport=None,
        )
        self.speech.attach(self.worker)
        attach_turn_events(self.pair.user(), self.flow, self.worker, "CA1")
        self.holder["flow"] = self.flow
        self.flow.state.update(
            call_sid="CA1",
            worker=self.worker,
            mute=self.mute,
            speech=self.speech,
            nova=self.nova,
            settings=self.settings,
            tpv=self.tpv,
            calls=self.calls,
            attempts={},
            client_id=161,
            agent_id="A1309",
            lead_reference=LEAD_REFERENCE,
            script=load_lead(json.loads(REAL_LEAD.read_text())),
        )
        await self.flow.initialize(_handover_node())
        await self.wait(lambda: bool(self.sink.spoken))
        return self

    async def __aexit__(self, *exc: object) -> None:
        from claire.runtime.turn_guard import cancel_call_tasks

        self.flow.state["closed"] = True
        await cancel_call_tasks(self.flow)
        await self.runner.cancel()
        if self._run is not None:
            self._run.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._run

    @property
    def node(self) -> str:
        return self.flow.current_node or ""

    @property
    def ended(self) -> bool:
        return any(isinstance(frame, EndFrame) for frame in self.sink.frames)

    async def turn(
        self,
        text: str,
        *,
        plan: Plan | None = None,
        nova: str = "",
        ready: Callable[[int], bool] | None = None,
        allow_repeat: bool = False,
    ) -> str:
        """The caller says `text`. Returns everything Claire said in response."""
        if plan is not None:
            self.llm.plans.append(plan)
        self.nova.next_text = nova
        before = len(self.sink.spoken)
        start = len(self.sink.frames)
        await self.worker.queue_frames([ProposedUserStartedSpeakingFrame()])
        await self.wait(
            lambda: any(isinstance(f, UserStartedSpeakingFrame) for f in self.sink.frames[start:])
        )
        await self.worker.queue_frames(
            [
                TranscriptionFrame(text=text, user_id="", timestamp="t", finalized=True),
                ProposedUserStoppedSpeakingFrame(),
            ]
        )
        check = ready or (lambda mark: len(self.sink.spoken) > mark)
        await self.wait(lambda: check(before))
        await asyncio.sleep(0.05)  # let the node settle (tools re-registered, state saved)
        said = " ".join(self.sink.spoken[before:])
        assert SILENCE_LINE not in said
        if not allow_repeat:
            assert REPEAT_FALLBACK not in said  # a handled turn never sounds unheard
        return said

    async def wait(self, ready: Callable[[], bool], limit: float = 5.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + limit
        while loop.time() < deadline:
            if ready():
                return
            self.sink.arrived.clear()
            if ready():
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.sink.arrived.wait(), max(0.0, deadline - loop.time()))
        names = [type(frame).__name__ for frame in self.sink.frames[-12:]]
        raise AssertionError(f"call did not reach the expected point; last frames {names}")


def identity(**fields: str) -> Plan:
    return ("submit_identity", dict(fields))


READY: Plan = ("customer_ready", {})
