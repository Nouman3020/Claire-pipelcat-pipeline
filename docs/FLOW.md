# Claire call flow (source of truth for the runtime)

Two stages on one call: **sales rep verification** (3 TPV checks), then **customer verification** (the script from validate-lead). The LLM only understands what the caller said; code decides every step, every TPV call and every word of the script.

## 0. Call setup

1. Twilio `POST /twilio/voice`: validate `X-Twilio-Signature`; create the call record in Redis (`correlation_id` = new UUID, bound to `CallSid`); mint a one-time media token (Redis, 60 s TTL); return TwiML `<Connect><Stream url="wss://PUBLIC_HOST/twilio/media"><Parameter name="token" .../></Stream></Connect>`.
2. `WS /twilio/media`: `parse_telephony_websocket()`; check and delete the token; build the pipeline.
3. **call-events created** (blocking). Not acknowledged -> "We're unable to take this call right now. Please try again shortly." and hang up.

## 1. Sales rep stage

| Step | Claire says (code) | LLM job | Tool | Backend |
| --- | --- | --- | --- | --- |
| Opening | `OPENING_TEXT` + "May I have the Client ID, please?" (protected from barge-in) | do not speak | | |
| Client ID | next question only after a valid check | none if the turn is an ID; otherwise `clarify` / `hold_on` / `end_call_request` | code calls `submit_client_id` | transcript-normalized digits; **validate-client** |
| Agent ID | "Got it. And the Agent ID?" (acknowledgement rotates) | none if the turn is an ID; otherwise `clarify` / `hold_on` / `end_call_request` | code calls `submit_agent_id` | letters and digits; **validate-agent** |
| Lead Reference | "Perfect, thanks. And the Lead Reference number?" | none if the turn is an ID; otherwise `clarify` / `hold_on` / `end_call_request` | code calls `submit_lead_reference` | **validate-lead**, then `load_lead()` preflight |
| Handover | "Perfect, that's all set. Please hand the phone to the customer. I'll wait." | wait; call `customer_ready`; do not speak | `customer_ready()` | wait up to `CUSTOMER_HANDOVER_WAIT_SECONDS` |

There is no read-back. Flux remains the only turn authority. While an ID node is speaking its prompt, the same 8 kHz linear16 caller audio is also sent to Deepgram Nova-3 (`numerals`, `smart_format`). Nova's `is_final` results are kept as they arrive. On Flux end of turn, code sends Finalize only to flush the tail and waits at most 800 ms for that flush. Code builds one ordered list of at most three values: recognizer finals (highest mean confidence first), then a repeated-digit run plus one and minus one, then a low-confidence letter or digit swap from the sets in `claire/runtime/id_candidates.py`. Those checks go out together. The highest-ranked `isValid: true` wins, even if a lower-ranked call answers first. A `TPVUncertain` with no higher-ranked valid result fails closed. Never more than three TPV calls per caller turn, and one `REP_MAX_ATTEMPTS` increment per turn, not per candidate. A value already rejected on this call is not sent again. An ID-shaped turn (no hold phrase, no question, and at least 60% of the remaining words are ID tokens) never runs the LLM. The transcript still closes the turn; code drops that turn's LLM run and validates. Code speaks the acknowledgement and the next question only after `isValid: true`. If a handled turn produces no bot speech within 3 s, Claire says "Sorry, one moment." and repeats the current question (`silence_watchdog`).

- `isValid: false` for every candidate -> Lead Reference: "Sorry, I couldn't find that Lead Reference. Could you say it again in small groups, like one-zero-one, then double-zero?" Agent ID with a letter or an ambiguous digit (8, 0, 1, 2, 5), and only from its second miss (not found or not heard, `AGENT_SPELL_AFTER` = 2; the first miss gets the plain line below): "Sorry, I couldn't find that Agent ID. Could you spell any letters using words, like B as in Bravo, T as in Tango?" Otherwise: "Sorry, I couldn't find that {field}. Could you say it again, a little slower?" At most `REP_MAX_ATTEMPTS` per field, then goodbye (flag `failed_gate`).
- Lead Reference, length unknown (`LEAD_REFERENCE_LENGTH` empty): always wait 1.2 s after Flux end of turn before validating. Speech inside that window is joined in order and the wait restarts. The wait does not call TPV and does not count as an attempt. Client ID and Agent ID still validate as soon as the turn ends.
- Lead Reference retry: if the previous turn was rejected and the next turn starts within 4 s, the new value and previous+new are bases (ahead of run variants). Still at most 3 TPV calls, checked together, and the highest-ranked `isValid: true` wins.
- Lead Reference, length set: the 1.2 s wait does not apply. A value shorter than `LEAD_REFERENCE_LENGTH` or the 3-character minimum is held 1.5 s and joined. If that pause expires still short of the known length, say "Go on."
- Shorter than the field minimum -> "Sorry, I didn't get the full {field}. Could you say it again slowly?" and no TPV call.
- No usable ID -> "Sorry, could you say the {field} again?" and no TPV call. A format miss does not count toward `REP_MAX_ATTEMPTS`; three format misses on one field end the call (flag `rep_format_exhausted`).
- `TPVUncertain` -> "I'm having trouble reaching the verification system. Please call back shortly." and end. Never resend.
- Slow TPV call: filler "One moment." after `FILLER_AFTER_MS` (700 ms); "Still checking, thank you for waiting." at 4 s.
- If an ID-node LLM run ends with no tool call, code submits the stored transcript only when it is ID-shaped. Otherwise it repeats the question. No TPV call, and no silence.
- Preflight failure -> "I'm unable to load this enrollment. Please contact support." and end (flag `script_preflight_failed`).
- After a valid lead: set Deepgram keyterms from the enrollment values (names, street, city, email). Flux only; Nova never gets them, so it stays an unhinted cross-check for the name.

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
| `answer_question` | always | `topic`: who, why, tpv360, rate, term, monthly_fee, cancellation_fee, call_length, recording, contact, small_talk, explain_question, repeat, other | code speaks a fixed answer built from the script's plan tags (`claire/runtime/asides.py`), then the pending question again (`engine.aside`); `repeat` -> `engine.repeat()`; `other` -> "I'm sorry, I can't help with that on this call, but {brand} customer support can, at {number}." After 3 side questions on one question: "Let's continue with the verification." The model never writes the answer. |
| `hold_on` | always | none | accepted only with a hold phrase in the transcript; otherwise the question is repeated |
| `end_call_request` | always | `reason` (asked_for_human, refuses_to_continue, wrong_person, other) | `engine.abort()`; outcome incomplete; flag |

Rep-stage ID nodes expose only `clarify`, `hold_on`, and `end_call_request`. Code calls `submit_client_id`, `submit_agent_id`, and `submit_lead_reference`; the model does not. Handover adds `customer_ready`. At most 5 tools are visible at once.

### Identity checks (local, no TPV call)

Every identity question allows `TPV360_IDENTITY_MAX_TRIES` (3) wrong answers; after the last one the
negative path runs (decline on a stop question). A partial answer (first name only, some address
parts missing) is not a wrong try: Claire asks for what is missing. Only the fields in
`TPV360_EDITABLE_IDENTITIES` (default `email`) are offered an update, even when TPV360 marks more
fields editable; any other field that is still wrong after the tries is declined.

**No customer detail is said before it is verified:** statements (the greeting) and closing
messages leave out every customer tag (name, address, phone, email, account number, date of birth)
until the caller has given and confirmed that detail on this call ("Hi, [FIRST NAME] This
verification" is said "Hi. This verification"). A question that asks to confirm a value keeps it.

- **Name:** first and last name of the record, taken from the full name as the lead shows it (the first/last fields only when it is empty; if they differ, flag `record_name_parts_differ`, and stale fields are not used as keyterms); middle names, titles and order ignored. Sounds-alike passes (Jaro-Winkler >= `TPV360_NAME_CONFIRMATION_THRESHOLD` 0.90, or same Metaphone/NYSIIS code); "Barker" does not pass for "Parker". Flux has the record's words as keyterms and can write the record's name for a different one, so the name also needs Nova (no keyterms) to have heard it close (`TPV360_NAME_CROSS_CHECK_THRESHOLD` 0.80, per part); if not, Claire asks to spell the parts Nova heard differently (flag `name_cross_check`, counts as a try). No Nova reading or only part of the name: no cross-check. Spelling: the letters said one by one are what counts ("It's Steve, S-T-E-V-E", "my first name is S T E V E", "S as in Sam", "double L"); spelling the whole name when asked for one part also passes. The name said as a word at the spelling passes only if Nova agrees. Otherwise Claire asks to spell only the weak part ("Could you spell your last name?"), and once more if the spelling does not match ("Sorry, I didn't quite get that. Could you spell your last name once more, slowly?"). First name only -> "Could you please tell me your full name, first and last?" (not a wrong try).
- **Address:** any order, any pieces, across several turns. Required: street (house number + street name), state, ZIP (`ADDRESS_REQUIRED_PARTS`). If part of the answer fits the record (any part that matches, the street name without its number, a close street name, the right house number) but the address is not complete and right, Claire asks once, free, for the full address: "Thank you. Could you give me the full address, with the street address, state and ZIP code?" Parts already right are kept. An answer where nothing fits is a wrong try at once. After that, missing parts are asked for by name ("Thank you. Could you also give me the street address and state?"); asked again for the same parts: "Sorry, I didn't catch the street address. Could you say that once more, please?" (ZIP: "...digit by digit"). The first ask is free; each repeat ask for the same missing parts counts as one of the three tries. Lead-in words ("it's", "my address is") are ignored; a record street with no house number (a named place) matches when its name is said inside a longer answer. The ZIP always comes from the transcript (digits as words, groups or numerals). Suffixes and directions are normalised (St = Street, N = North). Optional parts (unit, city, county) are flagged if different but never block. A required part that differs is re-asked ("I may have misheard. Could you repeat the street address, please?"), then once more, slower; the third wrong answer declines.
- **Name, stricter case:** a heard name that only extends the record ("Priyanka" for "Priya", "Jonathan" for "Jon") is not a match; Claire asks to spell it.
- **Account number:** letters and digits only (dashes, spaces, case ignored; spoken digits understood). A mismatch is re-asked, then once more digit by digit; the third wrong answer declines (or, if account updates are allowed, goes to the correction read-back).
- **Phone:** last 10 digits; spoken words and "double/triple" understood. **Email:** understood however it is transcribed (spoken "at/dot/dash", "at the rate", "number seven", lead-ins like "my email is", spelled letters with commas, full stops or hyphens between them, the sentence full stop); passes only if it equals the record. A mismatch asks for spelling; a spelled email that still differs is read back (name part spelled, common domain said as words: "..., at gmail dot com"). Yes: a new email: permission, **edit-tag**, script continues. No: "spell it once more, slowly"; a spelling given at the read-back is checked against the record first. Said + each spelling = the three tries, then decline (no loop). **Date of birth:** any common format.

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

## Pronunciation

Every line Claire speaks passes `claire.speech.pronounce` in the Cartesia text transforms, just
before TTS: "TPV360" / "TPV 360" is said "TPV three sixty". Saved answers and logs keep the
original text.
