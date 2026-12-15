"""Fast-path tasks and the silence watchdog. Neither runs inside a pipeline frame."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from loguru import logger

from claire.runtime.node_ref import current_node

SILENCE_WATCHDOG_S = 3.0
SILENCE_LINE = "Sorry, one moment."


def spawn_fast(flow: Any, kind: str) -> asyncio.Task[None]:
    """Keep a reference so the task is not collected, and so a later turn can see it."""
    task = asyncio.create_task(run_fast_turn(flow, kind))
    tasks = flow.state.setdefault("fast_tasks", set())
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return task


def fast_busy(flow: Any) -> bool:
    tasks = flow.state.get("fast_tasks")
    return isinstance(tasks, set) and any(not task.done() for task in tasks)


def arm_silence_watchdog(flow: Any) -> None:
    """One watchdog per handled turn. A newer turn replaces the previous wait."""
    previous = flow.state.get("silence_watchdog")
    if isinstance(previous, asyncio.Task) and not previous.done():
        previous.cancel()
    task = asyncio.create_task(_silence_watchdog(flow))
    flow.state["silence_watchdog"] = task


async def cancel_call_tasks(flow: Any, *, keep: asyncio.Task[Any] | None = None) -> None:
    """Call end cancels the fast-path task and the watchdog. A new turn does not.

    The task that is ending the call (`keep`, or the current task) is never cancelled:
    it still has to speak the goodbye and move to the end node.
    """
    flow.state["call_closing"] = True
    spared = {asyncio.current_task(), keep}
    watch = flow.state.get("silence_watchdog")
    if isinstance(watch, asyncio.Task) and not watch.done() and watch not in spared:
        watch.cancel()
    tasks = [task for task in list(flow.state.get("fast_tasks") or []) if task not in spared]
    for task in tasks:
        if not task.done():
            task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
    if isinstance(watch, asyncio.Task) and watch not in spared:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await watch


async def run_fast_turn(flow: Any, kind: str) -> None:
    arm_silence_watchdog(flow)
    try:
        await _submit_fast(flow, kind)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _log(flow, "fast path failed: {}", type(exc).__name__)
    tasks = flow.state.get("fast_tasks")
    current = asyncio.current_task()
    if isinstance(tasks, set) and current is not None:
        tasks.discard(current)
    if flow.state.get("call_closing") or flow.state.get("ended") or flow.state.get("closed"):
        return
    await _start_deferred(flow)


async def _submit_fast(flow: Any, kind: str) -> None:
    from claire.runtime.rep_stage import (
        _handler_failed,
        _surface_node,
        submit_agent_id,
        submit_client_id,
        submit_lead_reference,
    )

    if kind == "yesno":
        from claire.runtime.customer_stage import customer_handler_failed, submit_fast_yes_no

        try:
            result = await submit_fast_yes_no(flow)
        except Exception as exc:
            _log(flow, "fast path failed: {}", type(exc).__name__)
            result = await customer_handler_failed(flow, exc)
        from claire.runtime.customer_stage import surface_customer

        await surface_customer(flow, result)
        return
    handler = {
        "client": submit_client_id,
        "agent": submit_agent_id,
        "lead": submit_lead_reference,
    }[kind]
    try:
        result = await handler({}, flow)
    except Exception as exc:
        _log(flow, "fast path failed: {}", type(exc).__name__)
        result = await _handler_failed(flow, exc)
    await _surface_node(flow, result)


async def _start_deferred(flow: Any) -> None:
    """A turn that arrived while this task ran is the next turn, not a cancel."""
    text = flow.state.pop("deferred_transcript", None)
    if not isinstance(text, str) or not text:
        return
    flow.state["last_transcript"] = text
    from claire.runtime.id_fast import contains_hold_phrase, should_take_fast_path
    from claire.runtime.nova_id import KIND_FOR_NODE

    node = current_node(flow)
    kind = KIND_FOR_NODE.get(node, "")
    if node.startswith("customer_"):
        from claire.runtime.customer_stage import fast_kind

        customer_kind = fast_kind(node, text)
        if customer_kind and not fast_busy(flow):
            spawn_fast(flow, customer_kind)
            return
        if contains_hold_phrase(text):
            from claire.runtime.customer_stage import hold_on as customer_hold

            await customer_hold({}, flow)
            return
        from claire.runtime.customer_stage import clarify as customer_clarify

        await customer_clarify({}, flow)
        return
    if (
        kind
        and should_take_fast_path(text)
        and (not fast_busy(flow) or flow.state.get("lead_hold_token"))
    ):
        spawn_fast(flow, kind)
        return
    if contains_hold_phrase(text):
        from claire.runtime.rep_stage import hold_on

        await hold_on({}, flow)
        return
    from claire.runtime.rep_stage import clarify

    await clarify({}, flow)


async def _silence_watchdog(flow: Any) -> None:
    speech = flow.state.get("speech")
    arm = getattr(speech, "arm_watch", None)
    if callable(arm):
        arm()
    try:
        await asyncio.sleep(SILENCE_WATCHDOG_S)
    except asyncio.CancelledError:
        return
    if flow.state.get("call_closing") or flow.state.get("ended") or flow.state.get("closed"):
        return
    started = getattr(speech, "bot_has_started", None)
    if callable(started) and started():
        return
    node = current_node(flow) or "unknown"
    _log(flow, "silence_watchdog node={}", node)
    from claire.runtime.rep_stage import _speak, node_question

    question = node_question(flow)
    text = SILENCE_LINE if not question else f"{SILENCE_LINE} {question}"
    await _speak(flow, text)


def _log(flow: Any, message: str, *args: object) -> None:
    call_sid = flow.state.get("call_sid")
    if not isinstance(call_sid, str):
        call_sid = ""
    logger.bind(call_sid=call_sid).error(message, *args)
