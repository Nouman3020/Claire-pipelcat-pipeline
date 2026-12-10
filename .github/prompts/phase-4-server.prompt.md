---
description: "Phase 4: FastAPI server, Twilio webhooks and media socket"
agent: agent
---

# Phase 4: server

## Goal
The HTTP edge: Twilio voice webhook, media WebSocket, status callback, health, graceful shutdown.

## Read first
`docs/FLOW.md` (section 0), `reference/pipecat_1_18_patterns.py` (section 1), `Dockerfile` (CMD runs `claire.server.main:app`), `claire/store/calls.py`, `claire/tpv/client.py`

## Do
1. `claire/server/main.py`: FastAPI `app` with lifespan that creates the shared `httpx.AsyncClient`, Redis, `TPV360Client`, `CallStore`; closes them on shutdown.
2. `POST /twilio/voice`: validate `X-Twilio-Signature` with `twilio.request_validator.RequestValidator` (URL = `https://{PUBLIC_HOST}/twilio/voice`); create the call record; issue a media token; return TwiML `<Connect><Stream url="wss://{PUBLIC_HOST}/twilio/media"><Parameter name="token" value="..."/></Stream></Connect>`. Invalid signature -> 403.
3. `WS /twilio/media`: accept, `parse_telephony_websocket`, consume the token from `call_data.body` (invalid -> close), then hand over to `claire.runtime.call.run_call(websocket, call_sid, deps)` (stub it in this phase: it should log and close).
4. `POST /twilio/status`: signature check; on `completed`/`failed`/`busy`/`no-answer` make sure `call-events(disconnected)` was sent once (the receipt prevents duplicates).
5. `GET /health`: 200 with `{"status":"ok","active_calls":N}`; 503 while draining.
6. Graceful shutdown: on SIGTERM stop accepting new calls (voice webhook answers with a short apology TwiML), wait for active calls.
7. Tests with FastAPI `TestClient`: signature ok/bad, TwiML content, token single use, health.

## Done when
All checks pass, and `docker compose --profile dev up --build` starts and `curl localhost:8000/health` returns ok.
