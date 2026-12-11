"""Flux turns reach the LLM only after a protected read ends. No network."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

import pytest
from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    DataFrame,
    Frame,
    InterruptionFrame,
    LLMContextFrame,
    LLMRunFrame,
    LLMSetToolsFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    StartFrame,
    STTUpdateSettingsFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService
from pipecat.turns.user_turn_strategies import ExternalUserTurnStrategies
from pipecat.workers.runner import WorkerRunner

from claire.config import Settings
from claire.observability import setup_logging
from claire.runtime.pipeline import (
    FunctionMute,
    ProtectedReads,
    aggregator_params,
    mute_reason,
    note_llm_frame,
    note_voice_frame,
)
from claire.runtime.rep_stage import opening_line, opening_node, tune_stt
from tests.unit.test_config import _settings


@dataclass
class Probe(DataFrame):
    token: str


class Sink(FrameProcessor):
    def __init__(self) -> None:
        super().__init__()
        self.frames: list[Frame] = []
        self.arrived = asyncio.Event()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        self.frames.append(frame)
        self.arrived.set()
        await self.push_frame(frame, direction)


class Harness:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.mute = ProtectedReads()
        self.sink = Sink()
        pair = LLMContextAggregatorPair(
            LLMContext(),
            user_params=aggregator_params(self.mute, idle_seconds=settings.idle_seconds),
        )
        self.user = pair.user()
        self.worker = PipelineWorker(
            Pipeline([self.user, self.sink]),
            params=PipelineParams(audio_in_sample_rate=8000, audio_out_sample_rate=8000),
            cancel_on_idle_timeout=False,
        )
        self.runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
        self.flow = None

    async def start(self) -> None:
        from pipecat.flows.manager import FlowManager

        await self.runner.add_workers(self.worker)
        self._run = asyncio.create_task(self.runner.run())
        await self._wait(lambda: any(isinstance(frame, StartFrame) for frame in self.sink.frames))
        # FlowManager only calls user() while installing the node. No live LLM.
        self.flow = FlowManager(
            worker=self.worker,
            llm=object(),  # type: ignore[arg-type]
            context_aggregator=_Pair(self.user),
            transport=None,
        )
        self.flow.state.update(worker=self.worker, mute=self.mute)
        await self.flow.initialize(opening_node(self.settings))
        spoken = opening_line(self.settings)

        def opening_ready() -> bool:
            said = any(
                isinstance(frame, TTSSpeakFrame) and frame.text == spoken
                for frame in self.sink.frames
            )
            tools = any(isinstance(frame, LLMSetToolsFrame) for frame in self.sink.frames)
            return said and tools

        await self._wait(opening_ready)

    async def bot_started(self) -> None:
        before = len(self.sink.frames)
        await self.worker.queue_frame(BotStartedSpeakingFrame())
        await self._wait(
            lambda: any(
                isinstance(frame, BotStartedSpeakingFrame) for frame in self.sink.frames[before:]
            )
        )

    async def bot_stopped(self) -> None:
        before = len(self.sink.frames)
        await self.worker.queue_frame(BotStoppedSpeakingFrame())
        await self._wait(
            lambda: any(
                isinstance(frame, BotStoppedSpeakingFrame) for frame in self.sink.frames[before:]
            )
        )

    async def until(
        self,
        frames: list[Frame],
        ready: Callable[[list[Frame]], bool],
        limit: float = 5,
    ) -> list[Frame]:
        before = len(self.sink.frames)
        await self.worker.queue_frames(frames)
        await self._wait(lambda: ready(self.sink.frames[before:]), limit)
        return self.sink.frames[before:]

    async def close(self) -> None:
        await self.runner.cancel()
        self._run.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._run

    async def _wait(self, ready: Callable[[], bool], limit: float = 5) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + limit
        while loop.time() < deadline:
            if ready():
                return
            self.sink.arrived.clear()
            if ready():
                return
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.sink.arrived.wait(), remaining)
        names = _names(self.sink.frames)
        raise AssertionError(f"pipeline did not reach the expected frame; saw {names}")


class _Pair:
    def __init__(self, user: object) -> None:
        self._user = user

    def user(self) -> object:
        return self._user

    def assistant(self) -> object:
        return self._user


def _names(frames: list[Frame]) -> list[str]:
    return [type(frame).__name__ for frame in frames]


def _tool_names(frame: LLMContextFrame) -> set[str]:
    tools = frame.context.tools
    standard = getattr(tools, "standard_tools", None)
    if not standard:
        return set()
    return {tool.name for tool in standard}


def _llm_frames(frames: list[Frame]) -> list[LLMContextFrame]:
    return [
        frame for frame in frames if isinstance(frame, LLMContextFrame) and not frame.speculation
    ]


def _interruptions(frames: list[Frame]) -> list[InterruptionFrame]:
    return [frame for frame in frames if isinstance(frame, InterruptionFrame)]


@contextlib.asynccontextmanager
async def _call(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Harness]:
    harness = Harness(_settings(monkeypatch, IDLE_SECONDS="30"))
    await harness.start()
    try:
        yield harness
    finally:
        await harness.close()


def _transcript() -> TranscriptionFrame:
    return TranscriptionFrame(text="ready", user_id="", timestamp="t", finalized=True)


async def test_flux_turn_during_opening_is_not_heard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _call(monkeypatch) as harness:
        await harness.bot_started()
        frames = await harness.until(
            [
                ProposedUserStartedSpeakingFrame(),
                _transcript(),
                ProposedUserStoppedSpeakingFrame(),
                Probe(token="during-opening"),
            ],
            lambda seen: any(
                isinstance(frame, Probe) and frame.token == "during-opening" for frame in seen
            ),
        )
        assert not _llm_frames(frames)
        assert not _interruptions(frames)


async def test_flux_turn_after_opening_invokes_client_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _call(monkeypatch) as harness:
        await harness.bot_started()
        await harness.bot_stopped()
        assert not harness.mute.holding
        await harness.until(
            [ProposedUserStartedSpeakingFrame()],
            lambda seen: any(isinstance(frame, UserStartedSpeakingFrame) for frame in seen),
        )
        frames = await harness.until(
            [_transcript(), ProposedUserStoppedSpeakingFrame()],
            lambda seen: bool(_llm_frames(seen)),
        )
        names = _tool_names(_llm_frames(frames)[0])
        assert names == {"clarify", "hold_on", "end_call_request"}


async def test_flux_turn_interrupts_unprotected_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _call(monkeypatch) as harness:
        await harness.bot_started()
        await harness.bot_stopped()
        await harness.bot_started()
        assert not harness.mute.protected
        started = await harness.until(
            [ProposedUserStartedSpeakingFrame()],
            lambda seen: bool(_interruptions(seen)),
        )
        assert not _llm_frames(started)
        finished = await harness.until(
            [_transcript(), ProposedUserStoppedSpeakingFrame()],
            lambda seen: bool(_llm_frames(seen)),
        )
        assert _llm_frames(finished)


def test_aggregator_uses_external_flux_strategies() -> None:
    params = aggregator_params(ProtectedReads(), idle_seconds=30)
    strategies = params.user_turn_strategies
    assert isinstance(strategies, ExternalUserTurnStrategies)
    assert strategies.enable_interruptions is True


def test_mute_reason_names_the_strategy_not_the_words() -> None:
    mute = ProtectedReads()
    calls = FunctionMute()
    assert mute_reason(mute, calls) == "none"
    mute.protected = True
    mute._bot_speaking = True
    assert mute_reason(mute, calls) == "protected_read"
    calls._function_call_in_progress.add("tool-1")
    assert mute_reason(mute, calls) == "protected_read+function_call"


def test_voice_notes_never_include_words(capsys: pytest.CaptureFixture[str]) -> None:
    root = logging.getLogger()
    old_handlers = root.handlers[:]
    old_level = root.level
    setup_logging(level="DEBUG", log_format="pretty", stderr_is_tty=False)
    try:
        secret = "client id spoken here"
        note_voice_frame(
            "CA123",
            TranscriptionFrame(text=secret, user_id="", timestamp="t", finalized=True),
        )
        note_llm_frame("CA123", LLMRunFrame(), "opening")
        logged = capsys.readouterr().err
    finally:
        logger.remove()
        root.handlers[:] = old_handlers
        root.setLevel(old_level)
    assert secret not in logged
    assert "chars" in logged
    assert "opening" in logged
    assert "llm_run" in logged


async def test_tune_stt_does_not_reconnect_flux() -> None:
    captured: list[object] = []

    class _Worker:
        async def queue_frame(self, frame: object) -> None:
            captured.append(frame)

    await tune_stt(type("FM", (), {"state": {"worker": _Worker()}})(), ["Client"], True)
    assert captured
    frame = captured[0]
    assert isinstance(frame, STTUpdateSettingsFrame)
    changed = set(frame.delta.given_fields())
    assert changed <= {"eot_threshold", "keyterm"}
    assert changed.isdisjoint(DeepgramFluxSTTService._CONNECTION_FIELDS)
