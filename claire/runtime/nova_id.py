"""Nova-3 side recognizer for rep ID nodes. Flux stays the only turn authority.

Checked against the installed pipecat 1.18 source, not guessed:
`pipecat/services/deepgram/stt.py` (`DeepgramSTTService`, default model
`nova-3-general`, `numerals` / `smart_format`, `_connect`, `run_stt`,
`send_finalize(ListenV1Finalize)`). The service is not placed in the pipeline:
its `_on_message` pushes `TranscriptionFrame`s, which would steal turns from Flux.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from loguru import logger
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    StartFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor, FrameProcessorSetup
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.stt_service import STTService

# Twilio media is G.711 µ-law at 8 kHz. The serializer converts to linear16 and
# leaves the rate at 8 kHz when the pipeline rate matches. Do not resample again.
CALLER_SAMPLE_RATE = 8000
NOVA_FINALIZE_TIMEOUT_S = 0.8
KIND_FOR_NODE = {
    "opening": "client",
    "client_id": "client",
    "agent_id": "agent",
    "lead_reference": "lead",
}


def hearing_kind(node: str) -> str:
    """Rep ID nodes, plus customer value and spelling steps. Yes/no does not open Nova."""
    kind = KIND_FOR_NODE.get(node, "")
    if kind:
        return kind
    if node.startswith("customer_value_") or node.startswith("customer_spell_"):
        return "customer"
    return ""


FinalHandler = Callable[..., Awaitable[None]]


def _join_parts(parts: list[tuple[str, float, list[float]]]) -> tuple[str, float, list[float]]:
    if not parts:
        return "", 0.0, []
    words = [score for _text, _confidence, scores in parts for score in scores]
    if words:
        confidence = sum(words) / len(words)
    else:
        confidence = sum(part[1] for part in parts) / len(parts)
    return " ".join(part[0] for part in parts), confidence, words


class NovaTransport(Protocol):
    async def open(self) -> None: ...

    async def close(self) -> None: ...

    async def send_audio(self, audio: bytes, sample_rate: int) -> None: ...

    def on_final(self, handler: FinalHandler) -> None: ...

    async def finalize(self) -> None: ...


class NovaCapture(DeepgramSTTService):
    """Nova-3 connection that stores finals and never pushes them downstream."""

    def __init__(self, *, api_key: str) -> None:
        super().__init__(
            api_key=api_key,
            sample_rate=CALLER_SAMPLE_RATE,
            encoding="linear16",
            settings=DeepgramSTTService.Settings(
                model="nova-3-general",
                numerals=True,
                smart_format=True,
            ),
        )
        # STTService leaves `_sample_rate` at 0 until pipeline setup. This
        # service is not in the pipeline, so set the Twilio rate now.
        self._sample_rate = CALLER_SAMPLE_RATE
        self._on_final: FinalHandler | None = None

    def set_on_final(self, handler: FinalHandler) -> None:
        self._on_final = handler

    async def setup(self, setup: FrameProcessorSetup) -> None:
        """Prepare the task manager without connecting. `open()` connects."""
        await STTService.setup(self, setup)
        self._sample_rate = CALLER_SAMPLE_RATE

    async def _on_message(self, message: object) -> None:
        from deepgram.listen.v1.types import ListenV1Results

        if not isinstance(message, ListenV1Results):
            return
        channel = message.channel
        if channel is None or not channel.alternatives:
            return
        if not message.is_final or self._on_final is None:
            return
        alternative = channel.alternatives[0]
        text = alternative.transcript or ""
        from_finalize = bool(getattr(message, "from_finalize", False))
        # A finalize flush often has no words. Still deliver it so the wait ends.
        if not text and not from_finalize:
            return
        scores: list[float] = []
        rows: list[dict[str, float | str]] = []
        for word in alternative.words or []:
            confidence = getattr(word, "confidence", None)
            spoken = getattr(word, "word", "") or ""
            if isinstance(confidence, (int, float)):
                scores.append(float(confidence))
                if spoken:
                    rows.append({"word": str(spoken), "confidence": float(confidence)})
        mean = sum(scores) / len(scores) if scores else 0.0
        await self._on_final(text, mean, scores, from_finalize, rows)


def build_nova_service(api_key: str) -> NovaCapture:
    return NovaCapture(api_key=api_key)


class DeepgramNovaTransport:
    """Production transport. Opens the live socket only while an ID node is active."""

    def __init__(self, api_key: str) -> None:
        self._service = build_nova_service(api_key)

    async def prepare(self, setup: FrameProcessorSetup) -> None:
        await self._service.setup(setup)

    async def open(self) -> None:
        self._service._sample_rate = CALLER_SAMPLE_RATE
        if self._service._connection_task:
            return
        await self._service._connect()

    async def close(self) -> None:
        await self._service._disconnect()

    async def send_audio(self, audio: bytes, sample_rate: int) -> None:
        del sample_rate
        async for _frame in self._service.run_stt(audio):
            pass

    def on_final(self, handler: FinalHandler) -> None:
        self._service.set_on_final(handler)

    async def finalize(self) -> None:
        from deepgram.listen.v1.types import ListenV1Finalize

        connection = self._service._connection
        if connection is None:
            return
        await connection.send_finalize(ListenV1Finalize(type="Finalize"))


class NovaIdSession:
    """One Nova-3 socket for the current ID node, plus an 800 ms finalize wait."""

    def __init__(self, transport: NovaTransport, *, call_sid: str = "") -> None:
        self._transport = transport
        self.call_sid = call_sid
        self.open = False
        self.node = ""
        self._event = asyncio.Event()
        self._parts: list[tuple[str, float, list[float]]] = []
        self._word_rows: list[list[dict[str, float | str]]] = []
        self._awaiting = False
        self._sealed = False
        transport.on_final(self._on_final)

    async def _on_final(
        self,
        text: str = "",
        confidence: float = 0.0,
        words: list[float] | None = None,
        from_finalize: bool = False,
        rows: list[dict[str, float | str]] | None = None,
    ) -> None:
        """Keep every is_final. A from_finalize message only flushes the tail."""
        if self._sealed and not self._awaiting:
            return
        if not self.open and not self._awaiting:
            return
        spoken = text.strip()
        if spoken:
            joined = " ".join(part[0] for part in self._parts)
            duplicate = spoken == joined or (self._parts and self._parts[-1][0] == spoken)
            if not duplicate:
                self._parts.append((spoken, float(confidence), list(words or [])))
                self._word_rows.append(list(rows or []))
        if self._awaiting and (from_finalize or bool(spoken)):
            self._event.set()

    async def prepare(self, setup: FrameProcessorSetup) -> None:
        prepare = getattr(self._transport, "prepare", None)
        if callable(prepare):
            await prepare(setup)

    async def start(self, node: str) -> None:
        if self.open and self.node != node:
            await self.stop()
        if not self.open:
            try:
                await self._transport.open()
            except Exception as exc:
                logger.bind(call_sid=self.call_sid).error(
                    "nova open failed: {}", type(exc).__name__
                )
                self.open = False
                return
            self.open = True
        self.node = node

    async def stop(self) -> None:
        if not self.open:
            return
        self.open = False
        self.node = ""
        self._awaiting = False
        self._sealed = False
        self._parts = []
        self._word_rows = []
        try:
            await self._transport.close()
        except Exception as exc:
            logger.bind(call_sid=self.call_sid).error("nova close failed: {}", type(exc).__name__)

    async def send(self, audio: bytes, sample_rate: int) -> None:
        if not self.open:
            return
        if self._sealed:
            self._sealed = False
            self._parts = []
            self._word_rows = []
        await self._transport.send_audio(audio, sample_rate)

    async def finalize(self, kind: str) -> dict[str, Any]:
        """Flush Nova's tail. Text from earlier is_final results is already kept."""
        started = time.monotonic()
        self._event.clear()
        self._awaiting = True
        late = False
        try:
            await self._transport.finalize()
            if not self._event.is_set():
                await asyncio.wait_for(self._event.wait(), NOVA_FINALIZE_TIMEOUT_S)
        except TimeoutError:
            late = True
        finally:
            self._awaiting = False
        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
        if late:
            elapsed_ms = max(elapsed_ms, int(NOVA_FINALIZE_TIMEOUT_S * 1000))
        text, confidence, words = _join_parts(self._parts)
        word_rows = [row for group in self._word_rows for row in group]
        self._parts = []
        self._word_rows = []
        self._sealed = True
        present = bool(text)
        logger.bind(call_sid=self.call_sid).info(
            "nova_late={} nova_finalize_ms={} nova_final_present={}",
            late,
            elapsed_ms,
            present,
        )
        return {
            "kind": kind,
            "nova_text": text,
            "nova_confidence": confidence,
            "nova_word_confidence": words,
            "nova_words": word_rows,
            "nova_late": late,
            "nova_final_present": present,
            "nova_finalize_ms": elapsed_ms,
            "flux_text": "",
            "flux_confidence": 0.0,
            "flux_word_confidence": [],
        }


class NovaIdTap(FrameProcessor):
    """Forward caller audio to Nova without changing the frame Flux receives."""

    def __init__(self, session: NovaIdSession) -> None:
        super().__init__()
        self._session = session
        self._warned = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, StartFrame):
            await self._session.prepare(self._setup)
        elif isinstance(frame, (EndFrame, CancelFrame)):
            await self._session.stop()
        elif direction == FrameDirection.DOWNSTREAM and isinstance(frame, InputAudioRawFrame):
            rate = frame.sample_rate or CALLER_SAMPLE_RATE
            if rate != CALLER_SAMPLE_RATE and not self._warned:
                self._warned = True
                logger.bind(call_sid=self._session.call_sid).info("nova_sample_rate={}", rate)
            try:
                await self._session.send(frame.audio, rate)
            except Exception as exc:
                logger.bind(call_sid=self._session.call_sid).error(
                    "nova audio forward failed: {}", type(exc).__name__
                )
        await self.push_frame(frame, direction)


class NovaFinalizeGate(FrameProcessor):
    """On a Flux final in an ID node, wait for Nova, then let the turn continue."""

    def __init__(self, session: NovaIdSession, flow: Any) -> None:
        super().__init__()
        self._session = session
        self._flow = flow

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if (
            direction == FrameDirection.DOWNSTREAM
            and isinstance(frame, TranscriptionFrame)
            and frame.finalized
            and self._session.open
        ):
            flow = self._flow() if callable(self._flow) else self._flow
            from claire.runtime.node_ref import current_node

            kind = hearing_kind(current_node(flow) if flow is not None else "")
            if kind:
                if flow is not None and hasattr(flow, "state"):
                    from claire.runtime.turn_clock import mark_user_stopped

                    mark_user_stopped(flow, fresh=not flow.state.get("lead_hold_token"))
                hearing = await self._session.finalize(kind)
                hearing["flux_text"] = frame.text or ""
                hearing["flux_confidence"] = _mean_confidence(getattr(frame, "result", None))
                result = getattr(frame, "result", None)
                hearing["flux_word_confidence"] = _word_confidence(result)
                hearing["flux_words"] = _word_rows(result)
                if flow is not None and hasattr(flow, "state"):
                    flow.state["id_hearing"] = hearing
        await self.push_frame(frame, direction)


def _word_confidence(result: object) -> list[float]:
    return [float(row["confidence"]) for row in _word_rows(result)]


def _word_rows(result: object) -> list[dict[str, float | str]]:
    rows: list[dict[str, float | str]] = []
    for word in _raw_words(result):
        if isinstance(word, dict):
            text = word.get("word") or word.get("punctuated_word") or ""
            confidence = word.get("confidence")
        else:
            text = getattr(word, "word", "") or ""
            confidence = getattr(word, "confidence", None)
        if text and isinstance(confidence, (int, float)):
            rows.append({"word": str(text), "confidence": float(confidence)})
    return rows


def _raw_words(result: object) -> list[object]:
    if not isinstance(result, dict):
        return []
    words = result.get("words")
    if isinstance(words, list):
        return words
    channel = result.get("channel")
    if not isinstance(channel, dict):
        return []
    alternatives = channel.get("alternatives")
    if not isinstance(alternatives, list) or not alternatives:
        return []
    first = alternatives[0]
    if not isinstance(first, dict):
        return []
    nested = first.get("words")
    return nested if isinstance(nested, list) else []


def _mean_confidence(result: object) -> float:
    scores = _word_confidence(result)
    if not scores:
        return 0.0
    return sum(scores) / len(scores)


async def arm_nova(action: dict[str, Any], fm: Any) -> None:
    """Open Nova as the ID prompt begins. A node change closes the previous socket."""
    session = fm.state.get("nova")
    node = action.get("node")
    if session is None or not isinstance(node, str):
        return
    await session.start(node)


async def disarm_nova(action: dict[str, Any], fm: Any) -> None:
    del action
    session = fm.state.get("nova")
    stop = getattr(session, "stop", None)
    if callable(stop):
        await stop()
