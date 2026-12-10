"""Per-call state in Redis, plus one-time media tokens.

The record holds identifiers and staged answers for the life of the call. Do not log
the serialized state: it contains PI. `call_sid` is safe to log.
"""

from __future__ import annotations

import re
import secrets
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from redis.asyncio import Redis
from redis.exceptions import WatchError

from claire.domain.models import Outcome, SaveAnswer
from claire.script.finalize import FinalStatus

_CALL_SID = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
_UPDATE_ATTEMPTS = 8
MEDIA_TOKEN_TTL_SECONDS = 60
ENDED_TTL_SECONDS = 900


class Stage(StrEnum):
    CREATED = "created"
    REP_CLIENT = "rep_client"
    REP_AGENT = "rep_agent"
    REP_LEAD = "rep_lead"
    HANDOVER = "handover"
    CUSTOMER = "customer"
    FINALIZING = "finalizing"
    ENDED = "ended"


class CallExists(Exception):
    """A call record for this CallSid is already in Redis."""

    def __init__(self, call_sid: str) -> None:
        self.call_sid = call_sid
        super().__init__(f"call already exists: {call_sid}")


class CallNotFound(Exception):
    """No call record for this CallSid."""

    def __init__(self, call_sid: str) -> None:
        self.call_sid = call_sid
        super().__init__(f"call not found: {call_sid}")


class CallConflict(Exception):
    """Optimistic updates kept colliding past the retry limit."""

    def __init__(self, call_sid: str) -> None:
        self.call_sid = call_sid
        super().__init__(f"call update conflict: {call_sid}")


class CallUnreadable(Exception):
    """The Redis value is not a CallState. The body is not included: it may hold PI."""

    def __init__(self, call_sid: str) -> None:
        self.call_sid = call_sid
        super().__init__(f"call record unreadable: {call_sid}")


class CallEnded(Exception):
    """The call is already ended. `update` will not move it back to an earlier stage."""

    def __init__(self, call_sid: str) -> None:
        self.call_sid = call_sid
        super().__init__(f"call already ended: {call_sid}")


class CallState(BaseModel):
    """Durable fields for one Twilio call. `revision` is owned by CallStore.update."""

    model_config = ConfigDict(extra="forbid")

    correlation_id: str
    call_sid: str
    stage: Stage = Stage.CREATED
    stage_path: list[Stage] = Field(default_factory=list)
    revision: int = 0
    client_id: int | None = None
    agent_id: str | None = None
    lead_reference: str | None = None
    attempts: dict[str, int] = Field(default_factory=dict)
    flags: list[str] = Field(default_factory=list)
    staged_answers: list[SaveAnswer] = Field(default_factory=list)
    saved_keys: list[str] = Field(default_factory=list)
    outcome: Outcome | None = None
    disposition_id: int | None = None
    final_status: FinalStatus | None = None
    created_at: AwareDatetime
    updated_at: AwareDatetime
    ended_at: AwareDatetime | None = None


def require_call_sid(call_sid: str) -> str:
    """Reject empty or path-like CallSids. Twilio SIDs match; so do short test ids."""
    if not isinstance(call_sid, str) or re.fullmatch(_CALL_SID, call_sid) is None:
        raise ValueError("call_sid must be 1-64 letters, digits, '_' or '-'")
    return call_sid


def _text(value: str | bytes | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return value


def _load(call_sid: str, raw: str | bytes) -> CallState:
    try:
        state = CallState.model_validate_json(raw)
    except ValidationError:
        raise CallUnreadable(call_sid) from None
    if state.call_sid != call_sid:
        raise CallUnreadable(call_sid)
    return state


class CallStore:
    """Redis call records. `ttl_seconds` is `REDIS_CALL_TTL_SECONDS`, refreshed on each write."""

    def __init__(
        self,
        redis: Redis,
        *,
        ttl_seconds: int,
        token_ttl_seconds: int = MEDIA_TOKEN_TTL_SECONDS,
    ) -> None:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be positive")
        if token_ttl_seconds < 1:
            raise ValueError("token_ttl_seconds must be positive")
        self._redis = redis
        self._ttl = ttl_seconds
        self._token_ttl = token_ttl_seconds

    async def create(self, call_sid: str) -> CallState:
        """Insert a new call. Fails if `call_sid` is already stored."""
        sid = require_call_sid(call_sid)
        now = datetime.now(UTC)
        state = CallState(
            correlation_id=str(uuid.uuid4()),
            call_sid=sid,
            stage_path=[Stage.CREATED],
            created_at=now,
            updated_at=now,
        )
        claimed = await self._redis.set(
            self._call_key(sid),
            state.model_dump_json(),
            nx=True,
            ex=self._ttl,
        )
        if not claimed:
            raise CallExists(sid)
        return state

    async def get(self, call_sid: str) -> CallState | None:
        sid = require_call_sid(call_sid)
        raw = await self._redis.get(self._call_key(sid))
        if raw is None:
            return None
        return _load(sid, raw)

    async def update(self, call_sid: str, fn: Callable[[CallState], None]) -> CallState:
        """Apply `fn` to the stored snapshot and write it back.

        Uses WATCH/MULTI. `fn` may run more than once; only mutate the `CallState`
        it is given. `correlation_id`, `call_sid`, `created_at` and `revision` are
        restored by the store. A call already in `ended` cannot be updated.
        """
        sid = require_call_sid(call_sid)
        key = self._call_key(sid)
        for _ in range(_UPDATE_ATTEMPTS):
            try:
                async with self._redis.pipeline(transaction=True) as pipe:
                    await pipe.watch(key)
                    raw = await pipe.get(key)
                    if raw is None:
                        await pipe.reset()
                        raise CallNotFound(sid)
                    state = _load(sid, raw)
                    if state.stage is Stage.ENDED:
                        await pipe.reset()
                        raise CallEnded(sid)
                    created_at = state.created_at
                    correlation_id = state.correlation_id
                    revision = state.revision
                    previous = state.stage
                    stage_path = list(state.stage_path)
                    fn(state)
                    state.call_sid = sid
                    state.correlation_id = correlation_id
                    state.created_at = created_at
                    state.stage_path = stage_path or [previous]
                    if state.stage != previous and state.stage_path[-1] != state.stage:
                        state.stage_path.append(state.stage)
                    state.revision = revision + 1
                    state.updated_at = datetime.now(UTC)
                    encoded = state.model_dump_json()
                    pipe.multi()
                    pipe.set(key, encoded, ex=self._ttl)
                    await pipe.execute()
                    return state
            except WatchError:
                continue
        raise CallConflict(sid)

    async def end(
        self,
        call_sid: str,
        outcome: Outcome,
        final_status: FinalStatus,
        disposition_id: int | None,
    ) -> CallState:
        """Mark the call ended, drop staged answers, and keep the key for at most 900 seconds."""
        sid = require_call_sid(call_sid)
        key = self._call_key(sid)
        for _ in range(_UPDATE_ATTEMPTS):
            try:
                async with self._redis.pipeline(transaction=True) as pipe:
                    await pipe.watch(key)
                    raw = await pipe.get(key)
                    if raw is None:
                        await pipe.reset()
                        raise CallNotFound(sid)
                    state = _load(sid, raw)
                    _apply_end(state, outcome, final_status, disposition_id)
                    encoded = state.model_dump_json()
                    pipe.multi()
                    pipe.set(key, encoded, ex=ENDED_TTL_SECONDS)
                    await pipe.execute()
                    return state
            except WatchError:
                continue
        raise CallConflict(sid)

    async def claim_finalize(self, call_sid: str) -> bool:
        """True only for the first caller. The claim key uses the call TTL."""
        return await self._claim(call_sid, "finalize")

    async def claim_disconnect_event(self, call_sid: str) -> bool:
        """True only for the first disconnect-event caller. Independent of finalize."""
        return await self._claim(call_sid, "disconnect")

    async def _claim(self, call_sid: str, name: str) -> bool:
        sid = require_call_sid(call_sid)
        claimed = await self._redis.set(self._claim_key(sid, name), "1", nx=True, ex=self._ttl)
        return bool(claimed)

    async def issue_media_token(self, call_sid: str) -> str:
        """Mint a single-use token for the media socket. TTL is 60 seconds."""
        sid = require_call_sid(call_sid)
        if await self._redis.exists(self._call_key(sid)) == 0:
            raise CallNotFound(sid)
        for _ in range(3):
            token = secrets.token_urlsafe(32)
            claimed = await self._redis.set(
                self._token_key(token),
                sid,
                nx=True,
                ex=self._token_ttl,
            )
            if claimed:
                return token
        raise RuntimeError("could not issue media token")

    async def consume_media_token(self, token: str) -> str | None:
        """Return the CallSid and delete the token. A second use returns None."""
        if not token or any(char in token for char in "\r\n\x00"):
            return None
        return _text(await self._redis.getdel(self._token_key(token)))

    def _call_key(self, call_sid: str) -> str:
        return f"call:{call_sid}"

    def _token_key(self, token: str) -> str:
        return f"media:{token}"

    def _claim_key(self, call_sid: str, name: str) -> str:
        return f"call:{call_sid}:claim:{name}"


def _apply_end(
    state: CallState,
    outcome: Outcome,
    final_status: FinalStatus,
    disposition_id: int | None,
) -> None:
    previous = state.stage
    if not state.stage_path:
        state.stage_path = [previous]
    if state.stage_path[-1] is not Stage.ENDED:
        state.stage_path.append(Stage.ENDED)
    state.stage = Stage.ENDED
    state.staged_answers = []
    state.outcome = outcome
    state.final_status = final_status
    state.disposition_id = disposition_id
    now = datetime.now(UTC)
    if state.ended_at is None:
        state.ended_at = now
    state.revision += 1
    state.updated_at = now
