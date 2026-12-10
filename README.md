# Claire: AI TPV phone agent (TPV360)

Inbound Twilio call -> sales rep verification (Client ID, Agent ID, Lead Reference, each checked with TPV360) -> customer verification run from the TPV360 script, with PI checked locally, corrections via edit-tag, answers saved and the result verified. Built on Pipecat 1.18 + Deepgram Flux + Gemini + Cartesia, run with docker compose.

## Status

| Part | State |
| --- | --- |
| Script engine, PI matching (name, address, phone, email, DOB), TPV ack rules, script loader, finalize | **Built and tested** (110 acceptance tests) |
| Config, TPV360 client, call state, server, rep stage, customer stage, latency, deploy | Built by you with Copilot, phases 0-9 |

## Start

```bash
cp .env.example .env     # fill in your keys (never commit .env)
uv sync
uv run pytest -q         # 110 passed
```

Then open Copilot Chat in **Agent** mode, pick **Grok 4.7**, and run the phases in order: `/phase-0-setup`, `/phase-1-config-observability`, ... `/phase-9-deploy`. One branch and one new chat per phase.

## Run

```bash
docker compose --profile dev up --build   # Mac: app + redis + ngrok
docker compose --profile prod up -d       # server: app + redis + HTTPS
```

## Docs

| File | What |
| --- | --- |
| `docs/FLOW.md` | The full call flow, tools, PI rules, finalize |
| `docs/TPV360_CONTRACT.md` | The 7 TPV360 operations, bodies, ack rules, receipts |
| `docs/OPEN_ITEMS.md` | Questions to settle with the TPV360 team |
| `docs/DEPLOY.md` | Local and server deployment |
| `reference/pipecat_1_18_patterns.py` | Verified Pipecat code patterns for Copilot to copy |
