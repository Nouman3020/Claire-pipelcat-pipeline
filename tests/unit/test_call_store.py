"""Call records in Redis: locking, TTL, and single-use media tokens."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from fakeredis import FakeAsyncRedis

from claire.domain.models import Outcome, SaveAnswer
from claire.script.finalize import FinalStatus
from claire.store.calls import (
    ENDED_TTL_SECONDS,
    MEDIA_TOKEN_TTL_SECONDS,
    CallConflict,
    CallEnded,
    CallExists,
    CallNotFound,
    CallState,
    CallStore,
    CallUnreadable,
    Stage,
)


def _store(
    redis: FakeAsyncRedis | None = None, **overrides: object
) -> tuple[FakeAsyncRedis, CallStore]:
    client = redis if redis is not None else FakeAsyncRedis(decode_responses=True)
    store = CallStore(
        client,
        ttl_seconds=int(overrides.get("ttl_seconds", 3600)),
        token_ttl_seconds=int(overrides.get("token_ttl_seconds", MEDIA_TOKEN_TTL_SECONDS)),
    )
    return client, store


def _bump(field: str):
    def apply(state: CallState) -> None:
        state.attempts[field] = state.attempts.get(field, 0) + 1

    return apply


@pytest.mark.asyncio
async def test_create_get_round_trip() -> None:
    redis, store = _store()
    created = await store.create("CA1")
    loaded = await store.get("CA1")
    assert loaded is not None
    assert loaded.correlation_id == created.correlation_id
    assert loaded.stage is Stage.CREATED
    assert loaded.revision == 0
    assert loaded.client_id is None
    assert await redis.ttl("call:CA1") == 3600
    with pytest.raises(CallExists):
        await store.create("CA1")


@pytest.mark.asyncio
async def test_update_persists_fields_and_refreshes_ttl() -> None:
    redis, store = _store()
    await store.create("CA1")
    await redis.expire("call:CA1", 10)
    answer = SaveAnswer(
        parent_lead_id=1,
        lead_id=2,
        question_id=3,
        question="Is the email ada@example.com?",
        answer="Yes",
    )

    def apply(state: CallState) -> None:
        state.stage = Stage.ENDED
        state.client_id = 161
        state.agent_id = "A1309"
        state.lead_reference = "LEAD-9"
        state.attempts["client_id"] = 1
        state.flags.append("script_preflight_failed")
        state.staged_answers.append(answer)
        state.saved_keys.append("2:3")
        state.outcome = Outcome.VERIFIED
        state.disposition_id = 281
        state.final_status = FinalStatus.FINALIZED
        state.ended_at = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
        state.revision = 99
        state.correlation_id = "changed"

    updated = await store.update("CA1", apply)
    assert updated.revision == 1
    assert updated.correlation_id != "changed"
    assert updated.client_id == 161
    assert updated.staged_answers == [answer]
    assert updated.outcome is Outcome.VERIFIED
    assert updated.final_status is FinalStatus.FINALIZED
    assert updated.ended_at == datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
    ttl = await redis.ttl("call:CA1")
    assert 3590 <= ttl <= 3600
    again = await store.get("CA1")
    assert again is not None
    assert again.revision == 1
    assert again.created_at == updated.created_at


@pytest.mark.asyncio
async def test_update_missing_call_raises() -> None:
    _redis, store = _store()
    with pytest.raises(CallNotFound):
        await store.update("CA404", _bump("client_id"))


@pytest.mark.asyncio
async def test_failed_update_does_not_write() -> None:
    _redis, store = _store()
    await store.create("CA1")

    def boom(state: CallState) -> None:
        state.flags.append("nope")
        raise RuntimeError("bad")

    with pytest.raises(RuntimeError, match="bad"):
        await store.update("CA1", boom)
    loaded = await store.get("CA1")
    assert loaded is not None
    assert loaded.flags == []
    assert loaded.revision == 0


@pytest.mark.asyncio
async def test_unreadable_record_is_not_returned() -> None:
    redis, store = _store()
    await redis.set("call:CA1", "{not-json", ex=60)
    with pytest.raises(CallUnreadable):
        await store.get("CA1")


@pytest.mark.asyncio
async def test_concurrent_updates_do_not_lose_writes() -> None:
    redis = FakeAsyncRedis(decode_responses=True)
    _plain, store = _store(redis)
    await store.create("CA1")
    gate = _Gate()
    gated = CallStore(_GatedRedis(redis, gate), ttl_seconds=3600)

    first = asyncio.create_task(gated.update("CA1", _bump("client_id")))
    await gate.first_loaded.wait()
    await store.update("CA1", _bump("client_id"))
    gate.allow_write.set()
    updated = await first
    loaded = await store.get("CA1")
    assert loaded is not None
    assert loaded.attempts["client_id"] == 2
    assert loaded.revision == 2
    assert updated.attempts["client_id"] == 2


@pytest.mark.asyncio
async def test_update_conflict_after_retries() -> None:
    redis = FakeAsyncRedis(decode_responses=True)
    await redis.set(
        "call:CA1",
        CallState(
            correlation_id="c1",
            call_sid="CA1",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        ).model_dump_json(),
    )

    class AlwaysChanged:
        def pipeline(self, transaction: bool = True):
            return _AlwaysChangedPipe(redis.pipeline(transaction=transaction), redis)

        def __getattr__(self, name: str):
            return getattr(redis, name)

    store = CallStore(AlwaysChanged(), ttl_seconds=60)
    with pytest.raises(CallConflict):
        await store.update("CA1", _bump("client_id"))


@pytest.mark.asyncio
async def test_media_token_is_single_use_and_ttl_is_set() -> None:
    redis, store = _store()
    await store.create("CA1")
    with pytest.raises(CallNotFound):
        await CallStore(redis, ttl_seconds=3600).issue_media_token("CA404")
    token = await store.issue_media_token("CA1")
    ttl = await redis.ttl(f"media:{token}")
    assert 50 <= ttl <= MEDIA_TOKEN_TTL_SECONDS
    assert await store.consume_media_token(token) == "CA1"
    assert await store.consume_media_token(token) is None
    assert await store.consume_media_token("") is None


@pytest.mark.asyncio
async def test_expired_media_token_returns_none() -> None:
    _redis, store = _store()
    await store.create("CA1")
    with patch("time.time", return_value=1_000_000.0):
        token = await store.issue_media_token("CA1")
    with patch("time.time", return_value=1_000_000.0 + MEDIA_TOKEN_TTL_SECONDS + 1):
        assert await store.consume_media_token(token) is None


@pytest.mark.asyncio
async def test_parallel_consume_returns_the_sid_once() -> None:
    _redis, store = _store()
    await store.create("CA1")
    token = await store.issue_media_token("CA1")
    results = await asyncio.gather(
        store.consume_media_token(token),
        store.consume_media_token(token),
    )
    assert results.count("CA1") == 1
    assert results.count(None) == 1


@pytest.mark.asyncio
async def test_end_clears_answers_and_caps_ttl() -> None:
    redis, store = _store()
    await store.create("CA1")
    answer = SaveAnswer(
        parent_lead_id=1,
        lead_id=2,
        question_id=3,
        question="Is the email ada@example.com?",
        answer="Yes",
    )
    await store.update("CA1", lambda state: state.staged_answers.append(answer))
    ended = await store.end("CA1", Outcome.INCOMPLETE, FinalStatus.SKIPPED, None)
    assert ended.stage is Stage.ENDED
    assert ended.staged_answers == []
    assert ended.outcome is Outcome.INCOMPLETE
    assert ended.final_status is FinalStatus.SKIPPED
    assert ended.disposition_id is None
    assert ended.stage_path[-1] is Stage.ENDED
    raw = await redis.get("call:CA1")
    assert isinstance(raw, str)
    assert "ada@example.com" not in raw
    assert "Is the email" not in raw
    ttl = await redis.ttl("call:CA1")
    assert 0 < ttl <= ENDED_TTL_SECONDS


@pytest.mark.asyncio
async def test_update_of_ended_call_raises() -> None:
    redis, store = _store()
    await store.create("CA1")
    await store.end("CA1", Outcome.VERIFIED, FinalStatus.FINALIZED, 281)
    with pytest.raises(CallEnded):
        await store.update("CA1", lambda state: state.__setattr__("stage", Stage.CUSTOMER))
    loaded = await store.get("CA1")
    assert loaded is not None
    assert loaded.stage is Stage.ENDED
    assert await redis.ttl("call:CA1") <= ENDED_TTL_SECONDS


@pytest.mark.asyncio
async def test_claims_are_once_only_under_concurrency() -> None:
    redis, store = _store()
    await store.create("CA1")
    finalize = await asyncio.gather(*(store.claim_finalize("CA1") for _ in range(8)))
    disconnect = await asyncio.gather(*(store.claim_disconnect_event("CA1") for _ in range(8)))
    assert finalize.count(True) == 1
    assert disconnect.count(True) == 1
    assert await store.claim_finalize("CA1") is False
    assert await store.claim_disconnect_event("CA1") is False
    assert 0 < await redis.ttl("call:CA1:claim:finalize") <= 3600
    assert 0 < await redis.ttl("call:CA1:claim:disconnect") <= 3600


@pytest.mark.asyncio
async def test_rejects_unsafe_call_sid() -> None:
    _redis, store = _store()
    with pytest.raises(ValueError, match="call_sid"):
        await store.create("../etc/passwd")


class _Gate:
    def __init__(self) -> None:
        self.first_loaded = asyncio.Event()
        self.allow_write = asyncio.Event()
        self.loads = 0


class _GatedRedis:
    def __init__(self, inner: FakeAsyncRedis, gate: _Gate) -> None:
        self._inner = inner
        self._gate = gate

    def pipeline(self, transaction: bool = True):
        return _GatedPipe(self._inner.pipeline(transaction=transaction), self._gate)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


class _GatedPipe:
    def __init__(self, pipe, gate: _Gate) -> None:
        self._pipe = pipe
        self._gate = gate

    async def __aenter__(self):
        await self._pipe.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return await self._pipe.__aexit__(exc_type, exc, tb)

    async def watch(self, key: str):
        return await self._pipe.watch(key)

    async def get(self, key: str):
        value = await self._pipe.get(key)
        self._gate.loads += 1
        if self._gate.loads == 1:
            self._gate.first_loaded.set()
            await self._gate.allow_write.wait()
        return value

    def multi(self):
        return self._pipe.multi()

    def set(self, *args, **kwargs):
        return self._pipe.set(*args, **kwargs)

    async def execute(self):
        return await self._pipe.execute()

    async def reset(self):
        return await self._pipe.reset()


class _AlwaysChangedPipe:
    def __init__(self, pipe, redis: FakeAsyncRedis) -> None:
        self._pipe = pipe
        self._redis = redis

    async def __aenter__(self):
        await self._pipe.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return await self._pipe.__aexit__(exc_type, exc, tb)

    async def watch(self, key: str):
        return await self._pipe.watch(key)

    async def get(self, key: str):
        value = await self._pipe.get(key)
        state = CallState.model_validate_json(value)
        state.revision += 1
        await self._redis.set(key, state.model_dump_json())
        return value

    def multi(self):
        return self._pipe.multi()

    def set(self, *args, **kwargs):
        return self._pipe.set(*args, **kwargs)

    async def execute(self):
        return await self._pipe.execute()

    async def reset(self):
        return await self._pipe.reset()
