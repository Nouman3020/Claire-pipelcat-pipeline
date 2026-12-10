"""TPV360 client: exact requests, fail-closed acks, receipts, and per-call isolation."""

import asyncio
import inspect
import json
import os
from collections.abc import AsyncIterator

import httpx
import pytest
import respx
from fakeredis import FakeAsyncRedis
from loguru import logger
from pydantic import SecretStr

from claire.config import Settings
from claire.domain.models import EditTagRequest, SaveAnswer
from claire.script.finalize import TPVPort
from claire.tpv.ack import TPVUncertain
from claire.tpv.client import CallTPV, TPV360Client
from claire.tpv.receipts import ReceiptConflict, ReceiptStore

_BASE = "https://tpv.example"
_BODY_TOKEN = "BODYTOKEN9f3a"
_SECRET = "test-secret"
_API_KEY = "test-key"


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    names = {name.upper() for name in Settings.model_fields}
    for key in list(os.environ):
        if key.upper() in names:
            monkeypatch.delenv(key, raising=False)


def _settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    _clear_env(monkeypatch)
    return Settings(
        _env_file=None,
        tpv360_base_url=_BASE,
        tpv360_api_key=SecretStr(_API_KEY),
        tpv360_secret=SecretStr(_SECRET),
        tpv360_timeout_seconds=2,
        tpv360_call_events_path="/api/ai-agent/save-call-event",
        tpv360_language="en",
        tpv360_call_type="agent-ai-inbound",
        redis_call_ttl_seconds=60,
    )


@pytest.fixture
async def redis() -> AsyncIterator[FakeAsyncRedis]:
    client = FakeAsyncRedis(decode_responses=True)
    yield client
    await client.aclose()


def _client(
    settings: Settings,
    http: httpx.AsyncClient,
    redis: FakeAsyncRedis,
    *,
    wait_timeout: float = 2,
) -> TPV360Client:
    receipts = ReceiptStore(
        redis,
        ttl_seconds=settings.redis_call_ttl_seconds,
        wait_timeout=wait_timeout,
        inflight_ttl=5,
    )
    return TPV360Client(settings, http, receipts)


def _json(request: httpx.Request) -> dict[str, object]:
    loaded = json.loads(request.content)
    assert isinstance(loaded, dict)
    return loaded


def _assert_headers(request: httpx.Request) -> None:
    assert request.headers["api-key"] == _API_KEY
    assert request.headers["secret"] == _SECRET
    assert request.headers["content-type"].startswith("application/json")


def test_call_tpv_matches_finalize_port() -> None:
    def params(method: object) -> list[str]:
        return [name for name in inspect.signature(method).parameters if name != "self"]

    assert params(CallTPV.save_answer) == params(TPVPort.save_answer)
    assert params(CallTPV.verification) == params(TPVPort.verification)


@pytest.mark.asyncio
async def test_exact_requests(monkeypatch: pytest.MonkeyPatch, redis: FakeAsyncRedis) -> None:
    monkeypatch.setattr("claire.tpv.client.time.time", lambda: 1_700_000_000)
    settings = _settings(monkeypatch)
    created = f"{_BASE}/api/ai-agent/save-call-event"
    async with httpx.AsyncClient() as http:
        client = _client(settings, http, redis)
        call = client.for_call("CA123")
        with respx.mock(assert_all_called=False) as mock:
            routes = {
                "events": mock.post(created).mock(
                    return_value=httpx.Response(200, json={"success": True})
                ),
                "client": mock.post(f"{_BASE}/api/ai-agent/validate-client").mock(
                    return_value=httpx.Response(200, json={"status": "success", "isValid": True})
                ),
                "agent": mock.post(f"{_BASE}/api/ai-agent/validate-agent").mock(
                    return_value=httpx.Response(200, json={"status": "success", "isValid": False})
                ),
                "lead": mock.post(f"{_BASE}/api/ai-agent/validate-lead").mock(
                    return_value=httpx.Response(
                        200,
                        json={"status": "success", "isValid": True, "parentLeadId": 9},
                    )
                ),
                "edit": mock.post(f"{_BASE}/api/ai-agent/edit-tag").mock(
                    return_value=httpx.Response(200, json={"status": "success"})
                ),
                "save": mock.post(f"{_BASE}/api/ai-agent/save-answers").mock(
                    return_value=httpx.Response(201, json={"status": "success"})
                ),
                "final": mock.post(f"{_BASE}/api/ai-agent/verification").mock(
                    return_value=httpx.Response(200, json={"status": "success"})
                ),
            }
            await call.call_event("created")
            await call.call_event("disconnected", disposition_id=42)
            assert await call.validate_client(161) is True
            assert await call.validate_agent(161, "AG7") is False
            lead = await call.validate_lead(161, "AG7", "REF1")
            await call.edit_tag(
                EditTagRequest(lead_id=5, field_id=21, meta_key="email", value="ada@example.com"),
                question_id=4,
                attempt=1,
            )
            await call.save_answer(
                SaveAnswer(
                    parent_lead_id=9,
                    lead_id=5,
                    question_id=4,
                    question="Is your email address ada@example.com?",
                    answer="Yes",
                )
            )
            port: TPVPort = call
            await port.verification("REF1", "CA123", 42, "no")

    assert lead == {"status": "success", "isValid": True, "parentLeadId": 9}
    event_bodies = [_json(hit.request) for hit in routes["events"].calls]
    created_body = next(body for body in event_bodies if body["eventType"] == "created")
    disconnected_body = next(body for body in event_bodies if body["eventType"] == "disconnected")
    assert created_body == {
        "eventType": "created",
        "callType": "agent-ai-inbound",
        "callId": "CA123",
        "timestamp": 1_700_000_000,
    }
    assert "dispositionId" not in created_body
    assert disconnected_body == {
        "eventType": "disconnected",
        "callType": "agent-ai-inbound",
        "callId": "CA123",
        "timestamp": 1_700_000_000,
        "dispositionId": 42,
    }
    for route in routes.values():
        for hit in route.calls:
            _assert_headers(hit.request)
            assert str(hit.request.url).startswith(_BASE)
    assert _json(routes["client"].calls[0].request) == {"clientId": 161, "language": "en"}
    assert _json(routes["agent"].calls[0].request) == {
        "clientId": 161,
        "agentId": "AG7",
        "language": "en",
    }
    assert _json(routes["lead"].calls[0].request) == {
        "clientId": 161,
        "agentId": "AG7",
        "leadReferenceId": "REF1",
        "callId": "CA123",
        "language": "en",
    }
    assert _json(routes["edit"].calls[0].request) == {
        "leadId": 5,
        "fieldId": 21,
        "metaKey": "email",
        "value": "ada@example.com",
    }
    assert _json(routes["save"].calls[0].request) == {
        "parentLeadId": 9,
        "leadId": 5,
        "questionId": 4,
        "question": "Is your email address ada@example.com?",
        "answer": "Yes",
    }
    assert _json(routes["final"].calls[0].request) == {
        "referenceId": "REF1",
        "language": "en",
        "callType": "agent-ai-inbound",
        "callId": "CA123",
        "dispositionId": 42,
        "callDropped": "no",
    }


@pytest.mark.asyncio
async def test_not_found_is_clean_false(
    monkeypatch: pytest.MonkeyPatch, redis: FakeAsyncRedis
) -> None:
    settings = _settings(monkeypatch)
    url = f"{_BASE}/api/ai-agent/validate-client"
    async with httpx.AsyncClient() as http:
        call = _client(settings, http, redis).for_call("CA1")
        with respx.mock() as mock:
            route = mock.post(url).mock(
                return_value=httpx.Response(404, json={"status": "success", "isValid": False})
            )
            assert await call.validate_client(161) is False
            assert await call.validate_client(161) is False
    assert route.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"status": "failed", "detail": _BODY_TOKEN}),
        httpx.Response(500, content=_BODY_TOKEN.encode()),
        httpx.Response(200, content=_BODY_TOKEN.encode()),
    ],
)
async def test_uncertain_message_has_no_body(
    monkeypatch: pytest.MonkeyPatch,
    redis: FakeAsyncRedis,
    response: httpx.Response,
) -> None:
    settings = _settings(monkeypatch)
    url = f"{_BASE}/api/ai-agent/validate-client"
    async with httpx.AsyncClient() as http:
        call = _client(settings, http, redis).for_call("CA1")
        with respx.mock() as mock:
            route = mock.post(url).mock(return_value=response)
            with pytest.raises(TPVUncertain) as first:
                await call.validate_client(884422)
            with pytest.raises(TPVUncertain) as second:
                await call.validate_client(884422)
    assert route.call_count == 1
    assert _BODY_TOKEN not in str(first.value)
    assert _BODY_TOKEN not in str(second.value)
    assert "884422" not in str(first.value)


@pytest.mark.asyncio
async def test_mutation_uncertain_message_has_no_body(
    monkeypatch: pytest.MonkeyPatch, redis: FakeAsyncRedis
) -> None:
    settings = _settings(monkeypatch)
    url = f"{_BASE}/api/ai-agent/save-answers"
    body = httpx.Response(
        200,
        json={"status": "success", "success": False, "detail": _BODY_TOKEN},
    )
    answer = SaveAnswer(parent_lead_id=1, lead_id=2, question_id=3, question="Q", answer="Yes")
    async with httpx.AsyncClient() as http:
        call = _client(settings, http, redis).for_call("CA1")
        with respx.mock() as mock:
            mock.post(url).mock(return_value=body)
            with pytest.raises(TPVUncertain) as caught:
                await call.save_answer(answer)
    assert _BODY_TOKEN not in str(caught.value)
    assert "Q" not in str(caught.value)


@pytest.mark.asyncio
async def test_redirect_is_not_followed(
    monkeypatch: pytest.MonkeyPatch, redis: FakeAsyncRedis
) -> None:
    settings = _settings(monkeypatch)
    url = f"{_BASE}/api/ai-agent/save-call-event"
    async with httpx.AsyncClient() as http:
        call = _client(settings, http, redis).for_call("CA1")
        with respx.mock(assert_all_called=False) as mock:
            route = mock.post(url).mock(
                return_value=httpx.Response(
                    302,
                    headers={"location": "https://evil.example/steal"},
                    json={"leak": _BODY_TOKEN},
                )
            )
            evil = mock.post("https://evil.example/steal").mock(
                return_value=httpx.Response(200, json={"success": True})
            )
            with pytest.raises(TPVUncertain) as caught:
                await call.call_event("created")
            with pytest.raises(TPVUncertain):
                await call.call_event("created")
    assert _BODY_TOKEN not in str(caught.value)
    assert route.call_count == 1
    assert evil.call_count == 0


@pytest.mark.asyncio
async def test_timeout_is_uncertain_and_not_retried(
    monkeypatch: pytest.MonkeyPatch, redis: FakeAsyncRedis
) -> None:
    settings = _settings(monkeypatch)
    url = f"{_BASE}/api/ai-agent/validate-agent"
    async with httpx.AsyncClient() as http:
        call = _client(settings, http, redis).for_call("CA1")
        with respx.mock() as mock:
            route = mock.post(url).mock(side_effect=httpx.TimeoutException("timed out"))
            with pytest.raises(TPVUncertain, match="timed out") as caught:
                await call.validate_agent(161, "AG7")
            with pytest.raises(TPVUncertain, match="timed out"):
                await call.validate_agent(161, "AG7")
    assert route.call_count == 1
    assert "AG7" not in str(caught.value)
    assert _SECRET not in str(caught.value)


@pytest.mark.asyncio
async def test_transport_error_is_uncertain(
    monkeypatch: pytest.MonkeyPatch, redis: FakeAsyncRedis
) -> None:
    settings = _settings(monkeypatch)
    url = f"{_BASE}/api/ai-agent/validate-lead"
    async with httpx.AsyncClient() as http:
        call = _client(settings, http, redis).for_call("CA1")
        with respx.mock() as mock:
            mock.post(url).mock(side_effect=httpx.ConnectError("connection refused"))
            with pytest.raises(TPVUncertain, match="request failed") as caught:
                await call.validate_lead(161, "AG7", "REF1")
    assert "REF1" not in str(caught.value)
    assert "connection refused" not in str(caught.value)


@pytest.mark.asyncio
async def test_payload_conflict_on_changed_answer(
    monkeypatch: pytest.MonkeyPatch, redis: FakeAsyncRedis
) -> None:
    settings = _settings(monkeypatch)
    url = f"{_BASE}/api/ai-agent/save-answers"
    first = SaveAnswer(parent_lead_id=1, lead_id=2, question_id=3, question="Q", answer="Yes")
    changed = first.model_copy(update={"answer": "No"})
    async with httpx.AsyncClient() as http:
        call = _client(settings, http, redis).for_call("CA1")
        with respx.mock() as mock:
            route = mock.post(url).mock(
                return_value=httpx.Response(200, json={"status": "success"})
            )
            await call.save_answer(first)
            with pytest.raises(ReceiptConflict, match="receipt conflict"):
                await call.save_answer(changed)
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_disconnected_replay_two_seconds_apart(
    monkeypatch: pytest.MonkeyPatch, redis: FakeAsyncRedis
) -> None:
    clock = {"now": 1_700_000_000.0}

    def fake_time() -> float:
        return clock["now"]

    monkeypatch.setattr("claire.tpv.client.time.time", fake_time)
    settings = _settings(monkeypatch)
    url = f"{_BASE}/api/ai-agent/save-call-event"
    async with httpx.AsyncClient() as http:
        client = _client(settings, http, redis)
        with respx.mock() as mock:
            route = mock.post(url).mock(return_value=httpx.Response(200, json={"success": True}))
            await client.for_call("CA_REPLAY").call_event("disconnected")
            clock["now"] += 2
            await client.for_call("CA_REPLAY").call_event("disconnected", disposition_id=9)
    assert route.call_count == 1
    body = _json(route.calls[0].request)
    assert body["timestamp"] == 1_700_000_000
    assert "dispositionId" not in body
    assert body["callId"] == "CA_REPLAY"


@pytest.mark.asyncio
async def test_concurrent_tasks_one_http(
    monkeypatch: pytest.MonkeyPatch, redis: FakeAsyncRedis
) -> None:
    settings = _settings(monkeypatch)
    url = f"{_BASE}/api/ai-agent/validate-client"

    async def handler(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"status": "success", "isValid": True})

    async with httpx.AsyncClient() as http:
        call = _client(settings, http, redis).for_call("CA1")
        with respx.mock() as mock:
            route = mock.post(url).mock(side_effect=handler)
            results = await asyncio.gather(call.validate_client(161), call.validate_client(161))
    assert results == [True, True]
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_concurrent_calls_do_not_mix_sids(
    monkeypatch: pytest.MonkeyPatch, redis: FakeAsyncRedis
) -> None:
    monkeypatch.setattr("claire.tpv.client.time.time", lambda: 1_700_000_100)
    settings = _settings(monkeypatch)
    events = f"{_BASE}/api/ai-agent/save-call-event"
    final = f"{_BASE}/api/ai-agent/verification"
    entered = 0
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal entered
        entered += 1
        if entered == 4:
            release.set()
        await asyncio.wait_for(release.wait(), timeout=2)
        if request.url.path.endswith("verification"):
            return httpx.Response(200, json={"status": "success"})
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient() as http:
        client = _client(settings, http, redis)
        assert not hasattr(client, "call_sid")
        one = client.for_call("CA_ONE")
        two = client.for_call("CA_TWO")
        with respx.mock() as mock:
            mock.post(events).mock(side_effect=handler)
            mock.post(final).mock(side_effect=handler)
            await asyncio.gather(
                one.call_event("created"),
                two.call_event("created"),
                one.verification("REF1", "CA_ONE", 10, "no"),
                two.verification("REF2", "CA_TWO", 11, "yes"),
            )
            event_ids = [
                _json(call.request)["callId"]
                for call in mock.calls
                if "save-call-event" in str(call.request.url)
            ]
            finals = {
                _json(call.request)["callId"]: _json(call.request)
                for call in mock.calls
                if str(call.request.url).endswith("/verification")
            }
    assert sorted(event_ids) == ["CA_ONE", "CA_TWO"]
    assert finals["CA_ONE"]["referenceId"] == "REF1"
    assert finals["CA_ONE"]["dispositionId"] == 10
    assert finals["CA_ONE"]["callDropped"] == "no"
    assert finals["CA_TWO"]["referenceId"] == "REF2"
    assert finals["CA_TWO"]["dispositionId"] == 11
    assert finals["CA_TWO"]["callDropped"] == "yes"
    assert await redis.get("tpv:receipt:CA_ONE:final")
    assert await redis.get("tpv:receipt:CA_TWO:final")
    assert await redis.get("tpv:receipt:CA_ONE:event:created")
    assert await redis.get("tpv:receipt:CA_TWO:event:created")


@pytest.mark.asyncio
async def test_logs_omit_receipt_keys_and_secrets(
    monkeypatch: pytest.MonkeyPatch, redis: FakeAsyncRedis
) -> None:
    settings = _settings(monkeypatch)
    url = f"{_BASE}/api/ai-agent/validate-client"
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)))
    try:
        async with httpx.AsyncClient() as http:
            call = _client(settings, http, redis).for_call("CA_LOG")
            with respx.mock() as mock:
                mock.post(url).mock(
                    return_value=httpx.Response(
                        200, json={"status": "success", "isValid": True, "detail": _BODY_TOKEN}
                    )
                )
                assert await call.validate_client(884422) is True
    finally:
        logger.remove(sink)
    text = "".join(lines)
    assert "tpv validate-client http 200" in text
    assert "validate:client:" not in text
    assert "884422" not in text
    assert _BODY_TOKEN not in text
    assert _SECRET not in text
    assert _API_KEY not in text
