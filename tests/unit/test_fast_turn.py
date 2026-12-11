"""The fast path closes the turn, then speaks. Silence is a failure."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable

import pytest
from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    LLMContextFrame,
    LLMRunFrame,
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
from pipecat.workers.runner import WorkerRunner

from claire.observability import setup_logging
from claire.runtime.pipeline import (
    FastPathGate,
    IdFastPath,
    NovaFinalizeGate,
    ProtectedReads,
    SpeechWatch,
    aggregator_params,
)
from claire.runtime.rep_stage import ASK_AGENT, ASK_LEAD, HANDOVER_LINE, opening_node
from claire.runtime.turn_guard import SILENCE_LINE, cancel_call_tasks, spawn_fast
from tests.unit.test_rep_stage import (
    FakeTPV,
    MemoryCalls,
    _flow,
    _lead_body,
    _queued_text,
    _settings,
)


class _Nova:
    def __init__(self) -> None:
        self.open = True
        self.stops = 0

    async def finalize(self, kind: str) -> dict[str, object]:
        return {
            "kind": kind,
            "nova_text": "",
            "nova_confidence": 0.0,
            "nova_word_confidence": [],
            "nova_late": False,
            "nova_final_present": False,
            "nova_finalize_ms": 1,
        }

    async def start(self, node: str) -> None:
        del node
        self.open = True

    async def stop(self) -> None:
        self.open = False
        self.stops += 1


class _CountingLLM(FrameProcessor):
    def __init__(self) -> None:
        super().__init__()
        self.runs = 0

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame) and not frame.speculation:
            self.runs += 1
        elif isinstance(frame, LLMRunFrame):
            self.runs += 1
        await self.push_frame(frame, direction)


class _Sink(FrameProcessor):
    def __init__(self, speech: SpeechWatch) -> None:
        super().__init__()
        self.speech = speech
        self.frames: list[Frame] = []
        self.arrived = asyncio.Event()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        self.frames.append(frame)
        if isinstance(frame, TTSSpeakFrame):
            self.speech.mark_started()
        self.arrived.set()
        await self.push_frame(frame, direction)


class _Pair:
    def __init__(self, user: object) -> None:
        self._user = user

    def user(self) -> object:
        return self._user

    def assistant(self) -> object:
        return self._user


def _patch_watch(monkeypatch: pytest.MonkeyPatch, seconds: float = 0.05) -> None:
    monkeypatch.setattr("claire.runtime.turn_guard.SILENCE_WATCHDOG_S", seconds)


@pytest.mark.asyncio
async def test_fast_path_raise_speaks_the_watchdog_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_watch(monkeypatch)
    secret = "one six one"

    async def boom(_flow: object, _kind: str) -> None:
        raise RuntimeError(secret)

    monkeypatch.setattr("claire.runtime.turn_guard._submit_fast", boom)
    fm = _flow(FakeTPV([]), pending_prompt="May I have the Client ID, please?")
    fm.current_node = "client_id"
    root = logging.getLogger()
    old_handlers, old_level = root.handlers[:], root.level
    setup_logging(level="DEBUG", log_format="pretty", stderr_is_tty=False)
    try:
        spawn_fast(fm, "client")
        for _ in range(20):
            if "silence_watchdog" in fm.state:
                break
            await asyncio.sleep(0)
        await asyncio.wait_for(fm.state["silence_watchdog"], timeout=1)
    finally:
        logger.remove()
        root.handlers[:] = old_handlers
        root.setLevel(old_level)
    logged = capsys.readouterr().err
    spoken = " ".join(_queued_text(fm))
    assert SILENCE_LINE in spoken
    assert "May I have the Client ID, please?" in spoken
    assert "silence_watchdog node=client_id" in logged
    assert "RuntimeError" in logged
    assert secret not in logged


@pytest.mark.asyncio
async def test_fast_path_hang_speaks_the_watchdog_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_watch(monkeypatch)
    started = asyncio.Event()

    async def hang(_flow: object, _kind: str) -> None:
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("claire.runtime.turn_guard._submit_fast", hang)
    fm = _flow(FakeTPV([]), pending_prompt="And the Agent ID?")
    fm.current_node = "agent_id"
    task = spawn_fast(fm, "agent")
    await started.wait()
    assert not task.done()
    await asyncio.wait_for(fm.state["silence_watchdog"], timeout=1)
    assert any(SILENCE_LINE in text for text in _queued_text(fm))
    assert not task.cancelled()
    await cancel_call_tasks(fm)
    assert task.cancelled()


@pytest.mark.asyncio
async def test_a_new_turn_does_not_cancel_the_running_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = asyncio.Event()

    async def hang(flow: object, kind: str) -> None:
        del flow, kind
        await release.wait()

    monkeypatch.setattr("claire.runtime.turn_guard._submit_fast", hang)
    tpv = FakeTPV([True])
    fm = _flow(tpv, client_id=161)
    fm.current_node = "client_id"
    running = spawn_fast(fm, "client")
    await asyncio.sleep(0)
    from claire.runtime.pipeline import _claim_turn

    _claim_turn(fm, "agent", "A one three zero nine")
    assert not running.cancelled()
    assert fm.state["deferred_transcript"] == "A one three zero nine"
    fm.current_node = "agent_id"
    monkeypatch.undo()
    release.set()
    await running
    deferred = [task for task in fm.state["fast_tasks"] if task is not running]
    assert deferred
    await deferred[0]
    assert tpv.calls == [("agent", 161, "A1309")]


@pytest.mark.asyncio
async def test_id_path_speaks_each_next_question_with_no_llm() -> None:
    settings = _settings(idle_seconds=60, filler_after_ms=60_000)
    tpv = FakeTPV([True, True, _lead_body(), False, False])
    mute = ProtectedReads()
    speech = SpeechWatch()
    nova = _Nova()
    llm = _CountingLLM()
    sink = _Sink(speech)
    completed: list[int] = []
    pair = LLMContextAggregatorPair(
        LLMContext(),
        user_params=aggregator_params(mute, idle_seconds=settings.idle_seconds),
    )
    user = pair.user()
    holder: dict[str, object] = {}
    worker = PipelineWorker(
        Pipeline(
            [
                NovaFinalizeGate(nova, lambda: holder.get("flow")),
                IdFastPath(lambda: holder.get("flow")),
                user,
                FastPathGate(lambda: holder.get("flow")),
                llm,
                sink,
            ]
        ),
        params=PipelineParams(audio_in_sample_rate=8000, audio_out_sample_rate=8000),
        cancel_on_idle_timeout=False,
    )
    runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
    run = asyncio.create_task(runner.run())
    await runner.add_workers(worker)

    @user.event_handler("on_user_turn_stopped")
    async def on_stopped(_aggregator: object, _strategy: object, message: object) -> None:
        content = getattr(message, "content", None)
        completed.append(len(content) if isinstance(content, str) else 0)

    try:
        await _wait(sink, lambda: any(isinstance(frame, StartFrame) for frame in sink.frames))
        from pipecat.flows.manager import FlowManager

        flow = FlowManager(
            worker=worker,
            llm=object(),  # type: ignore[arg-type]
            context_aggregator=_Pair(user),
            transport=None,
        )
        speech.attach(worker)
        holder["flow"] = flow
        flow.state.update(
            call_sid="CA1",
            worker=worker,
            mute=mute,
            speech=speech,
            nova=nova,
            settings=settings,
            tpv=tpv,
            calls=MemoryCalls(),
            attempts={},
        )
        await flow.initialize(opening_node(settings))
        await _bot(worker, sink, started=True)
        await _bot(worker, sink, started=False)
        await _say(
            worker,
            sink,
            "161",
            lambda: flow.current_node == "agent_id" and _said(sink, ASK_AGENT),
        )
        assert ("client", 161) in tpv.calls
        await _bot(worker, sink, started=True)
        await _bot(worker, sink, started=False)
        await _say(
            worker,
            sink,
            "A1309",
            lambda: flow.current_node == "lead_reference" and _said(sink, ASK_LEAD),
        )
        assert ("agent", 161, "A1309") in tpv.calls
        await _bot(worker, sink, started=True)
        await _bot(worker, sink, started=False)
        before = len(sink.frames)
        await worker.queue_frames([ProposedUserStartedSpeakingFrame()])
        await _wait(
            sink,
            lambda: any(
                isinstance(frame, UserStartedSpeakingFrame) for frame in sink.frames[before:]
            ),
        )
        await worker.queue_frames(_turn("1010000000222")[1:])
        await asyncio.sleep(0.4)
        assert not any(call[0] == "lead" for call in tpv.calls)
        await _wait(
            sink,
            lambda: flow.current_node == "handover" and _said(sink, HANDOVER_LINE, before),
            limit=3,
        )
        assert ("lead", 161, "A1309", "1010000000222") in tpv.calls
        assert len(tpv.calls) <= 5
        assert flow.current_node == "handover"
        assert llm.runs == 0
        assert completed
        assert 0 not in completed
        assert nova.stops == 1
    finally:
        await runner.cancel()
        run.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run


def _turn(text: str) -> list[Frame]:
    return [
        ProposedUserStartedSpeakingFrame(),
        TranscriptionFrame(text=text, user_id="", timestamp="t", finalized=True),
        ProposedUserStoppedSpeakingFrame(),
    ]


def _said(sink: _Sink, text: str, start: int = 0) -> bool:
    return any(
        isinstance(frame, TTSSpeakFrame) and text in frame.text for frame in sink.frames[start:]
    )


async def _say(worker: PipelineWorker, sink: _Sink, text: str, ready: Callable[[], bool]) -> None:
    before = len(sink.frames)
    await worker.queue_frames([ProposedUserStartedSpeakingFrame()])
    await _wait(
        sink,
        lambda: any(isinstance(frame, UserStartedSpeakingFrame) for frame in sink.frames[before:]),
    )
    await worker.queue_frames(_turn(text)[1:])
    await _wait(sink, lambda: ready() or _said(sink, SILENCE_LINE, before))
    assert not _said(sink, SILENCE_LINE, before)


async def _bot(worker: PipelineWorker, sink: _Sink, *, started: bool) -> None:
    frame = BotStartedSpeakingFrame() if started else BotStoppedSpeakingFrame()
    before = len(sink.frames)
    await worker.queue_frame(frame)
    await _wait(sink, lambda: any(type(item) is type(frame) for item in sink.frames[before:]))


async def _wait(sink: _Sink, ready: Callable[[], bool], limit: float = 5) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while loop.time() < deadline:
        if ready():
            return
        sink.arrived.clear()
        if ready():
            return
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(sink.arrived.wait(), remaining)
    names = [type(frame).__name__ for frame in sink.frames]
    raise AssertionError(f"pipeline did not reach the expected frame; saw {names}")
