"""Drain wait is capped and logs the active count while it waits."""

from __future__ import annotations

import time

import pytest

from claire.server.state import Drain


@pytest.mark.asyncio
async def test_drain_wait_is_capped() -> None:
    drain = Drain()
    drain.enter()
    started = time.monotonic()
    await drain.wait(0.05, log_interval=0.02)
    assert time.monotonic() - started < 1
    assert drain.active == 1
