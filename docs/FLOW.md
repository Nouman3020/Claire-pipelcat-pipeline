# Claire call flow (source of truth for the runtime)

Two stages on one call: **sales rep verification** (3 TPV checks), then **customer verification** (the script from validate-lead). The LLM only understands what the caller said; code decides every step, every TPV call and every word of the script.

## 0. Call setup

1. Twilio `POST /twilio/voice`: validate `X-Twilio-Signature`; create the call record in Redis (`correlation_id` = new UUID, bound to `CallSid`); mint a one-time media token (Redis, 60 s TTL); return TwiML `<Connect><Stream url="wss://PUBLIC_HOST/twilio/media"><Parameter name="token" .../></Stream></Connect>`.
2. `WS /twilio/media`: `parse_telephony_websocket()`; check and delete the token; build the pipeline.
3. **call-events created** (blocking). Not acknowledged -> "We're unable to take this call right now. Please try again shortly." and hang up.

## 1. Sales rep stage

| Step | Claire says (code) | LLM job | Tool | Backend |
| --- | --- | --- | --- | --- |
| Opening | `OPENING_TEXT` + "May I have the Client ID, please?" (protected from barge-in) | | | |
| Client ID | | read it back digit by digit, get a yes | `submit_client_id(client_id)` | normalise to int (`clean_id`); **validate-client** |
| Agent ID | "Thank you. And the Agent ID?" | read back, confirm | `submit_agent_id(agent_id)` | uppercase, letters and digits; **validate-agent** |
| Lead Reference | "Thank you. And the Lead Reference number?" | read back, confirm | `submit_lead_reference(lead_reference)` | **validate-lead**, then `load_lead()` preflight |
| Handover | "Thank you, that's verified. Please hand the phone to the customer." | wait for a new speaker | `customer_ready()` | wait up to `CUSTOMER_HANDOVER_WAIT_SECONDS` |

- `isValid: false` -> "I couldn't find that {field}. Could you repeat it?"; at most `REP_MAX_ATTEMPTS` per field, then goodbye (outcome `failed_gate`).
- `TPVUncertain` -> "I'm having trouble reaching the verification system. Please call back shortly." and end. Never resend.
- Slow TPV call: filler "One moment while I check that." after `FILLER_AFTER_MS` (700 ms); "Still checking, thank you for waiting." at 4 s.
- Preflight failure -> "I'm unable to load this enrollment. Please contact support." and end (flag `script_preflight_failed`).
- After a valid lead: set Deepgram keyterms from the enrollment values (names, street, city, email).

## 2. Customer stage (driven by `CustomerEngine`)

The engine (`claire/script/engine.py`, tested in `tests/acceptance/test_engine.py` and `test_engine_real.py`) returns a `Step` for every turn. The runtime:

1. If `step.edits` is not empty: speak `step.say` ("One moment while I update that."), call **edit-tag** once per request, in order (blocking; an address change can be several metas of one field). Stop at the first one not acknowledged. Then `engine.on_edit_result(all_ok)` for the real next step.
2. Speak `step.say` with a Flows `tts_say` pre-action (barge-in muted while it plays).
3. Build the Flows node for `step.expect` with only the tools below, `ContextStrategy.RESET`, `respond_immediately=False`.
4. Tune turn detection: `eot_threshold` 0.85 for VALUE / SPELLING (people pause in IDs and addresses), 0.7 for YES_NO.
5. On `step.done`: speak `step.say`, run `finalize()`, speak `result.closing` (or `GENERIC_GOODBYE`), hang up.

### LLM tools in the customer stage

| Tool | Exposed when | Arguments | Becomes |
| --- | --- | --- | --- |
| `submit_answer` | always | `intent` (yes / no / unclear), `value` (optional correction, e.g. "no, it's x@y.com"), `quote` | `Turn(intent, value)` |
| `submit_identity` | expect VALUE or SPELLING | any of `name, street, unit, city, county, state, zip, phone, email, dob, account_number, spelled, value`, plus `quote` | `Turn(intent=VALUE, fields=...)` |
| `clarify` | always | `question` | no engine call; returns the rendered current question and plan tags so the LLM answers in ONE sentence, then the current prompt is repeated |
| `repeat_question` | always | none | `engine.repeat()` |
| `end_call_request` | always | `reason` (asked_for_human, refuses_to_continue, wrong_person, other) | `engine.abort()`; outcome incomplete; flag |

Rep stage tools: `submit_client_id`, `submit_agent_id`, `submit_lead_reference`, `customer_ready`, `end_call_request`. **9 tools in total; at most 5 visible at once.**

### Identity checks (local, no TPV call)

- **Name:** first and last name of the record; middle names, titles and order ignored. Sounds-alike passes (Jaro-Winkler >= `TPV360_NAME_CONFIRMATION_THRESHOLD` 0.85, or same Metaphone/NYSIIS code). Otherwise Claire asks to spell only the weak part ("Could you spell your last name?"). First name only -> "Could you please tell me your full name, first and last?"
- **Address:** any order, any pieces, across several turns. Required: street (house number + street name), state, ZIP (`ADDRESS_REQUIRED_PARTS`). Missing parts are asked for by name ("And what is the street address and state?"). Suffixes and directions are normalised (St = Street, N = North). Optional parts (unit, city, county) are flagged if different but never block. A required part that differs is re-asked once.
- **Name, stricter case:** a heard name that only extends the record ("Priyanka" for "Priya", "Jonathan" for "Jon") is not a match; Claire asks to spell it.
- **Account number:** letters and digits only (dashes, spaces, case ignored; spoken digits understood). A mismatch is re-asked once.
- **Phone:** last 10 digits; spoken words and "double/triple" understood. **Email:** spoken "at/dot" normalised; a mismatch asks for spelling. **Date of birth:** any common format.

A failed identity check (or a "no") follows the four is_editable x continue_on_negative cases (`docs/TPV360_CONTRACT.md`). A correction always goes: capture -> read back (spelled for email and names) -> permission -> **edit-tag** -> local tags updated only after the ack.

### Other rules

- **Agent-only hints:** open-ended questions end with a hint such as `([ACCOUNT HOLDER FULL NAME])` telling a human agent which value to expect. The loader uses it to find the record value and strips it: it is never spoken and never saved.
- **Speech formatting** (`for_speech`): long digit runs, hyphenated numbers and codes are read character by character ("1 8 0 0 ...", "W 0 0 0 ..."); read-backs spell emails and names (NATO letters), say phone and account digits, and say addresses with the state in full and the ZIP digit by digit. Empty (null) tags render as nothing.
- **Address corrections:** the read-back is the record with every part the caller said replaced. Only the metas that change are sent to edit-tag (e.g. `service_address_1` and `service_zipcode`), each in the record's own format (state as "IL" or "Illinois", like the record).
- Questions whose conditions are not met are skipped. Statements are spoken in front of the next question and never saved.
- Unclear answers: re-asked with "Sorry, I need a yes or no answer." up to `TPV360_IDENTITY_MAX_UNCLEAR` (3), then treated as negative (flag `unclear_exhausted`).
- Every answer is staged locally as a `SaveAnswer` (rendered spoken question, hint removed, + `positive_ans` / `negative_ans` literal). Nothing is sent to TPV360 during the script except edit-tag (`COMMIT_MODE=finalize`, as today).

## 3. Finalize and end (`claire/script/finalize.py`)

| Outcome | Category | Writes | Then Claire says |
| --- | --- | --- | --- |
| Verified | verified | save-answers (all, in order) -> verification (`callDropped:"no"`) | `closingScripts.verificationMessage` |
| Declined | decline | same, with the approved decline disposition | `closingScripts.declineMessage` |
| Customer hung up during the script | customerhangup | same, `callDropped:"yes"` (needs approved policy) | nothing (caller gone) |
| Any other early end | none | nothing | `GENERIC_GOODBYE` |

- The disposition is chosen before any write; unresolved -> nothing written, flag `disposition_unresolved`.
- The first failed save stops the commit; verification is not sent; flag `commit_failed`.
- Always, once: **call-events disconnected** (with `dispositionId` when one was finalised), triggered by the media socket closing; Twilio's status callback (`POST /twilio/status`) is the backup trigger.

## 4. The TPV calls on one successful call

`call-events(created)` -> `validate-client` -> `validate-agent` -> `validate-lead` -> [`edit-tag` x corrections] -> `save-answers` x answers -> `verification` -> `call-events(disconnected)`.
