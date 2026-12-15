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

Phase 6 merged to `main` (PR #7, 15 Dec). First live call (15 Dec): rep stage passed, customer
stage ran, decline written once (2 saves, verification, one disconnected). It declined because the
name check allowed only one spelling; the user then asked for the changes below.

Branch: `phase-6b-customer-ux` (from `main`). Suite green (409 tests, ruff clean). Not yet
live-tested. Changes, all asked for by the user on 15 Dec:
- **No customer detail spoken before it is verified** (statements and closings): the greeting
  is "Hi. This verification..." with no name (`loader.render(withheld=)`,
  `CustomerEngine.withheld_tags()`).
- **Three tries** per identity question (`TPV360_IDENTITY_MAX_TRIES=3`): name = say + 2
  spellings; phone/account/DOB/address re-asked twice (second time slower). Partial answers are
  not tries; Claire asks for the missing mandatory parts.
- **Update policy** `TPV360_EDITABLE_IDENTITIES` (default `email`): a new email is read back,
  permission asked, edit-tag sent, script continues. Address and account number are not
  updated; still wrong after 3 tries -> decline 281 (user: "if completely incorrect, terminate").
- **Side questions** (`answer_question(topic)`, `claire/runtime/asides.py`): the model picks a
  topic; code says a fixed answer from the script's plan tags (rate, term, fees, support number,
  who/why/TPV360, call length, small talk), then repeats the question. Unknown -> "I can't help
  with that on this call, but {brand} customer support can, at {number}." Never invented.
- Rep `clarify` and customer repeat fallback return `NO_RESPONSE` (no second LLM run).
- Logs: customer turns labelled `stage=customer`; settle log shows `disposition=` and `saved=`.

## Next steps

1. Live test (user) on this branch: rebuild (`docker compose --profile dev up -d --build`), call,
   rep stage 161 / A1309 / 1010000000222, then the customer part with the newdev lead's real
   details. Check: no name in the greeting; a wrong name gets 3 tries; side questions answered and
   the question repeated; full call -> 16 saves, verification, one disconnected 279.
2. Test leads: 1010000000222 is used up (TPV360 "Invalid Lead" since the 15 Dec decline).
   1010000000223 (given 15 Dec) also returns "Invalid Lead" for 161 / A1309 (both cases); waiting
   on TPV360 to check its agent/status. Check any lead before calling:
   `uv run python scripts/capture_lead.py --client 161 --agent A1309 --lead <ref>`.
   Pre-call check of lead 223's persona found and fixed two matching bugs (record street with no
   house number; "seven" in a spoken email).
3. When a full call verifies, open a PR `phase-6b-customer-ux` -> `main` and merge. Then Phase 9
   (AWS Ubuntu deploy).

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
