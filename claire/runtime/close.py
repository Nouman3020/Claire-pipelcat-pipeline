"""One close per call. The media path claims first; a later caller returns.

Sequence, exactly once for the winner of ``claim_finalize``:
claim -> (Phase 6 finalize writes go here) -> ``CallStore.end`` -> record file
-> ``claim_disconnect_event`` -> call-events ``disconnected``.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

from loguru import logger

from claire.domain.models import Outcome
from claire.script.finalize import FinalStatus
from claire.store.calls import CallEnded, CallNotFound, CallState, CallStore, CallUnreadable, Stage
from claire.store.records import write_call_record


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
    # Phase 6 runs save-answers and verification here, on the media path,
    # before the record is sealed. Phase 5 writes nothing to TPV360.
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
    """Close using the objects the media path stored on the flow."""
    from claire.runtime.turn_guard import cancel_call_tasks

    await cancel_call_tasks(fm)
    await _stop_side_channels(fm)
    call_sid = fm.state.get("call_sid")
    calls = fm.state.get("calls")
    settings = fm.state.get("settings")
    if not isinstance(call_sid, str) or calls is None or settings is None:
        logger.bind(call_sid=call_sid if isinstance(call_sid, str) else "").error(
            "close skipped, call context missing"
        )
        return False
    if flag == "caller_hangup":
        from claire.runtime.lifecycle import on_caller_hangup

        await on_caller_hangup(fm)
    raw_disposition = fm.state.get("disposition_id")
    disposition_id = raw_disposition if isinstance(raw_disposition, int) else None
    outcome = _outcome(fm.state.get("outcome"))
    return await close_call(
        calls,
        call_sid=call_sid,
        data_dir=settings.data_dir,
        tpv=fm.state.get("tpv"),
        flag=flag,
        outcome=outcome,
        final_status=_final_status(fm.state.get("final_status")),
        disposition_id=disposition_id,
        record_transcripts=bool(settings.record_transcripts),
    )


async def _stop_side_channels(fm: Any) -> None:
    """Nova is a side socket. Closing the call must close it, once."""
    handle = fm.state.get("lead_hold_handle")
    if handle is not None:
        handle.cancel()
        fm.state["lead_hold_handle"] = None
        fm.state["lead_hold_token"] = None
    task = fm.state.get("customer_hold_task")
    if task is not None and not task.done() and task is not asyncio.current_task():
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
