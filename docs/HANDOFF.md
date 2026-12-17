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

`phase-6b-customer-ux` pushed (15 Dec); the user merges it into `main`. Live call on lead
1010000000225 (15 Dec): name, address, phone, holder and email passed, then the user hung up at
the account number (settle `disposition_unresolved`, nothing written: correct). The address took
~5 turns. Cause, replayed offline: a ZIP said as words with punctuation ("two one four zero
one.") was lost, so Claire asked for a ZIP the caller had just said.

Branch `phase-6c-address` (from `phase-6b-customer-ux`), "address should be more smooth":
- Spoken numbers read properly for ZIP and DOB (`customer_stage._number_runs`): punctuation and
  hyphens between digits, "oh", "twenty one four oh one", "21 401", "double oh"; the ZIP is the
  last 5/9 digits said together; "to/for/o" are digits only between digits.
- Street matching: lead-in words ignored ("it's", "my address is", "the"); a record street with
  no house number (a named place) matches when its name is inside a longer answer. The raw
  address reading keeps the model's state/city.
- Follow-ups: "Thank you. Could you also give me the {parts}?"; asked again "Sorry, I didn't
  catch the {parts}..." (ZIP: "...digit by digit"). The first ask is free; each repeat ask for
  the same missing parts is one of the 3 tries (no endless loop), flag `address_incomplete`.

Live call on lead 225 (15 Dec, this branch): the user said "Peter Parker" and the name passed.
Cause: Flux has the record's name, street, city and email as keyterms and wrote "Steve Parker".
User decision: keep the keyterms, make the name check stricter. Done:
- `TPV360_NAME_CONFIRMATION_THRESHOLD` default 0.90 (was 0.85): Barker/Parker, Parks/Parker,
  Sharon/Sharma now ask for spelling; Steven/Steve, Sara/Sarah, Jon/John still pass.
- Cross-check: Nova (no keyterms) must hear each name part >= 0.80
  (`TPV360_NAME_CROSS_CHECK_THRESHOLD`), else Claire asks to spell those parts
  (`Turn.independent`, flag `name_cross_check`, counts as a try).
- Address: street, state and ZIP stay mandatory; state and ZIP are never keyterms, so a wrong
  address still fails on them. Email and street are still keyterm-hinted (open question).
- The user's `.env` had `TPV360_NAME_CONFIRMATION_THRESHOLD=0.85`: set it to 0.90.

Live call on lead 225 (15 Dec, 12:48 UTC): name, address, phone, holder passed; the email looped
and the call declined (281 written, 6 saves). **Lead 225 is used up.** The container still had
name threshold 0.85 (`.env` not changed yet). Causes, replayed offline: the recognizer's sentence
full stop ("...dot com.") failed the correct email; it was read back letter by letter as a new
email, then "What is the correct email?" looped on "yes". Fixed (user: "each field should be
perfect", no loops):
- `normalize_email`: trailing punctuation, spelled letters with commas / full stops / hyphens,
  "at the rate (of)", "at sign", "number seven", lead-ins ("my email is", "it's"). Account
  numbers drop lead-ins ("my account number is") too.
- Email read-back `say_email`: name part spelled, common domains said as words.
- "No" at the email read-back -> spell once more; a spelling at the read-back is checked against
  the record first; every spelling is a try (said + 2 spellings), then decline. No loop.
- Bench `tests/unit/test_spoken_forms.py`: every identity field, right answers written the ways
  the recognizers write them must pass in one turn; wrong ones never pass. Uses the live-call
  turn builder `customer_stage.identity_turn`. Add a row for every new form seen on a call.

Live call on lead 1010000000227 (15 Dec, 13:22 UTC): wrong first name on purpose, then two
spellings both failed -> decline 281 at the name. **Lead 227 is used up.** Cause: the spelling
check compared every letter in the transcript, so natural spellings ("It's Steve, S-T-E-V-E",
"my first name is S T E V E", "S as in Sam") never matched. Fixed: `letter_runs` /
`spelled_readings` (letters said one by one count); the whole name spelled when one part was
asked passes; a name said as a word at the spelling needs Nova to agree (keyterm bias).

Lead 227 was a new persona ("Peter parker", made by editing the old lead in the TPV backend).
The user said and spelled the right name and it still declined: Claire verified the first/last
fields, which most likely still held the old name (the full name was edited). Lead 227 can no
longer be read to confirm. Now: Claire verifies the full name as shown (fields only if it is
empty; flag `record_name_parts_differ`), stale fields are not keyterms, and
`scripts/check_lead.py` reports before a call whether a lead's copies agree (prints tag names
and agree/differ only, never values).

User requests 17 Dec (commits 33f815f, aa9089e and the pronunciation commit):
- Address: if part of the answer fits the record (a matching part, the street name without its
  number, a close street name, the right house number) but is not complete and right, Claire
  asks once, free: "Thank you. Could you give me the full address, with the street address,
  state and ZIP code?" (`AddressCheck.partly`, engine `_ask_full_address`). Parts already right
  are kept. Nothing fits -> wrong try at once. Required parts stay street, state, ZIP (user
  confirmed).
- Agent ID: the "B as in Bravo" hint only from the second miss (not found or not heard,
  `AGENT_SPELL_AFTER` = 2); the first miss gets "Could you say it again, a little slower?".
- Everything Claire says passes `speech.pronounce` in the Cartesia text transforms
  (`pipeline.TTS_TRANSFORMS`): "TPV360" / "TPV 360" is said "TPV three sixty". Saved answers
  keep the original text.

## Next steps

1. Live test (user) on `phase-6c-address`: set `.env` `TPV360_NAME_CONFIRMATION_THRESHOLD=0.90`,
   rebuild (`docker compose --profile dev up -d --build claire`), call with a NEW valid lead
   (222, 223, 225 and 227 are used up; check first: `uv run python scripts/check_lead.py --client
   161 --agent A1309 --lead <ref>`; fix any WARNING in the TPV backend before calling). Check: a wrong first name is asked to be spelled; the
   address passes in one answer (part of an address gets one "full address" ask); the agent ID
   letter hint comes only after two misses; the opening says "TPV three sixty"; the email passes in one answer (and a "no" at a read-back asks
   to spell again); the full call ends with all saves, verification and one disconnected 279.
2. When a full call verifies, PR `phase-6c-address` -> `main` and merge. Then Phase 9 (AWS
   Ubuntu deploy).
3. Minor: customer turns log `stt_to_decision_ms=0` (mark_user_stopped not wired for them).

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
