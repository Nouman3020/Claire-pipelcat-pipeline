"""One media socket: call-events created, then the sales rep stage.

Checked against the installed pipecat 1.18 sources (not guessed):
`pipecat/runner/utils.py` (`parse_telephony_websocket` caches on the websocket),
`pipecat/flows/manager.py` (`FlowManager.initialize`),
`pipecat/frames/frames.py` (`TTSSpeakFrame`, `EndFrame`).
Pipeline construction lives in `claire/runtime/pipeline.py`.
"""

from __future__ import annotations

from typing import Any

from fastapi import WebSocket
from loguru import logger
from pipecat.frames.frames import EndFrame, TTSSpeakFrame
from pipecat.runner.utils import parse_telephony_websocket

from claire.runtime.close import close_from_flow
from claire.runtime.customer_stage import cancel_customer_hold
from claire.runtime.pipeline import CallRuntime, build_runtime
from claire.runtime.rep_stage import (
    UNABLE_LINE,
    cancel_handover,
    cancel_hold,
    opening_node,
    remember,
)
from claire.server.state import CallDeps
from claire.store.calls import CallState, Stage


async def run_call(websocket: WebSocket, call_sid: str, deps: CallDeps) -> None:
    """Blocking call-events created, then the rep stage. Failure hangs up."""
    try:
        _transport_type, call_data = await parse_telephony_websocket(websocket)
        stream_sid = call_data.stream_id
        if not isinstance(stream_sid, str) or not stream_sid:
            logger.bind(call_sid=call_sid).error("media stream id missing")
            return
        runtime = build_runtime(websocket, call_sid, stream_sid, deps.settings)
        _wire(runtime, deps)
        await runtime.runner.add_workers(runtime.worker)
        await runtime.runner.run()
    except Exception as exc:
        logger.bind(call_sid=call_sid).error("pipeline failed: {}", type(exc).__name__)
    finally:
        try:
            await websocket.close()
        except Exception:
            logger.bind(call_sid=call_sid).info("media socket already closed")


def _wire(runtime: CallRuntime, deps: CallDeps) -> None:
    runtime.flow.state.update(
        settings=deps.settings,
        calls=deps.calls,
        call_sid=runtime.call_sid,
    )

    @runtime.transport.event_handler("on_client_connected")
    async def on_connected(_transport: object, _client: object) -> None:
        await begin_call(runtime, deps)

    @runtime.transport.event_handler("on_client_disconnected")
    async def on_disconnected(_transport: object, _client: object) -> None:
        if runtime.flow.state.get("tpv") is None:
            try:
                runtime.flow.state["tpv"] = deps.tpv.for_call(runtime.call_sid)
            except Exception as exc:
                logger.bind(call_sid=runtime.call_sid).error(
                    "disconnect client failed: {}", type(exc).__name__
                )
        await media_closed(runtime.flow)
        await runtime.runner.cancel()


async def media_closed(flow: Any) -> None:
    """The caller's line closed. Close once; a close already running is waited for.

    Mid-script this is a customer hang-up (finalize decides whether anything is
    written). After the script ended it only waits for the running finalize, so the
    runner is cancelled after the writes, never in the middle of them.
    """
    flow.state["closed"] = True
    await cancel_handover(flow)
    await cancel_hold(flow)
    await cancel_customer_hold(flow)
    await close_from_flow(flow, flag="caller_hangup")


async def begin_call(runtime: CallRuntime, deps: CallDeps) -> None:
    """Send call-events created. Not acknowledged -> apology and hang up."""
    flow = runtime.flow
    try:
        tpv = deps.tpv.for_call(runtime.call_sid)
    except Exception as exc:
        logger.bind(call_sid=runtime.call_sid).error(
            "call-events created failed: {}", type(exc).__name__
        )
        await _unable(runtime, deps, "call_event_failed")
        return
    flow.state.update(settings=deps.settings, tpv=tpv, calls=deps.calls)
    flow.state.setdefault("attempts", {})
    try:
        await tpv.call_event("created")
    except Exception as exc:
        logger.bind(call_sid=runtime.call_sid).error(
            "call-events created failed: {}", type(exc).__name__
        )
        await _unable(runtime, deps, "call_event_failed")
        return
    if flow.state.get("closed"):
        await close_from_flow(flow, flag="caller_hangup")
        return

    def apply(state: CallState) -> None:
        state.stage = Stage.REP_CLIENT

    await remember(flow, apply)
    try:
        await flow.initialize(opening_node(deps.settings))
    except Exception as exc:
        logger.bind(call_sid=runtime.call_sid).error(
            "rep stage failed to start: {}", type(exc).__name__
        )
        await _unable(runtime, deps, "rep_start_failed")


async def _unable(runtime: CallRuntime, deps: CallDeps, flag: str) -> None:
    runtime.flow.state["ended"] = True
    runtime.flow.state["calls"] = deps.calls
    runtime.flow.state["call_sid"] = runtime.call_sid
    runtime.flow.state["settings"] = deps.settings
    await close_from_flow(runtime.flow, flag=flag)
    try:
        await runtime.worker.queue_frames(
            [
                TTSSpeakFrame(text=UNABLE_LINE, append_to_context=False),
                EndFrame(reason="call-events"),
            ]
        )
    except Exception as exc:
        logger.bind(call_sid=runtime.call_sid).error("unable to hang up: {}", type(exc).__name__)
