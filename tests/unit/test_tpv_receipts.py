"""Receipt claim, replay, conflict, and in-flight wait. No second call."""

import asyncio

import pytest
from fakeredis import FakeAsyncRedis

from claire.tpv.ack import TPVUncertain
from claire.tpv.receipts import ReceiptConflict, ReceiptInFlight, ReceiptStore


async def _store(**overrides: object) -> tuple[FakeAsyncRedis, ReceiptStore]:
    redis = FakeAsyncRedis(decode_responses=True)
    store = ReceiptStore(
        redis,
        ttl_seconds=int(overrides.get("ttl_seconds", 60)),
        wait_timeout=float(overrides.get("wait_timeout", 1)),
        inflight_ttl=int(overrides.get("inflight_ttl", 5)),
    )
    return redis, store


@pytest.mark.asyncio
async def test_replay_returns_stored_result_without_second_call() -> None:
    _redis, store = await _store()
    calls = 0

    async def operation() -> dict[str, bool]:
        nonlocal calls
        calls += 1
        return {"ok": True}

    first = await store.run("CA1", "event:created", {"a": 1, "b": 2}, operation)
    second = await store.run("CA1", "event:created", {"b": 2, "a": 1}, operation)
    assert first == second == {"ok": True}
    assert calls == 1


@pytest.mark.asyncio
async def test_changed_payload_is_conflict_and_does_not_run() -> None:
    _redis, store = await _store()
    calls = 0

    async def operation() -> str:
        nonlocal calls
        calls += 1
        return "stored"

    await store.run("CA1", "answer:1:2", {"answer": "Yes"}, operation)
    with pytest.raises(ReceiptConflict, match="receipt conflict"):
        await store.run("CA1", "answer:1:2", {"answer": "No"}, operation)
    assert calls == 1


@pytest.mark.asyncio
async def test_uncertain_is_stored_and_not_rerun() -> None:
    _redis, store = await _store()
    calls = 0

    async def operation() -> None:
        nonlocal calls
        calls += 1
        raise TPVUncertain("validate-client timed out")

    with pytest.raises(TPVUncertain, match="timed out"):
        await store.run("CA1", "validate:client:1", {"clientId": 1}, operation)
    with pytest.raises(TPVUncertain, match="timed out"):
        await store.run("CA1", "validate:client:1", {"clientId": 1}, operation)
    assert calls == 1


@pytest.mark.asyncio
async def test_concurrent_callers_run_once() -> None:
    _redis, store = await _store(wait_timeout=2)
    calls = 0
    started = asyncio.Event()

    async def operation() -> dict[str, int]:
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.sleep(0.05)
        return {"n": 1}

    async def second() -> dict[str, int]:
        await started.wait()
        return await store.run("CA1", "final", {"callId": "CA1"}, operation)

    first_task = asyncio.create_task(store.run("CA1", "final", {"callId": "CA1"}, operation))
    await started.wait()
    second_task = asyncio.create_task(second())
    assert await first_task == {"n": 1}
    assert await second_task == {"n": 1}
    assert calls == 1


@pytest.mark.asyncio
async def test_waiter_times_out_without_a_second_call() -> None:
    _redis, store = await _store(wait_timeout=0.15, inflight_ttl=5)
    calls = 0
    started = asyncio.Event()

    async def operation() -> str:
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.sleep(2)
        return "late"

    owner = asyncio.create_task(store.run("CA1", "event:disconnected", {"n": 1}, operation))
    await started.wait()
    with pytest.raises(ReceiptInFlight, match="in flight"):
        await store.run("CA1", "event:disconnected", {"n": 1}, operation)
    assert calls == 1
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner


@pytest.mark.asyncio
async def test_inflight_marker_ttl_is_short() -> None:
    redis, store = await _store(ttl_seconds=60, inflight_ttl=5)
    seen: list[int] = []

    async def operation() -> str:
        keys = await redis.keys("tpv:receipt:*")
        assert len(keys) == 1
        ttl = await redis.ttl(keys[0])
        seen.append(int(ttl))
        return "done"

    await store.run("CA1", "event:created", {"n": 1}, operation)
    keys = await redis.keys("tpv:receipt:*")
    finished = int(await redis.ttl(keys[0]))
    assert seen and 0 < seen[0] <= 5
    assert 5 < finished <= 60


@pytest.mark.asyncio
async def test_inflight_hash_mismatch_is_conflict() -> None:
    _redis, store = await _store(wait_timeout=1, inflight_ttl=5)
    started = asyncio.Event()
    calls = 0

    async def operation() -> str:
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.sleep(0.2)
        return "ok"

    owner = asyncio.create_task(store.run("CA1", "final", {"a": 1}, operation))
    await started.wait()
    with pytest.raises(ReceiptConflict):
        await store.run("CA1", "final", {"a": 2}, operation)
    assert calls == 1
    await owner
