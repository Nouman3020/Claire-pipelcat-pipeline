"""Customer finalize. Runs only inside the single close path, after ``claim_finalize``.

``close_from_flow`` calls ``settle`` once per call, in the claimed close task, so the
writes happen exactly once and before ``CallStore.end`` and ``disconnected``.
Only ``COMMIT_MODE=finalize`` writes. A close before the script ended aborts the
engine (outcome incomplete); a caller hang-up then becomes ``customerhangup``, which
writes only when that disposition is approved.
"""

from __future__ import annotations

from typing import Any

from loguru import logger

from claire.config import disposition_policy
from claire.domain.models import Outcome
from claire.script.engine import CustomerEngine
from claire.script.finalize import FinalResult, FinalStatus, finalize
from claire.store.calls import CallState

_STATUS_FLAGS = {
    FinalStatus.DISPOSITION_UNRESOLVED: "disposition_unresolved",
    FinalStatus.COMMIT_FAILED: "commit_failed",
    FinalStatus.VERIFICATION_FAILED: "verification_failed",
}


async def settle(fm: Any, *, hangup: bool) -> FinalResult | None:
    """Finalize the customer stage. None when the call never reached it."""
    engine = fm.state.get("engine")
    if not isinstance(engine, CustomerEngine):
        return None
    if not engine.finished:
        engine.abort()
    outcome = engine.outcome or Outcome.INCOMPLETE
    result = await _finalize(fm, engine, outcome, hangup=hangup)
    fm.state["final_result"] = result
    fm.state["final_status"] = result.status
    fm.state["outcome"] = outcome
    if result.disposition_id is not None:
        fm.state["disposition_id"] = result.disposition_id
    await _remember(fm, engine, result)
    _log(
        fm,
        "customer settle status={} category={} disposition={} saved={}",
        result.status.value,
        result.category or "",
        result.disposition_id if result.disposition_id is not None else "",
        len(result.saved),
    )
    return result


async def _finalize(
    fm: Any,
    engine: CustomerEngine,
    outcome: Outcome,
    *,
    hangup: bool,
) -> FinalResult:
    settings = fm.state.get("settings")
    if settings is None or getattr(settings, "commit_mode", "finalize") != "finalize":
        return FinalResult(status=FinalStatus.SKIPPED)
    client = fm.state.get("tpv")
    call_sid = fm.state.get("call_sid")
    stored = await _stored_call(fm)
    lead_reference = _lead_reference(fm, stored)
    if client is None or not isinstance(call_sid, str) or not lead_reference:
        return FinalResult(status=FinalStatus.SKIPPED)
    try:
        return await finalize(
            engine.script,
            list(engine.staged),
            outcome,
            call_sid=call_sid,
            lead_reference=lead_reference,
            port=client,
            policy=disposition_policy(settings),
            hangup=hangup,
            already_saved=set(stored.saved_keys) if stored is not None else set(),
            withheld=engine.withheld_tags(),
        )
    except Exception as exc:
        _log(fm, "finalize failed: {}", type(exc).__name__)
        return FinalResult(status=FinalStatus.COMMIT_FAILED)


async def _remember(fm: Any, engine: CustomerEngine, result: FinalResult) -> None:
    from claire.runtime.rep_stage import remember

    flags = list(engine.flags)
    status_flag = _STATUS_FLAGS.get(result.status)
    if status_flag:
        flags.append(status_flag)

    def apply(state: CallState) -> None:
        state.staged_answers = list(engine.staged)
        state.outcome = engine.outcome
        if result.saved:
            state.saved_keys = list(dict.fromkeys([*state.saved_keys, *result.saved]))
        for flag in flags:
            if flag not in state.flags:
                state.flags.append(flag)
        state.final_status = result.status
        if result.disposition_id is not None:
            state.disposition_id = result.disposition_id

    await remember(fm, apply)


async def _stored_call(fm: Any) -> CallState | None:
    """The Redis record (saved keys from an earlier attempt, lead reference)."""
    calls = fm.state.get("calls")
    call_sid = fm.state.get("call_sid")
    if calls is None or not isinstance(call_sid, str):
        return None
    try:
        return await calls.get(call_sid)
    except Exception as exc:
        _log(fm, "call record read failed: {}", type(exc).__name__)
        return None


def _lead_reference(fm: Any, stored: CallState | None) -> str:
    raw = fm.state.get("lead_reference")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    value = stored.lead_reference if stored is not None else None
    return value.strip() if isinstance(value, str) else ""


def _log(fm: Any, message: str, *args: object) -> None:
    call_sid = fm.state.get("call_sid")
    if not isinstance(call_sid, str):
        call_sid = ""
    logger.bind(call_sid=call_sid).info(message, *args)
