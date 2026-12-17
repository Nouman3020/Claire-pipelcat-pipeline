"""The call pipeline builds without opening a network connection."""

from __future__ import annotations

import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pipecat.frames.frames import BotStartedSpeakingFrame, BotStoppedSpeakingFrame, EndFrame
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.utils.types import NOT_GIVEN, is_given
from pydantic import SecretStr

from claire.config import Settings
from claire.runtime.call import begin_call, run_call
from claire.runtime.pipeline import PATIENT_EOT, TTS_TRANSFORMS, ProtectedReads
from claire.runtime.rep_stage import ASK_CLIENT, ROLE, UNABLE_LINE
from claire.server.state import CallDeps


class _Socket:
    def __init__(self) -> None:
        self.headers: dict[str, str] = {}
        self._pipecat_parsed_telephony = (
            "twilio",
            SimpleNamespace(stream_id="MZ1", call_id="CA1", body={"token": "t"}),
        )
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _service(name: str, constructed: dict[str, dict[str, object]]):
    class Settings:
        def __init__(self, **kwargs: object) -> None:
            self.__dict__.update(kwargs)
            self.thinking = kwargs.get("thinking", NOT_GIVEN)

    class Fake(FrameProcessor):
        def __init__(self, **kwargs: object) -> None:
            super().__init__()
            constructed[name] = kwargs

    Fake.__name__ = name
    Fake.Settings = Settings
    return Fake


@pytest.mark.asyncio
async def test_run_call_builds_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    constructed: dict[str, dict[str, object]] = {}
    monkeypatch.setattr(
        "claire.runtime.pipeline.DeepgramFluxSTTService", _service("stt", constructed)
    )
    monkeypatch.setattr("claire.runtime.pipeline.GoogleLLMService", _service("llm", constructed))
    monkeypatch.setattr("claire.runtime.pipeline.CartesiaTTSService", _service("tts", constructed))
    monkeypatch.setattr("claire.runtime.pipeline.SileroVADAnalyzer", lambda **kwargs: None)

    async def add_workers(self, *workers: object) -> None:
        constructed["workers"] = {"count": len(workers)}

    async def run(self, *args: object, **kwargs: object) -> None:
        constructed["runner"] = {
            "handle_sigint": self._handle_sigint,
            "handle_sigterm": self._handle_sigterm,
        }

    monkeypatch.setattr("claire.runtime.pipeline.WorkerRunner.add_workers", add_workers)
    monkeypatch.setattr("claire.runtime.pipeline.WorkerRunner.run", run)

    names = {name.upper() for name in Settings.model_fields}
    for key in list(os.environ):
        if key.upper() in names:
            monkeypatch.delenv(key, raising=False)
    settings = Settings(
        _env_file=None,
        google_model="gemini-test",
        cartesia_voice_id="voice-1",
        twilio_account_sid="ACtest",
        twilio_auth_token=SecretStr("test-token"),
        opening_text="Hello from the test.",
    )
    deps = CallDeps(
        settings=settings,
        http=MagicMock(),
        redis=MagicMock(),
        tpv=MagicMock(),
        calls=MagicMock(),
    )
    await run_call(_Socket(), "CA1", deps)

    stt_settings = constructed["stt"]["settings"]
    llm_settings = constructed["llm"]["settings"]
    tts_settings = constructed["tts"]["settings"]
    assert stt_settings.numerals is True
    assert stt_settings.eot_threshold == PATIENT_EOT
    assert llm_settings.model == "gemini-test"
    assert not is_given(llm_settings.thinking)
    assert "tools" not in constructed["llm"]
    assert "system_instruction" not in constructed["llm"]
    assert llm_settings.system_instruction == ROLE
    assert tts_settings.voice == "voice-1"
    assert constructed["tts"]["text_transforms"] == TTS_TRANSFORMS
    assert constructed["workers"] == {"count": 1}
    assert constructed["runner"]["handle_sigint"] is False
    assert constructed["runner"]["handle_sigterm"] is False


@pytest.mark.asyncio
async def test_protected_reads_cover_only_the_flagged_utterance() -> None:
    mute = ProtectedReads()
    assert await mute.process_frame(BotStartedSpeakingFrame()) is False
    mute.protected = True
    mute.clear_after_speech = True
    assert await mute.process_frame(BotStartedSpeakingFrame()) is True
    assert await mute.process_frame(BotStoppedSpeakingFrame()) is False
    assert mute.protected is False


@pytest.mark.asyncio
async def test_begin_call_hangs_up_when_created_is_not_acknowledged() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from claire.tpv.ack import TPVUncertain

    runtime = MagicMock()
    runtime.call_sid = "CA1"
    runtime.flow.state = {}
    runtime.flow.initialize = AsyncMock()
    runtime.worker.queue_frames = AsyncMock()
    tpv = AsyncMock()
    tpv.call_event.side_effect = TPVUncertain("down")
    deps = MagicMock()
    deps.tpv.for_call.return_value = tpv
    from claire.store.calls import CallState

    now = datetime.now(UTC)
    open_call = CallState(
        correlation_id="corr",
        call_sid="CA1",
        created_at=now,
        updated_at=now,
    )
    deps.calls.update = AsyncMock()
    deps.calls.end = AsyncMock(return_value=open_call)
    deps.calls.claim_finalize = AsyncMock(return_value=True)
    deps.calls.claim_disconnect_event = AsyncMock(return_value=True)
    deps.calls.get = AsyncMock(return_value=open_call)
    deps.settings = Settings(
        _env_file=None,
        opening_text="Hello.",
        data_dir=Path(tempfile.mkdtemp(prefix="claire-smoke-")),
    )

    await begin_call(runtime, deps)

    runtime.flow.initialize.assert_not_awaited()
    deps.calls.end.assert_awaited()
    frames = runtime.worker.queue_frames.await_args.args[0]
    assert frames[0].text == UNABLE_LINE
    assert isinstance(frames[1], EndFrame)


@pytest.mark.asyncio
async def test_begin_call_starts_the_opening_after_created() -> None:
    from unittest.mock import AsyncMock, MagicMock

    runtime = MagicMock()
    runtime.call_sid = "CA1"
    runtime.flow.state = {"call_sid": "CA1"}
    runtime.flow.initialize = AsyncMock()
    runtime.worker.queue_frames = AsyncMock()
    tpv = AsyncMock()
    deps = MagicMock()
    deps.tpv.for_call.return_value = tpv
    deps.calls.update = AsyncMock()
    deps.calls.end = AsyncMock()
    deps.settings = Settings(_env_file=None, opening_text="Hello from the test.")

    await begin_call(runtime, deps)

    tpv.call_event.assert_awaited_once_with("created")
    deps.calls.end.assert_not_awaited()
    node = runtime.flow.initialize.await_args.args[0]
    assert node["name"] == "opening"
    assert ASK_CLIENT in node["pre_actions"][-1]["text"]
    assert "Hello from the test." in node["pre_actions"][-1]["text"]


@pytest.mark.asyncio
async def test_the_real_tts_says_tpv360_as_tpv_three_sixty() -> None:
    """Every spoken line passes the real Cartesia service's text transforms: the opening text
    from .env, script lines and side answers all say "TPV three sixty"."""
    from pipecat.services.cartesia.tts import CartesiaTTSService

    tts = CartesiaTTSService(
        api_key="test-key",
        settings=CartesiaTTSService.Settings(voice="voice-1"),
        text_transforms=TTS_TRANSFORMS,
    )
    spoken = await tts._transform_text("This is Claire with TPV360. TPV 360 is independent.", "*")
    assert spoken == "This is Claire with TPV three sixty. TPV three sixty is independent."
