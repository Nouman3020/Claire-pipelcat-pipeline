"""Customer finalize and call end. Writes happen once, then the existing close seals.

`COMMIT_MODE=finalize` is the only mode that calls `finalize()`. A caller hang-up
mid-script aborts and passes `hangup=True`. Disconnect is still sent once by
`close_call`, with `dispositionId` only when one was finalised.
"""

from __future__ import annotations

from typing import Any

from loguru import logger

from claire.config import disposition_policy
from claire.domain.models import Outcome
from claire.script.engine import CustomerEngine
from claire.script.finalize import FinalResult, FinalStatus, finalize
from claire.store.calls import CallState

_DONE = frozenset({Outcome.VERIFIED, Outcome.DECLINED})


async def settle(fm: Any, *, hangup: bool) -> FinalResult:
    """Run finalize at most once. A later close must not write again."""
    stored = fm.state.get("final_result")
    if fm.state.get("customer_committed") and isinstance(stored, FinalResult):
        return stored
    engine = fm.state.get("engine")
    if not isinstance(engine, CustomerEngine):
        result = FinalResult(status=FinalStatus.SKIPPED)
        _store(fm, result, Outcome.INCOMPLETE)
        return result
    if hangup and not engine.finished:
        engine.abort()
    outcome = engine.outcome or Outcome.INCOMPLETE
    fm.state["outcome"] = outcome
    result = await _finalize(fm, engine, outcome, hangup=hangup)
    _store(fm, result, outcome)
    await _remember(fm, engine)
    _log(fm, "customer settle status={} category={}", result.status.value, result.category or "")
    return result


async def on_caller_hangup(fm: Any) -> None:
    """Media socket closed. Mid-script becomes customerhangup; a finished call is left alone."""
    if fm.state.get("customer_committed"):
        return
    if not isinstance(fm.state.get("engine"), CustomerEngine):
        return
    await settle(fm, hangup=True)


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
    if outcome not in _DONE and not hangup:
        return FinalResult(status=FinalStatus.SKIPPED)
    client = fm.state.get("tpv")
    lead_reference = _lead_reference(fm)
    call_sid = fm.state.get("call_sid")
    if client is None or not isinstance(call_sid, str) or not lead_reference:
        return FinalResult(status=FinalStatus.SKIPPED, category=_category(outcome, hangup))
    saved = _saved_keys(fm)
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
            already_saved=saved,
        )
    except Exception as exc:
        _log(fm, "finalize failed: {}", type(exc).__name__)
        return FinalResult(status=FinalStatus.COMMIT_FAILED)


def _store(fm: Any, result: FinalResult, outcome: Outcome) -> None:
    fm.state["customer_committed"] = True
    fm.state["final_result"] = result
    fm.state["final_status"] = result.status
    fm.state["outcome"] = outcome
    if result.disposition_id is not None:
        fm.state["disposition_id"] = result.disposition_id


async def _remember(fm: Any, engine: CustomerEngine) -> None:
    from claire.runtime.rep_stage import remember

    result = fm.state.get("final_result")
    saved = list(result.saved) if isinstance(result, FinalResult) else []

    def apply(state: CallState) -> None:
        state.staged_answers = list(engine.staged)
        state.outcome = engine.outcome
        if saved:
            state.saved_keys = list(dict.fromkeys([*state.saved_keys, *saved]))
        for flag in engine.flags:
            if flag not in state.flags:
                state.flags.append(flag)
        status = fm.state.get("final_status")
        if isinstance(status, FinalStatus):
            state.final_status = status
        disposition = fm.state.get("disposition_id")
        if isinstance(disposition, int):
            state.disposition_id = disposition

    await remember(fm, apply)


def _saved_keys(fm: Any) -> set[str]:
    calls = fm.state.get("calls")
    state = getattr(calls, "state", None)
    keys = getattr(state, "saved_keys", None)
    if not isinstance(keys, list):
        return set()
    return {item for item in keys if isinstance(item, str)}


def _lead_reference(fm: Any) -> str:
    raw = fm.state.get("lead_reference")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    calls = fm.state.get("calls")
    state = getattr(calls, "state", None)
    stored = getattr(state, "lead_reference", None)
    return stored.strip() if isinstance(stored, str) else ""


def _category(outcome: Outcome, hangup: bool) -> str | None:
    if outcome is Outcome.VERIFIED:
        return "verified"
    if outcome is Outcome.DECLINED:
        return "decline"
    if hangup:
        return "customerhangup"
    return None


def _log(fm: Any, message: str, *args: object) -> None:
    call_sid = fm.state.get("call_sid")
    if not isinstance(call_sid, str):
        call_sid = ""
    logger.bind(call_sid=call_sid).info(message, *args)
