---
description: "Phase 6: the customer stage, finalize and call end"
agent: agent
---

# Phase 6: customer stage and finalize

## Goal
Drive `CustomerEngine` from the live call, run edit-tag and finalize, and end the call correctly in every case.

## Read first
`docs/FLOW.md` (sections 2-4), `claire/script/engine.py`, `claire/script/finalize.py`, `claire/domain/models.py`, `tests/acceptance/test_engine.py`, `reference/pipecat_1_18_patterns.py`

## Do
1. `claire/runtime/customer_stage.py`: `node_for_step(step)` builds the Flows node: `tts_say` pre-action with `step.say`, task message for `step.expect` (what yes / no / unclear / a value mean here), tools by expect (`submit_answer`, `submit_identity`, `clarify`, `repeat_question`, `end_call_request`), `ContextStrategy.RESET`, `respond_immediately=False`. Handlers build a `Turn` and call `engine.handle()`; `step.edits` (a list; an address change is several requests for one field) -> speak `step.say` (hold line), call `client.edit_tag()` for each request in order, stop at the first `TPVUncertain` or non-ack, then `engine.on_edit_result(all_ok)`. Edit-tag receipt key per request: `edit:<leadId>:<fieldId>:<metaKey>:<sha256(value)[:12]>` (never a raw value in a Redis key). `submit_identity` accepts `account_number` too. Off-script: `clarify(answer)` -> `engine.aside(answer)` (the LLM writes ONE sentence from fixed facts: who Claire is, why the call, what TPV360 is; never pricing, legal or account advice, never answers for the customer); `hold_on()` -> `engine.hold()`, and when `step.waiting` is true don't re-prompt on silence, use the long idle wait. Statements and disclosures are spoken with barge-in muted; if the caller still talks over one, repeat it. Speak text exactly as the engine returns it (already prepared for TTS).
2. `clarify` returns the rendered current question plus the plan tags (rate, term) and tells the LLM: one sentence, then the prompt is repeated by code.
3. STT per step: keyterms stay; `eot_threshold` 0.85 for VALUE/SPELLING, 0.7 for YES_NO.
4. `claire/runtime/lifecycle.py`: on `step.done` -> `finalize()` with `COMMIT_MODE=finalize`; speak `result.closing` or `phrases.GENERIC_GOODBYE`; hang up (`EndFrame`). On the caller hanging up mid-script -> `engine.abort()` + `finalize(hangup=True)`. Always send `call-events(disconnected)` once (with `dispositionId` if finalised). Persist the record.
5. Tests: drive a full synthetic call through the handlers with a fake FlowManager and fake TPV client: happy path (order of TPV calls), an email correction (edit-tag body), a decline, a hang-up mid-script, an edit-tag failure.

## Done when
All checks pass and a real test call on the dev server completes the customer script end to end.
