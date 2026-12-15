# Claire: AI TPV (third-party verification) phone caller

Inbound voice agent on Pipecat 1.18. A sales rep calls in, Claire verifies the rep (Client ID,
Agent ID, Lead Reference against TPV360), then the customer comes on the line and Claire runs the
TPV360 script with them, checks their details locally, saves the answers and finalizes the lead.

**Start every session by reading `docs/HANDOFF.md`** (current state, next steps, lessons from live
calls). Then `docs/FLOW.md` (the call flow), `docs/TPV360_CONTRACT.md` (the API) and
`docs/OPEN_ITEMS.md` (questions waiting on TPV360 / compliance).

## Stack
- Python 3.12, uv, Pipecat 1.18 (`reference/pipecat_1_18_patterns.py` has verified API patterns;
  check the installed sources in `.venv/lib/python3.12/site-packages/pipecat` before guessing).
- Twilio Media Streams (8 kHz mu-law) -> Deepgram Flux (turn-taking STT) + Deepgram Nova-3 (side
  recognizer for IDs and identity values) -> Gemini 3.5 Flash-Lite (only for side questions and
  structure; never decides the script) -> Cartesia TTS.
- FastAPI server, Redis (call state, receipts), Docker Compose (`--profile dev`: claire + redis +
  ngrok; `--profile prod`: claire + redis + caddy).

## Layout
- `claire/script/` (`loader.py`, `engine.py`, `finalize.py`, `phrases.py`), `claire/matching/`,
  `claire/speech.py`, `claire/domain/models.py`: the **tested core** ("the brain"). It decides
  every question, check, correction and disposition. `tests/acceptance/` is its specification.
- `claire/runtime/`: the live call (pipeline, rep stage, customer stage, lifecycle/close, Nova
  side recognizer, ID candidates, fast path, guards).
- `claire/server/`: FastAPI, Twilio webhooks, health, drain. `claire/store/`: Redis call state,
  records. `claire/tpv/`: TPV360 client, ack rules, receipts, capture redaction.
- `scripts/capture_lead.py`: fetch a real validate-lead response with PI redacted.
  `scripts/eval_ids.py`: offline ID-recognition bench (optional).

## Rules (non-negotiable)
1. **Secrets** live only in `.env` (gitignored, dockerignored). Never open, print, log or commit
   `.env` or any key. Never put real customer data in files, tests, fixtures or logs.
2. **No PI in logs**: no transcripts, field values or TPV bodies. Log call_sid, stage, tool names,
   lengths and timings only. `DEBUG_LOG_REP_IDS` (dev only) may log rep-stage IDs, never customer
   data.
3. **The core is the spec.** Change `claire/script`, `claire/matching`, `claire/speech.py`,
   `claire/domain` only deliberately, with acceptance tests updated in the same change. Never edit
   an acceptance test just to make it pass.
4. **TPV360 safety**: fail closed. Never resend a mutation automatically after an uncertain result
   (`TPVUncertain`). Edit-tag only after the customer's permission. Each call ends exactly once
   through the single close path (claim_finalize -> finalize -> CallStore.end -> record ->
   claim_disconnect_event -> disconnected).
5. **All speech comes from code.** The LLM never speaks in capture or customer nodes; its text is
   dropped. Script wording is never reworded.
6. **Test-first** for behaviour changes, and include an end-to-end test through the real pipeline
   objects when wiring changes (unit tests of pieces missed real bugs before).
7. Work on a branch, commit at each green step. Before calling anything done:
   `uv run ruff check . && uv run ruff format --check . && uv run pytest -q`

## Run
- Tests: `uv run pytest -q`
- Dev stack: `docker compose --profile dev up -d --build claire` (ngrok domain in `.env`;
  Twilio number webhook: `https://<ngrok domain>/twilio/voice`, POST)
- Logs: `docker compose logs --since 15m claire | grep -E "claire\.(observability|runtime|tpv)|ERROR|Traceback" | grep -vE "transcript chars|mute_(on|off)"`
- Test IDs on newdev: client 161, agent A1309, lead 1010000000222 (all test data).

## Working with the user (Nauman)
- Explain simply, one step at a time, with exact commands for his Mac terminal (zsh, uv, Docker
  Desktop). He runs live test calls himself and pastes results; you can also read the Claire logs
  directly after a call.
- Big changes: show a short plan and wait for his OK before editing.
- At the end of each step: update "Current state" and "Next steps" in `docs/HANDOFF.md` and commit,
  so a new session continues exactly where this one stopped.
- When TPV360 or compliance answers an open question (hang-up disposition, billing address edits,
  account_number metaKey, transcripts, agent list endpoint), record it in `docs/OPEN_ITEMS.md` and
  apply it.
- If something seems undecided, check `docs/HANDOFF.md` and `docs/OPEN_ITEMS.md` first; ask only
  if it isn't settled there.
