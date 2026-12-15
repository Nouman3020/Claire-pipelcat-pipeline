"""One close per call. The media path claims first; a later caller returns.

Sequence, exactly once for the winner of ``claim_finalize``:
claim -> settle (customer finalize: save-answers, verification) -> ``CallStore.end``
-> record file -> ``claim_disconnect_event`` -> call-events ``disconnected``.

On the media path the whole sequence runs in one task, shielded from cancellation.
A second close on the same call (a hang-up during the closing, a repeated
disconnect) waits for that task and never writes.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from claire.domain.models import Outcome
from claire.script.finalize import FinalStatus
from claire.store.calls import CallEnded, CallNotFound, CallState, CallStore, CallUnreadable, Stage
from claire.store.records import write_call_record


@dataclass(frozen=True)
class Settled:
    """What finalize decided. Sealed into the call record and the disconnected event."""

    outcome: Outcome
    final_status: FinalStatus
    disposition_id: int | None


Settle = Callable[[], Awaitable[Settled | None]]


async def close_call(
    calls: CallStore,
    *,
    call_sid: str,
    data_dir: Path,
    tpv: Any | None,
    flag: str | None = None,
    outcome: Outcome = Outcome.INCOMPLETE,
    final_status: FinalStatus = FinalStatus.SKIPPED,
    disposition_id: int | None = None,
    record_transcripts: bool = False,
    settle: Settle | None = None,
) -> bool:
    """Close once. Returns False when another path already claimed finalize."""
    try:
        claimed = await calls.claim_finalize(call_sid)
    except Exception as exc:
        logger.bind(call_sid=call_sid).error("finalize claim failed: {}", type(exc).__name__)
        return False
    if not claimed:
        return False
    if flag:
        await _add_flag(calls, call_sid, flag)
    if settle is not None:
        settled = await _run_settle(call_sid, settle)
        if settled is not None:
            outcome = settled.outcome
            final_status = settled.final_status
            disposition_id = settled.disposition_id
    state = await _seal(calls, call_sid, outcome, final_status, disposition_id)
    if state is None:
        return True
    try:
        await write_call_record(
            data_dir,
            state,
            record_transcripts=record_transcripts,
        )
    except Exception as exc:
        logger.bind(call_sid=call_sid).error("call record failed: {}", type(exc).__name__)
    await _disconnected(calls, call_sid, tpv, state.disposition_id)
    return True


async def close_from_flow(fm: Any, *, flag: str | None) -> bool:
    """Close using the objects the media path stored on the flow.

    The first close runs in its own task; cancelling the caller (the runner
    stopping, a hang-up) does not stop a finalize halfway. Any later close waits
    for that task and returns False.
    """
    running = fm.state.get("close_task")
    if isinstance(running, asyncio.Task):
        with contextlib.suppress(Exception):
            await asyncio.shield(running)
        return False
    caller = asyncio.current_task()
    task = asyncio.create_task(_close_once(fm, flag=flag, keep=caller))
    fm.state["close_task"] = task
    return await asyncio.shield(task)


async def _close_once(fm: Any, *, flag: str | None, keep: asyncio.Task[Any] | None) -> bool:
    from claire.runtime.turn_guard import cancel_call_tasks

    await cancel_call_tasks(fm, keep=keep)
    await _stop_side_channels(fm, keep=keep)
    call_sid = fm.state.get("call_sid")
    calls = fm.state.get("calls")
    settings = fm.state.get("settings")
    if not isinstance(call_sid, str) or calls is None or settings is None:
        logger.bind(call_sid=call_sid if isinstance(call_sid, str) else "").error(
            "close skipped, call context missing"
        )
        return False
    hangup = flag == "caller_hangup"

    async def settle() -> Settled | None:
        from claire.runtime.lifecycle import settle as settle_customer

        result = await settle_customer(fm, hangup=hangup)
        if result is None:
            return None
        return Settled(
            outcome=_outcome(fm.state.get("outcome")),
            final_status=result.status,
            disposition_id=result.disposition_id,
        )

    raw_disposition = fm.state.get("disposition_id")
    disposition_id = raw_disposition if isinstance(raw_disposition, int) else None
    return await close_call(
        calls,
        call_sid=call_sid,
        data_dir=settings.data_dir,
        tpv=fm.state.get("tpv"),
        flag=flag,
        outcome=_outcome(fm.state.get("outcome")),
        final_status=_final_status(fm.state.get("final_status")),
        disposition_id=disposition_id,
        record_transcripts=bool(settings.record_transcripts),
        settle=settle,
    )


async def _run_settle(call_sid: str, settle: Settle) -> Settled | None:
    try:
        return await settle()
    except Exception as exc:
        logger.bind(call_sid=call_sid).error("close settle failed: {}", type(exc).__name__)
        return None


async def _stop_side_channels(fm: Any, *, keep: asyncio.Task[Any] | None = None) -> None:
    """Nova is a side socket. Closing the call must close it, once.

    `keep` is the task ending the call (e.g. the hold timeout): it is not cancelled.
    """
    handle = fm.state.get("lead_hold_handle")
    if handle is not None:
        handle.cancel()
        fm.state["lead_hold_handle"] = None
        fm.state["lead_hold_token"] = None
    task = fm.state.get("customer_hold_task")
    if task is not None and not task.done() and task not in (asyncio.current_task(), keep):
        task.cancel()
        with contextlib.suppress(Exception):
            await task
    nova = fm.state.get("nova")
    stop = getattr(nova, "stop", None)
    if not callable(stop):
        return
    try:
        await stop()
    except Exception as exc:
        call_sid = fm.state.get("call_sid")
        logger.bind(call_sid=call_sid if isinstance(call_sid, str) else "").error(
            "nova close failed: {}", type(exc).__name__
        )


async def _add_flag(calls: CallStore, call_sid: str, flag: str) -> None:
    def apply(state: CallState) -> None:
        if flag not in state.flags:
            state.flags.append(flag)

    try:
        await calls.update(call_sid, apply)
    except (CallEnded, CallNotFound):
        return
    except Exception as exc:
        logger.bind(call_sid=call_sid).error("close flag failed: {}", type(exc).__name__)


async def _seal(
    calls: CallStore,
    call_sid: str,
    outcome: Outcome,
    final_status: FinalStatus,
    disposition_id: int | None,
) -> CallState | None:
    try:
        state = await calls.get(call_sid)
    except CallUnreadable:
        logger.bind(call_sid=call_sid).error("close skipped, call unreadable")
        return None
    except Exception as exc:
        logger.bind(call_sid=call_sid).error("close read failed: {}", type(exc).__name__)
        return None
    if state is None:
        logger.bind(call_sid=call_sid).error("close skipped, call missing")
        return None
    if state.stage is Stage.ENDED:
        return state
    answers = list(state.staged_answers)
    try:
        ended = await calls.end(call_sid, outcome, final_status, disposition_id)
    except CallNotFound:
        logger.bind(call_sid=call_sid).error("close skipped, call missing")
        return None
    except Exception as exc:
        logger.bind(call_sid=call_sid).error("close end failed: {}", type(exc).__name__)
        return None
    return ended.model_copy(update={"staged_answers": answers})


async def _disconnected(
    calls: CallStore,
    call_sid: str,
    tpv: Any | None,
    disposition_id: int | None,
) -> None:
    try:
        claimed = await calls.claim_disconnect_event(call_sid)
    except Exception as exc:
        logger.bind(call_sid=call_sid).error("disconnect claim failed: {}", type(exc).__name__)
        return
    if not claimed or tpv is None:
        return
    try:
        await tpv.call_event("disconnected", disposition_id)
    except Exception as exc:
        logger.bind(call_sid=call_sid).info("disconnect event not sent: {}", type(exc).__name__)


def _final_status(value: object) -> FinalStatus:
    if isinstance(value, FinalStatus):
        return value
    if isinstance(value, str):
        try:
            return FinalStatus(value)
        except ValueError:
            return FinalStatus.SKIPPED
    return FinalStatus.SKIPPED


def _outcome(value: object) -> Outcome:
    if isinstance(value, Outcome):
        return value
    if isinstance(value, str):
        try:
            return Outcome(value)
        except ValueError:
            return Outcome.INCOMPLETE
    return Outcome.INCOMPLETE
