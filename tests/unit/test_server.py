"""Twilio edge: signature, TwiML, single-use token, status backup, health, prune."""

from __future__ import annotations

import os
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import respx
from fakeredis import FakeAsyncRedis
from fastapi.testclient import TestClient
from pydantic import SecretStr
from twilio.request_validator import RequestValidator

from claire.config import Settings
from claire.server.main import create_app
from claire.server.state import ServerState
from claire.server.twilio import APOLOGY
from claire.store.calls import Stage

_HOST = "voice.example.com"
_ACCOUNT = "ACtest"
_TOKEN = "test-token"
_VOICE = f"https://{_HOST}/twilio/voice"
_STATUS = f"https://{_HOST}/twilio/status"


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    names = {name.upper() for name in Settings.model_fields}
    for key in list(os.environ):
        if key.upper() in names:
            monkeypatch.delenv(key, raising=False)


def _settings(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> Settings:
    _clear_env(monkeypatch)
    return Settings(
        _env_file=None,
        public_host=_HOST,
        twilio_account_sid=_ACCOUNT,
        twilio_auth_token=SecretStr(_TOKEN),
        tpv360_base_url="https://tpv.example",
        tpv360_api_key=SecretStr("test-key"),
        tpv360_secret=SecretStr("test-secret"),
        tpv360_timeout_seconds=2,
        deepgram_api_key=SecretStr("dg"),
        google_api_key=SecretStr("g"),
        cartesia_api_key=SecretStr("c"),
        cartesia_voice_id="voice-1",
        data_dir=data_dir,
        data_retention_days=30,
        redis_call_ttl_seconds=60,
    )


@contextmanager
def _started(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[tuple[TestClient, ServerState]]:
    app = create_app()
    app.state.settings = _settings(monkeypatch, tmp_path)
    app.state.redis_factory = lambda: FakeAsyncRedis(decode_responses=True)
    with TestClient(app) as client:
        server = app.state.server
        assert isinstance(server, ServerState)
        yield client, server


def _sign(url: str, params: dict[str, str]) -> str:
    return RequestValidator(_TOKEN).compute_signature(url, params)


def _post(
    client: TestClient, path: str, url: str, params: dict[str, str], *, signature: str | None = None
):
    headers = {}
    if signature is not None:
        headers["X-Twilio-Signature"] = signature
    return client.post(path, data=params, headers=headers)


def _voice_params(call_sid: str = "CA1", account: str = _ACCOUNT) -> dict[str, str]:
    return {"CallSid": call_sid, "AccountSid": account, "CallStatus": "ringing"}


def _stream_token(body: str) -> str:
    root = ET.fromstring(body)
    stream = root.find("Connect/Stream")
    assert stream is not None
    assert stream.attrib["url"] == f"wss://{_HOST}/twilio/media"
    parameter = stream.find("Parameter")
    assert parameter is not None
    assert parameter.attrib["name"] == "token"
    return parameter.attrib["value"]


def test_bad_signature_is_403(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with _started(monkeypatch, tmp_path) as (client, server):
        response = _post(client, "/twilio/voice", _VOICE, _voice_params(), signature="nope")
        assert response.status_code == 403
        missing = client.post("/twilio/voice", data=_voice_params())
        assert missing.status_code == 403
        assert client.portal is not None
        assert client.portal.call(server.deps.calls.get, "CA1") is None


def test_account_mismatch_is_403(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    params = _voice_params(account="ACother")
    with _started(monkeypatch, tmp_path) as (client, server):
        response = _post(client, "/twilio/voice", _VOICE, params, signature=_sign(_VOICE, params))
        assert response.status_code == 403
        status_params = {
            "CallSid": "CA1",
            "AccountSid": "ACother",
            "CallStatus": "completed",
        }
        status = _post(
            client,
            "/twilio/status",
            _STATUS,
            status_params,
            signature=_sign(_STATUS, status_params),
        )
        assert status.status_code == 403
        assert client.portal is not None
        assert client.portal.call(server.deps.calls.get, "CA1") is None


def test_voice_twiml_and_retry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    params = _voice_params()
    with _started(monkeypatch, tmp_path) as (client, server):
        first = _post(client, "/twilio/voice", _VOICE, params, signature=_sign(_VOICE, params))
        second = _post(client, "/twilio/voice", _VOICE, params, signature=_sign(_VOICE, params))
        assert first.status_code == 200
        assert second.status_code == 200
        assert first.headers["content-type"].startswith("text/xml")
        token_a = _stream_token(first.text)
        token_b = _stream_token(second.text)
        assert token_a != token_b
        assert client.portal is not None
        state = client.portal.call(server.deps.calls.get, "CA1")
        assert state is not None
        assert state.stage is Stage.CREATED


def test_token_is_single_use(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[str] = []

    async def fake_run(websocket, call_sid: str, deps) -> None:
        seen.append(call_sid)
        await websocket.close()

    monkeypatch.setattr("claire.server.main.run_call", fake_run)
    params = _voice_params()
    with _started(monkeypatch, tmp_path) as (client, _server):
        issued = _post(client, "/twilio/voice", _VOICE, params, signature=_sign(_VOICE, params))
        token = _stream_token(issued.text)
        with client.websocket_connect("/twilio/media") as ws:
            ws.send_json({"event": "connected", "protocol": "Call", "version": "1.0.0"})
            ws.send_json(_start("CA1", token))
            _wait(lambda: seen == ["CA1"])
        with client.websocket_connect("/twilio/media") as ws:
            ws.send_json({"event": "connected", "protocol": "Call", "version": "1.0.0"})
            ws.send_json(_start("CA1", token))
            time.sleep(0.2)
        assert seen == ["CA1"]


def test_token_for_other_call_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[str] = []

    async def fake_run(websocket, call_sid: str, deps) -> None:
        seen.append(call_sid)

    monkeypatch.setattr("claire.server.main.run_call", fake_run)
    with _started(monkeypatch, tmp_path) as (client, _server):
        issued = _post(
            client,
            "/twilio/voice",
            _VOICE,
            _voice_params(),
            signature=_sign(_VOICE, _voice_params()),
        )
        token = _stream_token(issued.text)
        with client.websocket_connect("/twilio/media") as ws:
            ws.send_json({"event": "connected", "protocol": "Call", "version": "1.0.0"})
            ws.send_json(_start("CA2", token))
            time.sleep(0.2)
        assert seen == []


def test_health_and_draining_apology(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    params = _voice_params()
    with _started(monkeypatch, tmp_path) as (client, server):
        ok = client.get("/health")
        assert ok.status_code == 200
        assert ok.json() == {"status": "ok", "active_calls": 0}
        server.drain.enter()
        busy = client.get("/health")
        assert busy.json()["active_calls"] == 1
        server.drain.leave()
        server.drain.begin()
        draining = client.get("/health")
        assert draining.status_code == 503
        assert draining.json() == {"status": "draining", "active_calls": 0}
        voice = _post(client, "/twilio/voice", _VOICE, params, signature=_sign(_VOICE, params))
        assert voice.status_code == 200
        assert APOLOGY in voice.text
        assert "<Hangup" in voice.text
        assert "Stream" not in voice.text
        assert client.portal is not None
        assert client.portal.call(server.deps.calls.get, "CA1") is None


def test_status_sends_nothing_when_media_closes_during_the_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("claire.server.main.DISCONNECT_WAIT_SECONDS", 1.0)
    params = {"CallSid": "CA1", "AccountSid": _ACCOUNT, "CallStatus": "completed"}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post("https://tpv.example/api/ai-agent/save-call-event").mock(
            return_value=httpx.Response(200, json={"success": True})
        )
        with _started(monkeypatch, tmp_path) as (client, server):
            assert client.portal is not None
            client.portal.call(server.deps.calls.create, "CA1")
            early = _post(
                client, "/twilio/status", _STATUS, params, signature=_sign(_STATUS, params)
            )
            assert early.status_code == 204
            from claire.runtime.close import close_call

            async def media_close() -> None:
                await close_call(
                    server.deps.calls,
                    call_sid="CA1",
                    data_dir=tmp_path,
                    tpv=server.deps.tpv.for_call("CA1"),
                    flag="caller_hangup",
                )

            client.portal.call(media_close)
            _wait(lambda: route.call_count == 1)
            time.sleep(0.3)
            assert route.call_count == 1
            again = _post(
                client, "/twilio/status", _STATUS, params, signature=_sign(_STATUS, params)
            )
            assert again.status_code == 204
            time.sleep(0.2)
            assert route.call_count == 1


def test_status_closes_only_if_still_open_after_the_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("claire.server.main.DISCONNECT_WAIT_SECONDS", 0.05)
    params = {"CallSid": "CA1", "AccountSid": _ACCOUNT, "CallStatus": "completed"}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post("https://tpv.example/api/ai-agent/save-call-event").mock(
            return_value=httpx.Response(200, json={"success": True})
        )
        with _started(monkeypatch, tmp_path) as (client, server):
            assert client.portal is not None
            client.portal.call(server.deps.calls.create, "CA1")
            posted = _post(
                client, "/twilio/status", _STATUS, params, signature=_sign(_STATUS, params)
            )
            assert posted.status_code == 204
            _wait(lambda: route.call_count == 1)
            body = route.calls[0].request.read()
            assert b"disconnected" in body
            assert b"dispositionId" not in body
            state = client.portal.call(server.deps.calls.get, "CA1")
            assert state.stage is Stage.ENDED
            assert "status_backup" in state.flags
            assert len(list(tmp_path.rglob("CA1.json"))) == 1


def test_prune_runs_at_startup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    old = tmp_path / "records" / "2020-01-01"
    old.mkdir(parents=True)
    (old / "CA1.json").write_text("{}", encoding="utf-8")
    fresh = tmp_path / "records" / "2099-01-01"
    fresh.mkdir()
    with _started(monkeypatch, tmp_path):
        assert not old.exists()
        assert fresh.exists()


def _start(call_sid: str, token: str) -> dict[str, object]:
    return {
        "event": "start",
        "start": {
            "streamSid": "MZ1",
            "callSid": call_sid,
            "customParameters": {"token": token},
        },
    }


def _wait(ready) -> None:
    deadline = time.monotonic() + 2
    while not ready() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert ready()
