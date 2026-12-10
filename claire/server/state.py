"""Process-wide server state: draining and the active-call count."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from loguru import logger
from redis.asyncio import Redis

from claire.config import Settings
from claire.store.calls import CallStore
from claire.tpv.client import TPV360Client


@dataclass
class CallDeps:
    """Shared clients handed to one media-socket run. Phase 5 keeps this shape."""

    settings: Settings
    http: object
    redis: Redis
    tpv: TPV360Client
    calls: CallStore


@dataclass
class Drain:
    """Stop new calls, then wait for the ones already on a media socket.

    The wait is capped by the caller. While calls remain, the count is logged
    on `log_interval` (30 s in production).
    """

    draining: bool = False
    active: int = 0
    _idle: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        self._idle.set()

    def begin(self) -> None:
        self.draining = True

    def enter(self) -> None:
        self.active += 1
        self._idle.clear()

    def leave(self) -> None:
        if self.active > 0:
            self.active -= 1
        if self.active == 0:
            self._idle.set()

    async def wait(self, limit: float, *, log_interval: float = 30) -> None:
        """Return when no calls are active, or when `limit` seconds have passed."""
        if self.active == 0 or limit <= 0:
            if self.active:
                logger.warning("drain timed out active_calls={}", self.active)
            return
        deadline = time.monotonic() + limit
        next_log = time.monotonic()
        while self.active > 0:
            now = time.monotonic()
            if now >= deadline:
                logger.warning("drain timed out active_calls={}", self.active)
                return
            if now >= next_log:
                logger.info("draining active_calls={}", self.active)
                next_log = now + log_interval
            remaining = min(log_interval, deadline - time.monotonic())
            try:
                await asyncio.wait_for(self._idle.wait(), timeout=max(remaining, 0))
            except TimeoutError:
                continue


@dataclass
class ServerState:
    deps: CallDeps
    drain: Drain = field(default_factory=Drain)
    disconnect_tasks: set[asyncio.Task[None]] = field(default_factory=set)
    pending_disconnects: set[str] = field(default_factory=set)
