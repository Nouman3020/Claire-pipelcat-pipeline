"""Smoke pipeline for one media socket. Phase 5 replaces this body.

Checked against the installed pipecat 1.18 sources (not guessed):
`pipecat/runner/utils.py` (`parse_telephony_websocket` caches on the websocket),
`pipecat/serializers/twilio.py`, `pipecat/transports/websocket/fastapi.py`,
`pipecat/services/deepgram/flux/stt.py`, `pipecat/services/google/llm.py`,
`pipecat/services/cartesia/tts.py`, `pipecat/pipeline/worker.py`,
`pipecat/workers/runner.py`, `pipecat/frames/frames.py`.
"""

from __future__ import annotations

import time

from fastapi import WebSocket
from loguru import logger
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import (
    Frame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.services.cartesia.tts import CartesiaTTSService
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService
from pipecat.services.google.llm import GoogleLLMService
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)
from pipecat.workers.runner import WorkerRunner

from claire.observability import log_turn, redact
from claire.server.state import CallDeps

SMOKE_SYSTEM_PROMPT = "You are Claire, a phone assistant in test mode. Reply in one short sentence."


class TurnLatency(FrameProcessor):
    """Log user-stop to first TTS audio. Never logs frame text."""

    def __init__(self, call_sid: str) -> None:
        super().__init__()
        self._call_sid = call_sid
        self._stopped_at: float | None = None

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, UserStoppedSpeakingFrame):
            self._stopped_at = time.monotonic()
        elif isinstance(frame, TTSAudioRawFrame) and self._stopped_at is not None:
            elapsed_ms = int((time.monotonic() - self._stopped_at) * 1000)
            self._stopped_at = None
            log_turn(self._call_sid, "smoke", {"total_ms": elapsed_ms})
        await self.push_frame(frame, direction)


def _close_quietly(websocket: WebSocket):
    return websocket.close()


async def run_call(websocket: WebSocket, call_sid: str, deps: CallDeps) -> None:
    """Speak the opening line, then answer each turn in one sentence. No tools, no TPV."""
    settings = deps.settings
    try:
        _transport_type, call_data = await parse_telephony_websocket(websocket)
        stream_sid = call_data.stream_id
        if not isinstance(stream_sid, str) or not stream_sid:
            logger.bind(call_sid=call_sid).error("media stream id missing")
            await _close_quietly(websocket)
            return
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
            settings=DeepgramFluxSTTService.Settings(numerals=True),
        )
        llm = GoogleLLMService(
            api_key=settings.google_api_key.get_secret_value(),
            settings=GoogleLLMService.Settings(
                model=settings.google_model,
                system_instruction=SMOKE_SYSTEM_PROMPT,
            ),
        )
        tts = CartesiaTTSService(
            api_key=settings.cartesia_api_key.get_secret_value(),
            settings=CartesiaTTSService.Settings(voice=settings.cartesia_voice_id),
        )
        context = LLMContext([{"role": "system", "content": SMOKE_SYSTEM_PROMPT}])
        aggregators = LLMContextAggregatorPair(
            context,
            user_params=LLMUserAggregatorParams(
                vad_analyzer=SileroVADAnalyzer(),
                user_idle_timeout=settings.idle_seconds,
            ),
        )
        user_agg, assistant_agg = aggregators.user(), aggregators.assistant()
        pipeline = Pipeline(
            [
                transport.input(),
                stt,
                user_agg,
                llm,
                tts,
                TurnLatency(call_sid),
                transport.output(),
                assistant_agg,
            ]
        )
        worker = PipelineWorker(
            pipeline,
            params=PipelineParams(
                enable_metrics=True,
                audio_in_sample_rate=8000,
                audio_out_sample_rate=8000,
            ),
        )
        # Do not take SIGINT/SIGTERM; uvicorn owns process shutdown.
        runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)

        @transport.event_handler("on_client_connected")
        async def on_connected(_transport: object, _client: object) -> None:
            await worker.queue_frames([TTSSpeakFrame(text=settings.opening_text)])

        @transport.event_handler("on_client_disconnected")
        async def on_disconnected(_transport: object, _client: object) -> None:
            await runner.cancel()

        await runner.add_workers(worker)
        await runner.run()
    except Exception as exc:
        logger.bind(call_sid=call_sid).error(
            "smoke pipeline failed: {}",
            redact(f"{type(exc).__name__}: {exc}"),
        )
    finally:
        try:
            await _close_quietly(websocket)
        except Exception:
            logger.bind(call_sid=call_sid).info("media socket already closed")
