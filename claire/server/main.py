"""HTTP edge: Twilio voice webhook, media socket, status callback, health.

Uvicorn runs `claire.server.main:app`. SIGTERM marks the process draining so
new calls get an apology, then waits for media sockets already accepted.
The wait is capped at the container graceful timeout (Dockerfile
`--timeout-graceful-shutdown 1800`). uvicorn's websocket `shutdown` still
closes sockets with 1012 once it starts (`websockets_impl.py`); the signal
handler below delays that until the wait finishes or the cap is hit.
"""

from __future__ import annotations

import asyncio
import signal
from collections.abc import Callable
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, Response
from loguru import logger
from redis.asyncio import Redis

from claire.config import Settings, get_settings, missing_required
from claire.observability import setup_logging
from claire.runtime.call import run_call
from claire.runtime.close import close_call
from claire.server.state import CallDeps, Drain, ServerState
from claire.server.twilio import (
    TwilioAuth,
    apology_twiml,
    check_request,
    hangup_twiml,
    media_twiml,
    public_url,
    read_form,
)
from claire.store.calls import (
    CallEnded,
    CallExists,
    CallNotFound,
    CallStore,
    CallUnreadable,
    Stage,
    require_call_sid,
)
from claire.store.records import prune_records
from claire.tpv.client import TPV360Client
from claire.tpv.receipts import ReceiptStore

# Matches Dockerfile `--timeout-graceful-shutdown` and compose `stop_grace_period`.
GRACEFUL_SHUTDOWN_SECONDS = 1800
DRAIN_LOG_INTERVAL_SECONDS = 30
PRUNE_INTERVAL_SECONDS = 24 * 60 * 60
DISCONNECT_WAIT_SECONDS = 60.0
DISCONNECT_POLL_SECONDS = 0.05
_TERMINAL_STATUSES = frozenset({"completed", "failed", "busy", "no-answer"})


def create_app() -> FastAPI:
    app = FastAPI(lifespan=lifespan)
    app.add_api_route("/health", health, methods=["GET"])
    app.add_api_route("/twilio/voice", twilio_voice, methods=["POST"])
    app.add_api_route("/twilio/status", twilio_status, methods=["POST"])
    app.add_api_websocket_route("/twilio/media", twilio_media)
    return app


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = getattr(app.state, "settings", None) or get_settings()
    missing = missing_required(settings)
    if missing:
        raise RuntimeError("missing required settings: " + ", ".join(missing))
    setup_logging(settings.log_level, log_format=settings.log_format)
    await _prune_once(settings)
    timeout = httpx.Timeout(settings.tpv360_timeout_seconds)
    http = httpx.AsyncClient(timeout=timeout, follow_redirects=False)
    factory = getattr(app.state, "redis_factory", None)
    redis = (
        factory()
        if factory is not None
        else Redis.from_url(settings.redis_url, decode_responses=True)
    )
    prune_stop = asyncio.Event()
    prune_task: asyncio.Task[None] | None = None
    restore_signals: Callable[[], None] | None = None
    try:
        try:
            await redis.ping()
        except Exception:
            logger.error("redis unavailable")
            raise RuntimeError("redis unavailable") from None
        receipts = ReceiptStore(
            redis,
            ttl_seconds=settings.redis_call_ttl_seconds,
            wait_timeout=settings.tpv360_timeout_seconds,
        )
        deps = CallDeps(
            settings=settings,
            http=http,
            redis=redis,
            tpv=TPV360Client(settings, http, receipts),
            calls=CallStore(redis, ttl_seconds=settings.redis_call_ttl_seconds),
        )
        server = ServerState(deps=deps)
        app.state.server = server
        prune_task = asyncio.create_task(_prune_loop(settings, prune_stop), name="record-prune")
        restore_signals = _install_drain_signals(server.drain)
        yield
    finally:
        server = getattr(app.state, "server", None)
        if isinstance(server, ServerState):
            server.drain.begin()
            await server.drain.wait(
                GRACEFUL_SHUTDOWN_SECONDS, log_interval=DRAIN_LOG_INTERVAL_SECONDS
            )
            await _flush_disconnects(server)
        prune_stop.set()
        if prune_task is not None:
            prune_task.cancel()
            await asyncio.gather(prune_task, return_exceptions=True)
        if restore_signals is not None:
            restore_signals()
        await http.aclose()
        await redis.aclose()


def _install_drain_signals(drain: Drain) -> Callable[[], None]:
    """Delay uvicorn's SIGTERM until active calls finish or the cap is hit.

    Installed only on the main thread. Tests running under a portal skip this.
    A second signal forwards immediately.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return lambda: None
    previous: dict[int, signal.Handlers] = {}
    forwarded = False

    def forward(sig: int) -> None:
        nonlocal forwarded
        if forwarded:
            return
        forwarded = True
        handler = previous.get(sig, signal.SIG_DFL)
        signal.signal(sig, handler)
        if callable(handler):
            handler(sig, None)

    async def hold_then_forward(sig: int) -> None:
        try:
            await drain.wait(GRACEFUL_SHUTDOWN_SECONDS, log_interval=DRAIN_LOG_INTERVAL_SECONDS)
        finally:
            forward(sig)

    def on_signal(sig: int, _frame: object) -> None:
        if drain.draining:
            forward(sig)
            return
        drain.begin()
        logger.info("draining active_calls={}", drain.active)
        loop.call_soon_threadsafe(lambda: asyncio.create_task(hold_then_forward(sig)))

    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, on_signal)
    except ValueError:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        return lambda: None

    def restore() -> None:
        if forwarded:
            return
        for sig, handler in previous.items():
            signal.signal(sig, handler)

    return restore


async def _prune_once(settings: Settings) -> None:
    try:
        removed = await prune_records(
            settings.data_dir, retention_days=settings.data_retention_days
        )
    except Exception:
        logger.error("record prune failed")
        return
    logger.info("record prune removed {}", removed)


async def _prune_loop(settings: Settings, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=PRUNE_INTERVAL_SECONDS)
        except TimeoutError:
            await _prune_once(settings)


async def health(request: Request) -> JSONResponse:
    server = _server(request)
    draining = server.drain.draining
    body = {
        "status": "draining" if draining else "ok",
        "active_calls": server.drain.active,
    }
    return JSONResponse(body, status_code=503 if draining else 200)


async def twilio_voice(request: Request) -> Response:
    server = _server(request)
    settings = server.deps.settings
    params = await read_form(request)
    auth = check_request(request, params, public_url(settings, "/twilio/voice"), settings)
    if auth is not TwilioAuth.OK or params is None:
        _log_auth(auth)
        return Response(status_code=403)
    if server.drain.draining:
        return _xml(apology_twiml())
    try:
        call_sid = require_call_sid(params.get("CallSid", ""))
    except ValueError:
        logger.info("voice webhook rejected")
        return Response(status_code=400)
    try:
        await _ensure_call(server, call_sid)
        token = await server.deps.calls.issue_media_token(call_sid)
    except CallEnded:
        return _xml(hangup_twiml())
    except CallUnreadable:
        logger.bind(call_sid=call_sid).error("call record unreadable")
        return _xml(apology_twiml())
    except Exception as exc:
        logger.bind(call_sid=call_sid).error("voice webhook failed: {}", type(exc).__name__)
        return _xml(apology_twiml())
    return _xml(media_twiml(settings.public_host, token))


async def twilio_status(request: Request) -> Response:
    server = _server(request)
    settings = server.deps.settings
    params = await read_form(request)
    auth = check_request(request, params, public_url(settings, "/twilio/status"), settings)
    if auth is not TwilioAuth.OK or params is None:
        _log_auth(auth)
        return Response(status_code=403)
    status = params.get("CallStatus", "").lower()
    if status not in _TERMINAL_STATUSES:
        return Response(status_code=204)
    try:
        call_sid = require_call_sid(params.get("CallSid", ""))
    except ValueError:
        logger.info("status webhook rejected")
        return Response(status_code=400)
    try:
        state = await server.deps.calls.get(call_sid)
    except CallUnreadable:
        logger.bind(call_sid=call_sid).error("call record unreadable")
        state = None
    if state is not None and state.stage is Stage.ENDED:
        return Response(status_code=204)
    _schedule_disconnect(server, call_sid)
    return Response(status_code=204)


async def twilio_media(websocket: WebSocket) -> None:
    server = _server_ws(websocket)
    await websocket.accept()
    try:
        transport_type, call_data = await parse_media(websocket)
    except Exception as exc:
        logger.error("media handshake failed: {}", type(exc).__name__)
        await _close(websocket)
        return
    body = call_data.body if isinstance(call_data.body, dict) else {}
    token = body.get("token")
    call_sid = call_data.call_id
    if transport_type != "twilio" or not isinstance(call_sid, str) or not isinstance(token, str):
        await _close(websocket)
        return
    try:
        require_call_sid(call_sid)
        owner = await server.deps.calls.consume_media_token(token)
    except ValueError:
        await _close(websocket)
        return
    if owner != call_sid:
        await _close(websocket)
        return
    server.drain.enter()
    try:
        await run_call(websocket, call_sid, server.deps)
    finally:
        server.drain.leave()


async def parse_media(websocket: WebSocket):
    from pipecat.runner.utils import parse_telephony_websocket

    return await parse_telephony_websocket(websocket)


async def _ensure_call(server: ServerState, call_sid: str) -> None:
    try:
        await server.deps.calls.create(call_sid)
    except CallExists:
        state = await server.deps.calls.get(call_sid)
        if state is None:
            raise CallNotFound(call_sid) from None
        if state.stage is Stage.ENDED:
            raise CallEnded(call_sid) from None


def _schedule_disconnect(server: ServerState, call_sid: str) -> None:
    server.pending_disconnects.add(call_sid)

    async def wait_then_send() -> None:
        try:
            await _wait_for_ended(server.deps.calls, call_sid)
            await _close_if_still_open(server, call_sid)
            server.pending_disconnects.discard(call_sid)
        except asyncio.CancelledError:
            raise

    task = asyncio.create_task(wait_then_send(), name="disconnect-event")
    server.disconnect_tasks.add(task)
    task.add_done_callback(server.disconnect_tasks.discard)


async def _wait_for_ended(calls, call_sid: str) -> None:
    deadline = asyncio.get_running_loop().time() + DISCONNECT_WAIT_SECONDS
    while True:
        try:
            state = await calls.get(call_sid)
        except CallUnreadable:
            return
        if state is not None and state.stage is Stage.ENDED:
            return
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return
        await asyncio.sleep(min(DISCONNECT_POLL_SECONDS, remaining))


async def _close_if_still_open(server: ServerState, call_sid: str) -> None:
    """Status backup. The media path must already have had its chance to close."""
    try:
        state = await server.deps.calls.get(call_sid)
    except CallUnreadable:
        logger.bind(call_sid=call_sid).error("call record unreadable")
        return
    if state is None or state.stage is Stage.ENDED:
        return
    settings = server.deps.settings
    try:
        tpv = server.deps.tpv.for_call(call_sid)
    except Exception as exc:
        logger.bind(call_sid=call_sid).error("disconnect client failed: {}", type(exc).__name__)
        tpv = None
    await close_call(
        server.deps.calls,
        call_sid=call_sid,
        data_dir=settings.data_dir,
        tpv=tpv,
        flag="status_backup",
        record_transcripts=settings.record_transcripts,
    )


async def _flush_disconnects(server: ServerState) -> None:
    tasks = list(server.disconnect_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    for call_sid in list(server.pending_disconnects):
        await _close_if_still_open(server, call_sid)
        server.pending_disconnects.discard(call_sid)


def _server(request: Request) -> ServerState:
    server = request.app.state.server
    if not isinstance(server, ServerState):
        raise RuntimeError("server is not ready")
    return server


def _server_ws(websocket: WebSocket) -> ServerState:
    server = websocket.app.state.server
    if not isinstance(server, ServerState):
        raise RuntimeError("server is not ready")
    return server


def _log_auth(auth: TwilioAuth) -> None:
    if auth is TwilioAuth.BAD_ACCOUNT:
        logger.info("twilio account mismatch")
    else:
        logger.info("twilio signature rejected")


def _xml(body: str) -> Response:
    return Response(content=body, media_type="text/xml")


async def _close(websocket: WebSocket) -> None:
    try:
        await websocket.close(code=1008)
    except Exception:
        return


app = create_app()
