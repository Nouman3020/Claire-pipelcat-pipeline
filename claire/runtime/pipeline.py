"""One call's Pipecat pipeline. Patterns copied from reference/pipecat_1_18_patterns.py.

Checked against the installed pipecat 1.18 sources (not guessed):
`pipecat/services/deepgram/flux/stt.py`, `pipecat/services/google/llm.py`,
`pipecat/services/cartesia/tts.py`, `pipecat/turns/user_mute/always_user_mute_strategy.py`,
`pipecat/turns/user_turn_strategies.py` (`ExternalUserTurnStrategies`),
`pipecat/pipeline/worker.py`, `pipecat/workers/runner.py`, `pipecat/flows/manager.py`,
`pipecat/transports/websocket/fastapi.py` (empty `allowed_origins` allows a missing Origin),
`pipecat/frames/frames.py`, `pipecat/services/deepgram/stt.py`
(Nova-3 is a side connection, not a pipeline service).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.flows.manager import FlowManager
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    FunctionCallsStartedFrame,
    InterimTranscriptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMRunFrame,
    LLMTextFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregator,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.services.cartesia.tts import CartesiaTTSService
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService
from pipecat.services.google.llm import GoogleLLMService
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)
from pipecat.turns.user_mute import AlwaysUserMuteStrategy, FunctionCallUserMuteStrategy
from pipecat.turns.user_turn_strategies import ExternalUserTurnStrategies
from pipecat.utils.text.transforms import TextTransform
from pipecat.workers.runner import WorkerRunner

from claire.config import Settings
from claire.observability import log_turn, log_voice
from claire.runtime.id_fast import should_take_fast_path
from claire.runtime.node_ref import current_node
from claire.runtime.nova_id import (
    CALLER_SAMPLE_RATE,
    DeepgramNovaTransport,
    NovaFinalizeGate,
    NovaIdSession,
    NovaIdTap,
)
from claire.runtime.turn_clock import mark_decision, mark_llm_end, mark_llm_start, turn_metrics
from claire.runtime.turn_guard import fast_busy, spawn_fast
from claire.speech import pronounce

# Twilio native rate. Serializer and pipeline both use it, so the resampler is a no-op.
AUDIO_SAMPLE_RATE = CALLER_SAMPLE_RATE

# Patient end-of-turn while the rep reads IDs. Reference tune_stt uses the same values.
PATIENT_EOT = 0.85
IDLE_PROMPT = "Are you still there?"


async def _pronounce(text: str, _text_type: str) -> str:
    return pronounce(text)


# Run on every line Claire speaks, just before Cartesia (the context keeps the original text).
TTS_TRANSFORMS: list[tuple[str, TextTransform]] = [("*", _pronounce)]


class SpeechWatch:
    """Hear playback start/stop and caller silence breaks.

    Upstream bot frames and downstream user-stop frames are the events
    ``PipelineWorker`` already surfaces (`pipecat/pipeline/worker.py`,
    ``add_reached_upstream_filter`` / ``add_reached_downstream_filter``).
    Handlers never log frame text.
    """

    def __init__(self) -> None:
        self._reply_started = False
        self._reply_done = asyncio.Event()
        self._caller_spoke = False
        self._bot_speaking = False
        self._overlapped = False
        self._bot_started = asyncio.Event()

    def attach(self, worker: PipelineWorker) -> None:
        worker.add_reached_upstream_filter((BotStartedSpeakingFrame, BotStoppedSpeakingFrame))
        worker.add_reached_downstream_filter(
            (UserStoppedSpeakingFrame, ProposedUserStartedSpeakingFrame)
        )

        @worker.event_handler("on_frame_reached_upstream")
        async def on_upstream(_worker: object, frame: Frame) -> None:
            if isinstance(frame, BotStartedSpeakingFrame):
                self._bot_speaking = True
                self.mark_started()
            elif isinstance(frame, BotStoppedSpeakingFrame):
                self._bot_speaking = False
                if self._reply_started:
                    self._reply_done.set()
                    self._reply_started = False

        @worker.event_handler("on_frame_reached_downstream")
        async def on_downstream(_worker: object, frame: Frame) -> None:
            if isinstance(frame, ProposedUserStartedSpeakingFrame) and self._bot_speaking:
                self._overlapped = True
            elif isinstance(frame, UserStoppedSpeakingFrame):
                self._caller_spoke = True
                if self._bot_speaking:
                    self._overlapped = True

    def arm_reply(self) -> None:
        self._reply_started = False
        self._reply_done.clear()

    def arm_watch(self) -> None:
        """Ignore speech that already started. The watchdog waits for the next one."""
        self._bot_started.clear()

    def mark_started(self) -> None:
        self._reply_started = True
        self._bot_started.set()

    def bot_has_started(self) -> bool:
        return self._bot_started.is_set()

    async def wait_for_reply(self, limit: float) -> None:
        try:
            await asyncio.wait_for(self._reply_done.wait(), limit)
        except TimeoutError:
            return

    def take_caller_spoke(self) -> bool:
        spoke = self._caller_spoke
        self._caller_spoke = False
        return spoke

    def take_overlap(self) -> bool:
        """True once if the caller talked while a protected line was playing."""
        overlapped = self._overlapped
        self._overlapped = False
        return overlapped


def idle_prompt_allowed(state: dict[str, object]) -> bool:
    """No re-prompt while checking, holding, handing over, or already finished."""
    return not (
        state.get("checking")
        or state.get("ended")
        or state.get("closed")
        or state.get("holding")
        or state.get("handover_wait")
    )


class ProtectedReads(AlwaysUserMuteStrategy):
    """Mute the caller only while the bot speaks AND protected is True.

    `process_frame` matches `AlwaysUserMuteStrategy.process_frame` in
    `pipecat/turns/user_mute/always_user_mute_strategy.py` (frame only, no direction).
    `clear_after_speech` drops protection on the next BotStoppedSpeakingFrame so
    only the opening utterance is barge-in safe.
    """

    def __init__(self) -> None:
        super().__init__()
        self.protected = False
        self.clear_after_speech = False

    async def process_frame(self, frame: Frame) -> bool:
        muted = await super().process_frame(frame)
        if self.clear_after_speech and isinstance(frame, BotStoppedSpeakingFrame):
            self.protected = False
            self.clear_after_speech = False
        return muted and self.protected

    @property
    def holding(self) -> bool:
        """True only while a protected line is actually being spoken."""
        return self.protected and self._bot_speaking


class FunctionMute(FunctionCallUserMuteStrategy):
    """Function-call mute with a readable active flag for diagnostics."""

    @property
    def active(self) -> bool:
        return bool(self._function_call_in_progress)


def mute_reason(mute: ProtectedReads, calls: FunctionMute) -> str:
    """Why the caller is muted, or ``none``. Never includes speech."""
    reasons: list[str] = []
    if mute.holding:
        reasons.append("protected_read")
    if calls.active:
        reasons.append("function_call")
    return "+".join(reasons) if reasons else "none"


def note_voice_frame(call_sid: str, frame: Frame) -> None:
    """DEBUG counts for frames that arrive before the mute. No words."""
    if isinstance(frame, ProposedUserStartedSpeakingFrame):
        log_voice(call_sid, "user_started")
    elif isinstance(frame, ProposedUserStoppedSpeakingFrame):
        log_voice(call_sid, "user_stopped")
    elif isinstance(frame, (TranscriptionFrame, InterimTranscriptionFrame)):
        log_voice(call_sid, "transcript", chars=len(frame.text or ""))


def note_llm_frame(call_sid: str, frame: Frame, node: str) -> None:
    """DEBUG LLM start and tool name. Context text is never written."""
    if isinstance(frame, LLMContextFrame) and not frame.speculation:
        log_voice(call_sid, "llm_run", node=node)
    elif isinstance(frame, LLMRunFrame):
        log_voice(call_sid, "llm_run", node=node)
    elif isinstance(frame, FunctionCallsStartedFrame):
        for call in frame.function_calls:
            log_voice(call_sid, "tool", name=call.function_name)


class VoiceTrace(FrameProcessor):
    """Log Flux proposals and transcript length before the user aggregator."""

    def __init__(self, call_sid: str) -> None:
        super().__init__()
        self._call_sid = call_sid

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        note_voice_frame(self._call_sid, frame)
        await self.push_frame(frame, direction)


class LlmTrace(FrameProcessor):
    """Log an LLM run's node name, and tool names, with no arguments."""

    def __init__(
        self,
        call_sid: str,
        node_name: Callable[[], str],
        flow_getter: Callable[[], FlowManager | None],
    ) -> None:
        super().__init__()
        self._call_sid = call_sid
        self._node_name = node_name
        self._flow_getter = flow_getter

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        note_llm_frame(self._call_sid, frame, self._node_name())
        flow = self._flow_getter()
        if flow is not None:
            if isinstance(frame, (LLMContextFrame, LLMRunFrame)):
                if not isinstance(frame, LLMContextFrame) or not frame.speculation:
                    mark_llm_start(flow)
            elif isinstance(frame, LLMFullResponseEndFrame):
                mark_llm_end(flow)
        await self.push_frame(frame, direction)


class IdFastPath(FrameProcessor):
    """Mark an ID-shaped turn. The transcript and the turn-stop frames still pass."""

    def __init__(self, flow_getter: Callable[[], FlowManager | None]) -> None:
        super().__init__()
        self._flow_getter = flow_getter

    def _flow(self) -> FlowManager | None:
        getter = self._flow_getter
        return getter() if callable(getter) else getter

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if (
            direction == FrameDirection.DOWNSTREAM
            and isinstance(frame, TranscriptionFrame)
            and frame.finalized
        ):
            flow = self._flow()
            kind = _turn_kind(flow, frame.text or "")
            if flow is not None and kind:
                _claim_turn(flow, kind, frame.text or "")
        await self.push_frame(frame, direction)


class FastPathGate(FrameProcessor):
    """Drop the LLM run for a claimed turn, after the aggregator has closed it."""

    def __init__(self, flow_getter: Callable[[], FlowManager | None]) -> None:
        super().__init__()
        self._flow_getter = flow_getter

    def _flow(self) -> FlowManager | None:
        getter = self._flow_getter
        return getter() if callable(getter) else getter

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        flow = self._flow()
        if (
            flow is not None
            and direction == FrameDirection.DOWNSTREAM
            and isinstance(frame, (LLMContextFrame, LLMRunFrame))
            and flow.state.get("suppress_llm")
        ):
            speculation = isinstance(frame, LLMContextFrame) and frame.speculation
            if not speculation and flow.state.pop("fast_claimed", False):
                kind = flow.state.pop("fast_kind", "")
                flow.state["suppress_llm"] = False
                if isinstance(kind, str) and kind:
                    spawn_fast(flow, kind)
            elif not speculation:
                flow.state["suppress_llm"] = False
            return
        await self.push_frame(frame, direction)


def _claim_turn(flow: FlowManager, kind: str, text: str) -> None:
    flow.state["last_transcript"] = text
    mark_decision(flow)
    fast = kind == "yesno" or should_take_fast_path(text)
    if fast_busy(flow):
        # Keep the running task. This speech is the next turn.
        # A lead hold still joins when that next turn is submitted.
        flow.state["deferred_transcript"] = text
        flow.state["suppress_llm"] = True
        flow.state["llm_skipped"] = fast
        return
    if fast:
        flow.state["fast_kind"] = kind
        flow.state["fast_claimed"] = True
        flow.state["suppress_llm"] = True
        flow.state["llm_skipped"] = True
        return
    flow.state["fast_claimed"] = False
    flow.state["suppress_llm"] = False
    flow.state["llm_skipped"] = False


def _turn_kind(flow: FlowManager | None, text: str) -> str:
    if flow is None:
        return ""
    from claire.runtime.nova_id import KIND_FOR_NODE

    node = current_node(flow)
    rep = KIND_FOR_NODE.get(node, "")
    if rep:
        return rep
    from claire.runtime.customer_stage import fast_kind

    return fast_kind(node, text)


_CAPTURE_SPEECH = frozenset({"opening", "client_id", "agent_id", "lead_reference", "handover"})
_CAPTURE_RECOVER = frozenset({"opening", "client_id", "agent_id", "lead_reference"})


class CaptureSpeechGate(FrameProcessor):
    """Drop LLM speech in capture nodes. Code speaks, including after a silent run.

    Checked `pipecat/services/tts_service.py`: TTS skips `LLMTextFrame` and the
    full-response start/end frames when `skip_tts` is true. `TTSSpeakFrame` is
    independent, so a code line still plays. `FunctionCallsStartedFrame` is a
    system frame (`pipecat/services/llm_service.py` `broadcast_frame`) and can
    overtake the queued start frame, so tools are counted from one end to the next.
    """

    def __init__(self, flow_getter: Callable[[], FlowManager | None]) -> None:
        super().__init__()
        self._flow_getter = flow_getter
        # Tool calls seen since the last response ended. FunctionCallsStartedFrame is a
        # system frame and can overtake the queued LLMFullResponseStartFrame, so the
        # count is not reset at Start.
        self._tools_since_end = 0
        self._open = False
        self._recover_tasks: set[asyncio.Task[None]] = set()

    def _node(self) -> str:
        flow = self._flow_getter()
        if flow is None:
            return ""
        return current_node(flow)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        node = self._node()
        if isinstance(frame, LLMFullResponseStartFrame):
            self._open = True
        elif isinstance(frame, FunctionCallsStartedFrame):
            self._tools_since_end += len(frame.function_calls)
        elif isinstance(frame, LLMFullResponseEndFrame) and self._open:
            self._open = False
            silent = self._tools_since_end == 0
            self._tools_since_end = 0
            if silent and (node in _CAPTURE_RECOVER or node.startswith("customer_")):
                flow = self._flow_getter()
                if flow is not None:
                    if node in _CAPTURE_RECOVER:
                        from claire.runtime.rep_stage import recover_capture_silence

                        recover = recover_capture_silence(flow, node)
                    else:
                        from claire.runtime.customer_stage import recover_customer_silence

                        recover = recover_customer_silence(flow)
                    # Not awaited here: a transition waits for a frame this task must still process.
                    task = asyncio.create_task(recover)
                    self._recover_tasks.add(task)
                    task.add_done_callback(self._recover_tasks.discard)
        if (node in _CAPTURE_SPEECH or node.startswith("customer_")) and isinstance(
            frame, (LLMTextFrame, LLMFullResponseStartFrame, LLMFullResponseEndFrame)
        ):
            frame.skip_tts = True
        await self.push_frame(frame, direction)


class TurnLatency(FrameProcessor):
    """Log user-stop to first TTS audio. Never logs frame text."""

    def __init__(self, call_sid: str, flow_getter: Callable[[], FlowManager | None]) -> None:
        super().__init__()
        self._call_sid = call_sid
        self._flow_getter = flow_getter
        self._stopped_at: float | None = None
        self._logged = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, UserStoppedSpeakingFrame):
            self._stopped_at = time.monotonic()
            self._logged = False
        elif isinstance(frame, TTSAudioRawFrame) and not self._logged:
            flow = self._flow_getter()
            stopped = self._stopped_at
            if flow is not None:
                clock = flow.state.get("turn_clock")
                if isinstance(clock, dict) and isinstance(clock.get("stopped_at"), float):
                    stopped = clock["stopped_at"]
            if isinstance(stopped, float):
                elapsed_ms = max(0, int((time.monotonic() - stopped) * 1000))
                stage = "customer" if current_node(flow).startswith("customer_") else "rep"
                log_turn(self._call_sid, stage, turn_metrics(flow, to_first_audio_ms=elapsed_ms))
                self._logged = True
                self._stopped_at = None
                if flow is not None:
                    flow.state.pop("turn_clock", None)
        await self.push_frame(frame, direction)


@dataclass
class CallRuntime:
    """The objects one media socket needs. The LLM does not own the flow."""

    transport: FastAPIWebsocketTransport
    stt: DeepgramFluxSTTService
    llm: GoogleLLMService
    tts: CartesiaTTSService
    mute: ProtectedReads
    aggregators: LLMContextAggregatorPair
    worker: PipelineWorker
    runner: WorkerRunner
    flow: FlowManager
    call_sid: str


def aggregator_params(
    mute: ProtectedReads,
    *,
    idle_seconds: float,
    function_mute: FunctionMute | None = None,
) -> LLMUserAggregatorParams:
    """User-side turn settings. Flux proposals own the turn.

    Checked `pipecat/processors/aggregators/llm_response_universal.py`
    (`LLMUserAggregatorParams`) and `pipecat/turns/user_turn_strategies.py`
    (`ExternalUserTurnStrategies`). The default strategies listen for local
    VAD and a finalized transcript, and they ignore Flux
    `ProposedUserStarted/StoppedSpeakingFrame`. Protected lines stay
    uninterruptible only while `ProtectedReads` is holding.
    """
    calls = function_mute if function_mute is not None else FunctionMute()
    return LLMUserAggregatorParams(
        vad_analyzer=SileroVADAnalyzer(),
        user_turn_strategies=ExternalUserTurnStrategies(enable_interruptions=True),
        user_mute_strategies=[mute, calls],
        user_idle_timeout=idle_seconds,
    )


def attach_turn_events(
    user_agg: LLMUserAggregator,
    flow: FlowManager,
    worker: PipelineWorker,
    call_sid: str,
) -> None:
    """Idle re-prompt and the stored transcript. Tests attach the same handlers."""

    @user_agg.event_handler("on_user_turn_idle")
    async def on_idle(_aggregator: object) -> None:
        if not idle_prompt_allowed(flow.state):
            return
        await worker.queue_frames([TTSSpeakFrame(text=IDLE_PROMPT)])

    @user_agg.event_handler("on_user_turn_stopped")
    async def on_turn_stopped(_aggregator: object, _strategy: object, message: object) -> None:
        content = getattr(message, "content", None)
        # An empty timeout must not wipe the transcript the fast path already stored.
        if isinstance(content, str) and content:
            flow.state["last_transcript"] = content
        log_voice(
            call_sid,
            "user_turn_completed",
            chars=len(content) if isinstance(content, str) else 0,
        )


def build_runtime(
    websocket: object,
    call_sid: str,
    stream_sid: str,
    settings: Settings,
) -> CallRuntime:
    """Build STT, LLM, TTS, mute, aggregators, worker, runner and FlowManager."""
    serializer = TwilioFrameSerializer(
        stream_sid=stream_sid,
        call_sid=call_sid,
        account_sid=settings.twilio_account_sid,
        auth_token=settings.twilio_auth_token.get_secret_value(),
    )
    # Empty allow-list means allow all. Twilio's media socket sends no Origin.
    # fastapi.py rejects a missing Origin when allowed_origins is non-empty.
    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            serializer=serializer,
            allowed_origins=[],
        ),
    )
    stt = DeepgramFluxSTTService(
        api_key=settings.deepgram_api_key.get_secret_value(),
        settings=DeepgramFluxSTTService.Settings(
            numerals=True,
            keyterm=["Claire"],
            eot_threshold=PATIENT_EOT,
        ),
    )
    from claire.runtime.rep_stage import ROLE

    llm = GoogleLLMService(
        api_key=settings.google_api_key.get_secret_value(),
        settings=GoogleLLMService.Settings(
            model=settings.google_model,
            system_instruction=ROLE,
        ),
    )
    tts = CartesiaTTSService(
        api_key=settings.cartesia_api_key.get_secret_value(),
        settings=CartesiaTTSService.Settings(voice=settings.cartesia_voice_id),
        text_transforms=TTS_TRANSFORMS,
    )
    mute = ProtectedReads()
    calls = FunctionMute()
    current: dict[str, FlowManager | None] = {"flow": None}
    aggregators = LLMContextAggregatorPair(
        LLMContext(),
        user_params=aggregator_params(
            mute,
            idle_seconds=settings.idle_seconds,
            function_mute=calls,
        ),
    )
    user_agg, assistant_agg = aggregators.user(), aggregators.assistant()
    nova = NovaIdSession(
        DeepgramNovaTransport(settings.deepgram_api_key.get_secret_value()),
        call_sid=call_sid,
    )

    def node_name() -> str:
        flow_now = current["flow"]
        if flow_now is None:
            return ""
        return current_node(flow_now)

    pipeline = Pipeline(
        [
            transport.input(),
            NovaIdTap(nova),
            stt,
            NovaFinalizeGate(nova, lambda: current["flow"]),
            IdFastPath(lambda: current["flow"]),
            VoiceTrace(call_sid),
            user_agg,
            FastPathGate(lambda: current["flow"]),
            LlmTrace(call_sid, node_name, lambda: current["flow"]),
            llm,
            CaptureSpeechGate(lambda: current["flow"]),
            tts,
            TurnLatency(call_sid, lambda: current["flow"]),
            transport.output(),
            assistant_agg,
        ]
    )
    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(
            enable_metrics=True,
            audio_in_sample_rate=AUDIO_SAMPLE_RATE,
            audio_out_sample_rate=AUDIO_SAMPLE_RATE,
        ),
    )
    # Do not take SIGINT/SIGTERM; uvicorn owns process shutdown.
    # handle_sigterm defaults False (pipecat/workers/runner.py); set it anyway.
    runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
    flow = FlowManager(
        worker=worker,
        llm=llm,
        context_aggregator=aggregators,
        transport=transport,
    )
    speech = SpeechWatch()
    speech.attach(worker)
    current["flow"] = flow
    flow.state.update(
        call_sid=call_sid,
        worker=worker,
        mute=mute,
        speech=speech,
        nova=nova,
    )

    attach_turn_events(user_agg, flow, worker, call_sid)

    @user_agg.event_handler("on_user_mute_started")
    async def on_mute_started(_aggregator: object) -> None:
        log_voice(call_sid, "mute_on", reason=mute_reason(mute, calls))

    @user_agg.event_handler("on_user_mute_stopped")
    async def on_mute_stopped(_aggregator: object) -> None:
        log_voice(call_sid, "mute_off", reason=mute_reason(mute, calls))

    return CallRuntime(
        transport=transport,
        stt=stt,
        llm=llm,
        tts=tts,
        mute=mute,
        aggregators=aggregators,
        worker=worker,
        runner=runner,
        flow=flow,
        call_sid=call_sid,
    )
