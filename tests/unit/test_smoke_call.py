"""The smoke pipeline builds without opening a network connection."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.utils.types import NOT_GIVEN, is_given
from pydantic import SecretStr

from claire.config import Settings
from claire.runtime.call import SMOKE_SYSTEM_PROMPT, run_call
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
    monkeypatch.setattr("claire.runtime.call.DeepgramFluxSTTService", _service("stt", constructed))
    monkeypatch.setattr("claire.runtime.call.GoogleLLMService", _service("llm", constructed))
    monkeypatch.setattr("claire.runtime.call.CartesiaTTSService", _service("tts", constructed))
    monkeypatch.setattr("claire.runtime.call.SileroVADAnalyzer", lambda **kwargs: None)

    async def add_workers(self, *workers: object) -> None:
        constructed["workers"] = {"count": len(workers)}

    async def run(self, *args: object, **kwargs: object) -> None:
        constructed["runner"] = {
            "handle_sigint": self._handle_sigint,
            "handle_sigterm": self._handle_sigterm,
        }

    monkeypatch.setattr("claire.runtime.call.WorkerRunner.add_workers", add_workers)
    monkeypatch.setattr("claire.runtime.call.WorkerRunner.run", run)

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
    assert llm_settings.model == "gemini-test"
    assert llm_settings.system_instruction == SMOKE_SYSTEM_PROMPT
    assert not is_given(llm_settings.thinking)
    assert "tools" not in constructed["llm"]
    assert tts_settings.voice == "voice-1"
    assert constructed["workers"] == {"count": 1}
    assert constructed["runner"]["handle_sigint"] is False
    assert constructed["runner"]["handle_sigterm"] is False
