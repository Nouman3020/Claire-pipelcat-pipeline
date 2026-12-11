"""Every end path writes one record and sends one disconnected event."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fakeredis import FakeAsyncRedis

from claire.config import Settings
from claire.runtime.close import close_from_flow
from claire.runtime.rep_stage import submit_client_id
from claire.store.calls import CallState, CallStore, Stage
from claire.tpv.ack import TPVUncertain


class _TPV:
    def __init__(self, results: list[Any]) -> None:
        self._results = list(results)
        self.events: list[tuple[str, int | None]] = []

    async def validate_client(self, client_id: int) -> bool:
        del client_id
        item = self._results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def call_event(self, event_type: str, disposition_id: int | None = None) -> None:
        self.events.append((event_type, disposition_id))


async def _flow(tmp_path: Path, results: list[Any]) -> tuple[CallStore, _TPV, SimpleNamespace]:
    redis = FakeAsyncRedis(decode_responses=True)
    calls = CallStore(redis, ttl_seconds=60)
    await calls.create("CA1")

    def mark(state: CallState) -> None:
        state.stage = Stage.REP_CLIENT

    await calls.update("CA1", mark)
    tpv = _TPV(results)
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        rep_max_attempts=1,
        opening_text="Hello from the test.",
        filler_after_ms=60_000,
    )
    fm = SimpleNamespace()
    fm.state = {
        "call_sid": "CA1",
        "worker": AsyncMock(),
        "settings": settings,
        "tpv": tpv,
        "calls": calls,
        "attempts": {},
    }
    return calls, tpv, fm


def _records(tmp_path: Path) -> list[Path]:
    return [path for path in tmp_path.rglob("*.json") if "transcript" not in path.name]


@pytest.mark.asyncio
async def test_caller_hangup_mid_rep_closes_once(tmp_path: Path) -> None:
    calls, tpv, fm = await _flow(tmp_path, [])
    fm.state["closed"] = True
    assert await close_from_flow(fm, flag="caller_hangup") is True
    assert await close_from_flow(fm, flag="caller_hangup") is False
    state = await calls.get("CA1")
    assert state is not None
    assert state.stage is Stage.ENDED
    assert state.flags == ["caller_hangup"]
    assert tpv.events == [("disconnected", None)]
    assert len(_records(tmp_path)) == 1


@pytest.mark.asyncio
async def test_failed_gate_closes_once(tmp_path: Path) -> None:
    calls, tpv, fm = await _flow(tmp_path, [False])
    result, _node = await submit_client_id({"client_id": "161", "confirmed": True}, fm)
    assert result == {"status": "ended"}
    assert await close_from_flow(fm, flag="again") is False
    state = await calls.get("CA1")
    assert state is not None
    assert "failed_gate" in state.flags
    assert tpv.events == [("disconnected", None)]
    assert len(_records(tmp_path)) == 1


@pytest.mark.asyncio
async def test_tpv_uncertain_closes_once(tmp_path: Path) -> None:
    calls, tpv, fm = await _flow(tmp_path, [TPVUncertain("timed out")])
    result, _node = await submit_client_id({"client_id": "161", "confirmed": True}, fm)
    assert result == {"status": "ended"}
    assert await close_from_flow(fm, flag="again") is False
    state = await calls.get("CA1")
    assert state is not None
    assert "tpv_uncertain" in state.flags
    assert tpv.events == [("disconnected", None)]
    assert len(_records(tmp_path)) == 1
