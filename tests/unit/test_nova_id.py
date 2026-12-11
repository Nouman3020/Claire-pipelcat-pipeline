"""Nova-3 is a side recognizer. Flux remains the only turn authority."""

from __future__ import annotations

import asyncio

import pytest
from pipecat.frames.frames import InputAudioRawFrame, TranscriptionFrame
from pipecat.processors.frame_processor import FrameDirection
from pipecat.utils.time import time_now_iso8601

from claire.runtime.nova_id import (
    NOVA_FINALIZE_TIMEOUT_S,
    NovaFinalizeGate,
    NovaIdSession,
    NovaIdTap,
)


class _FakeTransport:
    def __init__(self) -> None:
        self.opened = 0
        self.closed = 0
        self.audio: list[bytes] = []
        self.finalizes = 0
        self.handler = None
        self.delay = 0.0
        self.final: tuple[str, float] | None = None
        self._late_task: asyncio.Task[None] | None = None

    async def open(self) -> None:
        self.opened += 1

    async def close(self) -> None:
        self.closed += 1
        if self._late_task is not None and not self._late_task.done():
            self._late_task.cancel()

    async def send_audio(self, audio: bytes, sample_rate: int) -> None:
        self.audio.append(audio)

    def on_final(self, handler) -> None:
        self.handler = handler

    async def finalize(self) -> None:
        self.finalizes += 1
        if self.final is None or self.handler is None:
            return
        if self.delay:
            self._late_task = asyncio.create_task(self._late())
            return
        await self.handler(*self.final)

    async def _late(self) -> None:
        await asyncio.sleep(self.delay)
        if self.handler is not None and self.final is not None:
            await self.handler(*self.final)


class _Sink:
    def __init__(self) -> None:
        self.frames: list[object] = []

    async def queue_frame(self, frame: object, direction=None, callback=None) -> None:
        self.frames.append(frame)


class _Flow:
    def __init__(self, node: str) -> None:
        self.current_node = node
        self.state: dict = {}


def test_caller_audio_stays_at_twilio_8khz() -> None:
    from pipecat.serializers.twilio import TwilioFrameSerializer

    from claire.runtime.pipeline import AUDIO_SAMPLE_RATE

    assert AUDIO_SAMPLE_RATE == 8000
    assert TwilioFrameSerializer.InputParams().audio_in_sample_rate == 8000


def test_nova_service_uses_8khz_linear16_numerals_and_smart_format() -> None:
    from claire.runtime.nova_id import build_nova_service

    service = build_nova_service("test-key")

    assert service._sample_rate == 8000
    assert service._encoding == "linear16"
    assert service._settings.model == "nova-3-general"
    assert service._settings.numerals is True
    assert service._settings.smart_format is True


@pytest.mark.asyncio
async def test_finalize_waits_at_most_800ms_and_reports_late() -> None:
    transport = _FakeTransport()
    transport.delay = NOVA_FINALIZE_TIMEOUT_S + 0.3
    transport.final = ("1010000000222", 0.8)
    session = NovaIdSession(transport)
    await session.start("lead_reference")

    started = asyncio.get_running_loop().time()
    hearing = await session.finalize("lead")
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < NOVA_FINALIZE_TIMEOUT_S + 0.25
    assert hearing["nova_late"] is True
    assert hearing["nova_text"] == ""
    assert hearing["nova_finalize_ms"] >= 800
    await session.stop()


@pytest.mark.asyncio
async def test_connection_closes_when_the_node_changes_and_when_the_call_ends() -> None:
    transport = _FakeTransport()
    session = NovaIdSession(transport)
    await session.start("client_id")
    await session.start("agent_id")

    assert transport.opened == 2
    assert transport.closed == 1

    await session.stop()
    await session.stop()
    assert transport.closed == 2


@pytest.mark.asyncio
async def test_tap_forwards_8khz_audio_and_the_gate_stashes_the_hearing() -> None:
    transport = _FakeTransport()
    transport.final = ("101", 0.7)
    session = NovaIdSession(transport)
    await session.start("client_id")
    flow = _Flow("client_id")
    tap = NovaIdTap(session)
    gate = NovaFinalizeGate(session, flow)
    sink = _Sink()
    tap.link(sink)
    gate.link(sink)

    frame = InputAudioRawFrame(audio=b"\x01\x02", sample_rate=8000, num_channels=1)
    await tap.process_frame(frame, FrameDirection.DOWNSTREAM)
    transcript = TranscriptionFrame(
        text="one zero one", user_id="", timestamp=time_now_iso8601(), finalized=True
    )
    await gate.process_frame(transcript, FrameDirection.DOWNSTREAM)

    assert transport.audio == [b"\x01\x02"]
    assert sink.frames[0] is frame
    assert flow.state["id_hearing"]["nova_text"] == "101"
    assert flow.state["id_hearing"]["nova_late"] is False
    assert "nova_finalize_ms" in flow.state["id_hearing"]
    await session.stop()


@pytest.mark.asyncio
async def test_close_stops_nova_when_the_call_ends() -> None:
    from types import SimpleNamespace

    from claire.runtime.close import close_from_flow

    transport = _FakeTransport()
    session = NovaIdSession(transport)
    await session.start("lead_reference")
    flow = SimpleNamespace(state={"nova": session, "call_sid": "CA1"})
    assert await close_from_flow(flow, flag="caller_hangup") is False
    assert transport.closed == 1
    assert session.open is False


@pytest.mark.asyncio
async def test_recorded_v1_sequence_keeps_the_final_already_received() -> None:
    import json
    from pathlib import Path

    from deepgram.listen.v1.types import ListenV1Results

    from claire.runtime.nova_id import NovaCapture

    raw = json.loads(
        (Path(__file__).parents[1] / "fixtures" / "deepgram_nova_v1_sequence.json").read_text()
    )
    messages = [ListenV1Results.model_validate(item) for item in raw]
    transport = _FakeTransport()
    session = NovaIdSession(transport)
    capture = NovaCapture(api_key="test-key")
    capture.set_on_final(session._on_final)
    await session.start("lead_reference")
    await capture._on_message(messages[0])
    await capture._on_message(messages[1])

    async def flush() -> None:
        await capture._on_message(messages[2])

    transport.finalize = flush  # type: ignore[method-assign]
    hearing = await session.finalize("lead")
    assert hearing["nova_late"] is False
    assert hearing["nova_final_present"] is True
    assert hearing["nova_text"] == "one zero one"
    assert hearing["nova_words"][0]["word"] == "one"
    assert hearing["nova_finalize_ms"] < 800
    await session.stop()


def test_id_diagnostics_are_off_by_default_and_never_in_the_customer_stage(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from loguru import logger

    from claire.config import Settings
    from claire.observability import log_rep_id_diagnostics, setup_logging

    secret = "1010000000222"
    setup_logging(level="DEBUG", log_format="json", stderr_is_tty=False)
    try:
        log_rep_id_diagnostics(
            Settings(_env_file=None, debug_log_rep_ids=False, log_level="DEBUG"),
            stage="lead_reference",
            nova_transcript=secret,
            nova_finalize_ms=12,
        )
        flagged = Settings(_env_file=None, debug_log_rep_ids=True, log_level="DEBUG")
        log_rep_id_diagnostics(
            flagged,
            stage="customer",
            nova_transcript=secret,
            nova_finalize_ms=12,
        )
        logged = capsys.readouterr().err
        assert secret not in logged
        log_rep_id_diagnostics(
            flagged,
            stage="lead_reference",
            nova_transcript=secret,
            flux_transcript="101",
            candidates=[secret],
            accepted=secret,
            nova_finalize_ms=88,
        )
        logged = capsys.readouterr().err
    finally:
        logger.remove()
    assert secret in logged
    assert "nova_finalize_ms" in logged
