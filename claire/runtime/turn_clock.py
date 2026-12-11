"""Per-turn timings. Never stores transcript text."""

from __future__ import annotations

import time
from typing import Any


def _clock(flow: Any, *, fresh: bool = False) -> dict[str, Any]:
    state = flow.state
    current = state.get("turn_clock")
    if fresh or not isinstance(current, dict):
        current = {}
        state["turn_clock"] = current
    return current


def mark_user_stopped(flow: Any, *, fresh: bool = True) -> None:
    clock = _clock(flow, fresh=fresh)
    if clock.get("stopped_at") is None:
        clock["stopped_at"] = time.monotonic()


def mark_decision(flow: Any) -> None:
    clock = _clock(flow)
    if clock.get("decision_at") is not None:
        return
    now = time.monotonic()
    clock["decision_at"] = now
    stopped = clock.get("stopped_at")
    if isinstance(stopped, float):
        clock["stt_to_decision_ms"] = max(0, int((now - stopped) * 1000))


def mark_tpv_start(flow: Any) -> None:
    clock = _clock(flow)
    now = time.monotonic()
    if clock.get("tpv_started_at") is None:
        clock["tpv_started_at"] = now
        stopped = clock.get("stopped_at")
        if isinstance(stopped, float):
            clock["user_stopped_to_tpv_ms"] = max(0, int((now - stopped) * 1000))
    clock["tpv_attempt_started_at"] = now


def mark_tpv_end(flow: Any) -> None:
    clock = _clock(flow)
    started = clock.pop("tpv_attempt_started_at", None)
    if not isinstance(started, float):
        return
    spent = max(0, int((time.monotonic() - started) * 1000))
    clock["tpv_ms"] = int(clock.get("tpv_ms") or 0) + spent


def mark_llm_start(flow: Any) -> None:
    clock = _clock(flow)
    if clock.get("llm_started_at") is None:
        clock["llm_started_at"] = time.monotonic()


def mark_llm_end(flow: Any) -> None:
    clock = _clock(flow)
    started = clock.get("llm_started_at")
    if isinstance(started, float) and clock.get("llm_ms") is None:
        clock["llm_ms"] = max(0, int((time.monotonic() - started) * 1000))


def turn_metrics(flow: Any, *, to_first_audio_ms: int) -> dict[str, int]:
    clock = flow.state.get("turn_clock") if flow is not None else None
    if not isinstance(clock, dict):
        clock = {}
    return {
        "stt_to_decision_ms": int(clock.get("stt_to_decision_ms") or 0),
        "llm_ms": int(clock.get("llm_ms") or 0),
        "tpv_ms": int(clock.get("tpv_ms") or 0),
        "to_first_audio_ms": to_first_audio_ms,
    }


def diagnostic_timings(flow: Any) -> dict[str, int]:
    clock = flow.state.get("turn_clock") if flow is not None else None
    if not isinstance(clock, dict):
        clock = {}
    return {
        "user_stopped_to_tpv_ms": int(clock.get("user_stopped_to_tpv_ms") or 0),
        "llm_ms": int(clock.get("llm_ms") or 0),
        "tpv_ms": int(clock.get("tpv_ms") or 0),
    }
