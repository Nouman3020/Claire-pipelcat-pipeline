"""Redis idempotency receipts for TPV360.

The key is claimed with SET NX before the operation runs. The same payload hash
replays the stored result, including a stored uncertain failure, and never calls
the operation again. A different payload is a conflict. Receipt keys are not logged.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, TypeVar

from redis.asyncio import Redis
from redis.exceptions import WatchError

from claire.tpv.ack import TPVUncertain

T = TypeVar("T")

_PENDING = object()


class ReceiptConflict(Exception):
    """The same receipt key was reused with a different payload."""


class ReceiptInFlight(Exception):
    """Another caller holds this receipt and did not finish within the wait."""


def payload_hash(payload: Mapping[str, Any]) -> str:
    """Stable hash of a JSON object. Key order does not matter."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _text(value: str | bytes | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return value


def _safe_uncertain(exc: TPVUncertain) -> str:
    text = str(exc).replace("\n", " ").strip()
    if not text or any(char in text for char in "{}[]"):
        return "uncertain"
    return text[:180]


class ReceiptStore:
    """One receipt namespace per call. `wait_timeout` should be the TPV request timeout.

    The in-flight marker uses a short TTL that still outlives one request, so a
    crashed claim expires and a concurrent caller cannot send a second request.
    """

    def __init__(
        self,
        redis: Redis,
        *,
        ttl_seconds: int,
        wait_timeout: float,
        inflight_ttl: int | None = None,
        poll_interval: float = 0.02,
    ) -> None:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be positive")
        if wait_timeout <= 0:
            raise ValueError("wait_timeout must be positive")
        self._redis = redis
        self._ttl = ttl_seconds
        self._wait_timeout = wait_timeout
        self._inflight_ttl = (
            inflight_ttl if inflight_ttl is not None else max(30, int(wait_timeout) + 5)
        )
        self._poll = poll_interval

    async def run(
        self,
        call_sid: str,
        key: str,
        payload: Mapping[str, Any],
        fn: Callable[[], Awaitable[T]],
    ) -> T:
        """Claim `key`, call `fn` once, and store the result. Never logs `key`."""
        digest = payload_hash(payload)
        redis_key = self._receipt_key(call_sid, key)
        token = uuid.uuid4().hex
        marker = json.dumps(
            {"state": "inflight", "hash": digest, "token": token},
            separators=(",", ":"),
        )
        claimed = await self._redis.set(redis_key, marker, nx=True, ex=self._inflight_ttl)
        if not claimed:
            return await self._wait(redis_key, digest)
        try:
            result = await fn()
        except TPVUncertain as exc:
            await self._replace_if_owner(
                redis_key,
                token,
                json.dumps(
                    {
                        "state": "uncertain",
                        "hash": digest,
                        "token": token,
                        "message": _safe_uncertain(exc),
                    },
                    separators=(",", ":"),
                ),
            )
            raise
        except BaseException:
            await self._replace_if_owner(redis_key, token, None)
            raise
        await self._replace_if_owner(
            redis_key,
            token,
            json.dumps(
                {"state": "done", "hash": digest, "token": token, "result": result},
                separators=(",", ":"),
            ),
        )
        return result

    async def stable_payload(
        self,
        call_sid: str,
        key: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Return the first payload stored for `key`, or store `payload` if it is first."""
        redis_key = f"tpv:event-body:{call_sid}:{key}"
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        await self._redis.set(redis_key, encoded, nx=True, ex=self._ttl)
        stored = _text(await self._redis.get(redis_key))
        if stored is None:
            return dict(payload)
        try:
            loaded = json.loads(stored)
        except json.JSONDecodeError:
            raise TPVUncertain("event payload unreadable") from None
        if not isinstance(loaded, dict):
            raise TPVUncertain("event payload unreadable") from None
        return loaded

    def _receipt_key(self, call_sid: str, key: str) -> str:
        return f"tpv:receipt:{call_sid}:{key}"

    async def _wait(self, redis_key: str, digest: str) -> Any:
        deadline = time.monotonic() + self._wait_timeout
        while True:
            ready = await self._read_ready(redis_key, digest)
            if ready is not _PENDING:
                return ready
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ReceiptInFlight("receipt still in flight")
            await asyncio.sleep(min(self._poll, remaining))

    async def _read_ready(self, redis_key: str, digest: str) -> Any:
        raw = _text(await self._redis.get(redis_key))
        if raw is None:
            return _PENDING
        try:
            document = json.loads(raw)
        except json.JSONDecodeError:
            raise TPVUncertain("receipt unreadable") from None
        if not isinstance(document, dict):
            raise TPVUncertain("receipt unreadable") from None
        if document.get("hash") != digest:
            raise ReceiptConflict("receipt conflict")
        state = document.get("state")
        if state == "done":
            return document.get("result")
        if state == "uncertain":
            message = document.get("message")
            raise TPVUncertain(message if isinstance(message, str) and message else "uncertain")
        return _PENDING

    async def _replace_if_owner(self, redis_key: str, token: str, encoded: str | None) -> None:
        for _ in range(3):
            try:
                async with self._redis.pipeline(transaction=True) as pipe:
                    await pipe.watch(redis_key)
                    current = await pipe.get(redis_key)
                    if not self._is_owner(current, token):
                        await pipe.reset()
                        return
                    pipe.multi()
                    if encoded is None:
                        pipe.delete(redis_key)
                    else:
                        pipe.set(redis_key, encoded, ex=self._ttl)
                    await pipe.execute()
                    return
            except WatchError:
                continue

    def _is_owner(self, raw: str | bytes | None, token: str) -> bool:
        text = _text(raw)
        if text is None:
            return False
        try:
            document = json.loads(text)
        except json.JSONDecodeError:
            return False
        if not isinstance(document, dict):
            return False
        return document.get("state") == "inflight" and document.get("token") == token
