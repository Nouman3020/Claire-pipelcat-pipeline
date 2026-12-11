# Copilot instructions: Claire (AI TPV phone agent, TPV360)

Read this file fully before every task. Claire is a latency-critical, compliance-critical voice system.

## What Claire does

One inbound Twilio call, two stages:
1. **Sales rep stage:** Client ID -> Agent ID -> Lead Reference, each read back, confirmed, then checked with its TPV360 API. The third check returns the customer script.
2. **Customer stage:** the script is run by `CustomerEngine` (already built and tested). PI (name, address, phone, email, DOB) is checked locally against the enrollment values. Corrections go through edit-tag. At the end: save-answers in order, then verification.

Full flow: `docs/FLOW.md`. TPV360 API contract: `docs/TPV360_CONTRACT.md`. Open questions: `docs/OPEN_ITEMS.md`.

## Stack (fixed)

Python 3.12, `uv`, FastAPI + uvicorn, Pipecat **1.18** (`pipecat-ai>=1.18,<1.19`) with Pipecat Flows, Twilio Media Streams, Deepgram Flux (STT), Google Gemini (LLM, via `GoogleLLMService`), Cartesia (TTS), Redis (call state + idempotency receipts), Docker + docker compose.

## Already built and tested: DO NOT REWRITE

`claire/domain/models.py`, `claire/matching/*`, `claire/tpv/ack.py`, `claire/script/{loader,engine,finalize,phrases}.py`, `claire/speech.py`, and `tests/acceptance/*` (110 tests). Use them as they are. If one seems wrong, STOP and explain; never edit an acceptance test to make code pass. Bug fixes there need a new acceptance test and the team lead's approval.

## Non-negotiable rules

1. **The LLM never decides flow or calls TPV360.** It only turns caller speech into tool arguments (`submit_answer`, `submit_identity`, ...). Backend code calls TPV360 and the engine decides the next step.
2. **Script text is spoken by code**, word for word, via Flows `tts_say` pre-actions. The LLM never rewords, skips or reorders a question. For a side question it may answer in ONE short sentence using only facts from the `clarify` tool, then the current prompt is repeated.
3. **TPV360: no automatic resend.** Any timeout / non-2xx / unclear ack raises `TPVUncertain` and the call fails closed. Use `claire/tpv/ack.py` for every response. Every operation goes through an idempotency receipt.
4. **Never guess TPV data.** Unknown script shapes raise `ScriptPreflightError`; unresolved dispositions write nothing.
5. **Pipecat APIs must be verified, not guessed.** Copy patterns from `reference/pipecat_1_18_patterns.py` (all checked against 1.18). For anything else, open the installed source in `.venv/lib/python3.12/site-packages/pipecat/` first and cite the file you checked.
6. **Secrets only from environment** via `claire/config.py`. Never hardcode, log, print or commit keys. Never paste `.env` values into code, tests, docs or chat.
7. **No PI in logs or traces** (names, emails, phones, addresses, IDs). Use `observability.redact()`.

## Latency rules

- Target: caller stops -> Claire speaks, p50 < 1.0 s, p95 < 1.8 s.
- Only these block a turn: the 3 validations, edit-tag, and finalize writes. Speak a filler when a call passes `FILLER_AFTER_MS`.
- One shared `httpx.AsyncClient` per process; explicit timeouts everywhere.
- Flows nodes: `ContextStrategy.RESET`, task message under ~120 words, at most 5 tools.
- Lowest Gemini thinking level (Pipecat's default for the model); never enable higher thinking.

## Code standards

- Type hints everywhere, `async` for I/O, Pydantic v2 for data crossing boundaries, small modules.
- Every new module gets tests under `tests/unit/` (pytest, pytest-asyncio, respx for HTTP, fakeredis for Redis).
- Before finishing ANY task, run and paste the summary:
  ```
  uv run ruff check . && uv run ruff format --check . && uv run pytest -q
  ```
- Errors: catch narrowly, log with context (no PI), end the call politely rather than hang.

## How to work

1. Read the phase prompt and every file under "Read first".
2. Reply with a short plan (files, tests) and WAIT for approval.
3. Implement in small steps, running the checks after each.
4. Finish with: what changed, test output, open doubts, and what you did NOT do.
5. Do not touch files outside the phase's scope without asking.

## Plans and approval
- After presenting a plan, STOP. Do not create or edit any file until the user types GO in chat.
- If an approval prompt returns no answer, treat it as NO and wait.
