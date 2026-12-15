# Handoff: where Claire stands (written 15 Dec 2026)

Read this at the start of every session, after `CLAUDE.md`. Update the "Current state" and
"Next steps" sections whenever you finish a step.

## Current state

| Phase | What | Status |
| --- | --- | --- |
| 0 | Setup, Docker, uv | done |
| 1 | Config (`claire/config.py`), logging with PI redaction (`claire/observability.py`) | done |
| 2 | TPV360 client, ack rules, receipts (idempotency in Redis), capture script + redactor | done |
| 3 | Redis call state (`claire/store/calls.py`), PI-minimal records, once-only claims | done |
| 4 | FastAPI server, Twilio webhooks (signature + AccountSid checks), media token, drain | done |
| 5 | Rep stage: Client ID -> Agent ID -> Lead Reference, live-tested and robust | done (on `main`) |
| core | Natural customer stage (varied acks, hold, asides) + `Turn.alternates` | done |
| 6 | **Customer stage**: run the TPV360 script with the customer, finalize | code done, live test pending |
| 7 | Latency tuning | not started |
| 8 | Scenario tests (hang-ups, silence, noise, corrections) | not started |
| 9 | Deploy to a server (Caddy HTTPS, prod `.env`, status-callback setup) | not started |

Branch: `phase-6-customer-stage`. Phase 6 code is complete and the suite is green (392 tests,
ruff clean). Not yet live-tested.

What Phase 6 now does (review of the Copilot wip done 15 Dec; kept what was right, fixed the rest):
- `customer_ready` starts `CustomerEngine`; every `Step` becomes one Flows node that speaks
  `step.say` word for word (`customer_stage.py`). LLM text is dropped in every `customer_*` node.
- Yes/no fast path (no LLM). Nova stays open on value/spelling steps; Nova and the raw transcript
  go in as `Turn.alternates`. Digit fields (phone, account, ZIP, DOB) come only from the
  transcript; name/email/street keep the model's clean reading (`primary_reading`).
- **Single close path**: finalize (save-answers, verification) runs INSIDE `close_call`, after
  `claim_finalize`, in one shielded task (`close_from_flow`). A hang-up during the closing waits
  for that task and never writes twice; the runner is cancelled only after the writes.
  `media_closed()` in `call.py` is the hang-up entry point.
- Edit-tag: receipt key hashes the value; any error (not only `TPVUncertain`) fails closed and
  is never resent. `hold_on` needs a hold phrase. Status flags: `disposition_unresolved`,
  `commit_failed`, `verification_failed`.
- Bugs the new end-to-end tests found and that are fixed: the speech gate missed tool calls when
  `FunctionCallsStartedFrame` (a system frame) overtook the response start, and spoke "Sorry, let
  me repeat that" over handled turns (timing-dependent, rep stage too); `cancel_call_tasks` could
  cancel the task ending the call (goodbye lost); spoken ZIPs ("six two seven zero one") were
  missed; saved keys were read from a test-only attribute.
- Tests: `tests/unit/test_customer_call.py` drives the real script through real Pipecat objects
  (`customer_call_harness.py`: only the LLM's tool choice, Nova text, TPV360, Redis and TTS are
  fake): happy path (16 saves in order, one verification, one disconnected 279), zero-LLM yes,
  Nova fixing a dropped account digit, email correction, decline 281, hang-up mid-script, hang-up
  during finalize, edit-tag failure, hold rules, end-call request.

Watch in the live test: the rep-stage empty `clarify` fallback returns `None` (runs the LLM once
more); the customer stage returns `NO_RESPONSE`. If the rep stage ever repeats itself twice, make
it the same.

## Next steps

1. Live test (user): `docker compose --profile dev up -d --build claire`, call the Twilio number,
   rep stage 161 / A1309 / 1010000000222, then answer as the customer with the real test lead's
   details on newdev. Read the logs (command in CLAUDE.md). Check: answers saved, verification
   sent, exactly one disconnected with disposition 279, closing spoken.
2. Also try live: one "no" (decline 281), one hang-up mid-script, one email correction.
3. When a full call verifies end to end, merge Phase 6 to `main`. Then Phase 9 (deploy to the
   AWS Ubuntu server); Phase 7 latency tuning can run on the server.

## Phase 6 requirements (approved)

- `customer_stage.py` drives `CustomerEngine` (`claire/script/engine.py`) from the live call. The
  engine returns a `Step`: speak `step.say` word for word; if `step.edits` is non-empty, speak the
  hold line, call `edit_tag` for each request in order, stop at the first `TPVUncertain` or
  non-ack, then `engine.on_edit_result(all_ok)`; `step.waiting` = no re-prompt on silence, long
  idle wait; `step.done` = finish.
- `customer_ready` (rep stage) starts the customer stage: speak `TPV360_CUSTOMER_INTRODUCTION` if
  set, then `engine.start()`.
- `lifecycle.py`: on `step.done`, only when `COMMIT_MODE=finalize`, run `finalize()` (saves answers
  in question order, then verification), speak `result.closing` or `GENERIC_GOODBYE`, then
  `EndFrame`. A mid-script hang-up: `engine.abort()`, finalize per policy, no speech. Disconnected
  is sent exactly once, after finalize picked the disposition, with `dispositionId` when one was
  finalized. A second close never writes again.
- Edit-tag receipt key: `edit:<leadId>:<fieldId>:<metaKey>:<sha256(value)[:12]>` (never a raw
  value in a Redis key).
- **All speech from code**: drop LLM text output in every customer node (same gate as rep stage).
- **Yes/no fast path**: a clear yes/no transcript ("yes", "yeah", "yep", "correct", "that's
  right", "sure", "I do", "no", "nope", "not really", "I don't") becomes `Turn(YES/NO)` with NO
  LLM run, via the FastPathGate pattern (turn closes normally, LLM run dropped, a stored task moves
  on). Anything else goes to the LLM (tools: submit_answer / submit_identity, clarify,
  repeat_question, hold_on, end_call_request; at most 5 visible).
- **Two readings**: keep the Nova-3 side recognizer open in customer value and spelling steps;
  pass its reading as `Turn.alternates` (the engine picks the reading that matches the record).
  Digit fields (phone, account_number, zip, dob) always come from transcript normalization, never
  from the LLM's retyped argument.
- Reuse Phase 5 machinery: single current-node helper (`node_ref.py`), 3 s silence watchdog,
  stored-task pattern for node changes, empty-clarify fallback. Statements and disclosures are
  barge-in protected (repeat if talked over).
- `clarify` facts: who Claire is, why the call, what TPV360 is, plus script tags. Never pricing
  beyond the tags, no legal/account advice, never answer for the customer. hold_on accepted only
  with a hold phrase in the transcript.
- Privacy: no customer transcript text, field values or TPV bodies in logs.
- Tests (end-to-end through real pipeline objects, `tests/fixtures/validate_lead_real.json`):
  happy path (16 save-answers in question order, one verification, exactly one disconnected with
  disposition 279, closing spoken); a yes/no turn with zero LLM calls; account number where Flux
  drops a digit and Nova is right (verified, no re-ask); email correction (edit-tag after
  permission, then continue); customer decline (disposition 281, never 263 "Lead declined by
  Agent"); hang-up mid-script (one disconnected); edit-tag failure (incomplete, polite end).

## Lessons from live calls (do not regress)

1. **Deepgram Flux owns turn-taking**: `ExternalUserTurnStrategies(enable_interruptions=True)`.
   The default VAD/smart-turn strategies never fire with Flux and the call goes silent.
2. **Never swallow transcripts or turn-stop frames.** Let the user aggregator close the turn;
   block only the LLM run (FastPathGate). Swallowing them left turns open and deadlocked
   `set_node` (tts_say waits for ActionFinishedFrame).
3. **The LLM must not speak in capture/customer nodes**, and must not retype IDs or digits: it
   dropped zeros and said "Got it" before any check. Values come from transcripts.
4. **Phone-line ASR**: letters get confused within sound-alike sets ({B,C,D,E,G,P,T,V,Z}, {M,N},
   {F,S,X}, {A,J,K,8}, {I,Y,1}, {O,0}, {U,Q,2}, {H,8}); "A" is often heard as "8"/"E"; long runs of
   the same digit lose one digit, sometimes in both recognizers confidently. Two recognizers plus
   a judge (TPV360 for rep IDs, the customer record for identity) fixes most of it.
5. **Rep IDs** (done in `id_candidates.py`): candidates = both recognizers' finals, then digit-run
   +1/-1, then letter swaps only at low-confidence or disagreeing positions; max 3 TPV checks per
   turn, run in parallel, highest-ranked valid wins; never re-send a rejected value; Lead
   Reference waits 1.2 s for continuation and joins chunks. No fixed formats for agent IDs or lead
   references. TPV360 scopes the lead check to client + agent.
6. **Nova-3 finals**: keep every `is_final` during the turn; Finalize only flushes the tail (an
   empty `from_finalize` ends the wait).
7. Speed targets reached in the rep stage: ~0.26 s from the caller stopping to the TPV request,
   ~1 s to Claire speaking again. Keep Gemini out of the path for clear answers.
8. Copilot-era process issue: approval prompts timed out and work started unreviewed. Always show
   a plan for big changes and wait for the user's go.

## Facts and settings

- `.env` keys (names only): PUBLIC_HOST (host only, no https://), NGROK_DOMAIN, NGROK_AUTHTOKEN,
  TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TPV360_* (BASE_URL newdev, API_KEY, SECRET, ...),
  TPV360_DISPOSITION_POLICY_APPROVED=true, TPV360_DISPOSITION_POLICY={"decline": "Declined by
  customer"} (unquoted JSON), DEEPGRAM_API_KEY, GOOGLE_API_KEY, GOOGLE_MODEL=gemini-3.5-flash-lite,
  CARTESIA_API_KEY, CARTESIA_VOICE_ID, COMMIT_MODE (must be `finalize` to write to TPV360),
  LOG_LEVEL, LOG_FORMAT=pretty (dev), DEBUG_LOG_REP_IDS (dev), REDIS_URL=redis://localhost:6379/0
  for host scripts (compose overrides to redis://redis:6379/0), DATA_DIR.
- Real script (client 161): 17 questions; identity questions name 214975, address 214976
  (editable field 2027, service_* metas only), phone 214978, email 215006 (field 2026), account
  number 215007 (field 2028). Dispositions: verified 279; decline 281 "Declined by customer"
  (never 263 "Lead declined by Agent"); 262 "Call Disconnected by Agent" (hang-up use unconfirmed).
- Agent IDs and Lead References have no fixed format or length.
- Open questions for TPV360 / compliance: see `docs/OPEN_ITEMS.md` (hang-up disposition, billing
  address edits, account_number metaKey, transcripts retention, agent list endpoint).
