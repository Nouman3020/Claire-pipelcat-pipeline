---
description: "Phase 5: the pipeline and the sales rep stage"
agent: agent
---

# Phase 5: pipeline and rep stage

## Goal
A live call reaches the rep stage: opening, Client ID -> Agent ID -> Lead Reference with TPV checks, then handover.

## Read first
`docs/FLOW.md` (sections 0-1), `reference/pipecat_1_18_patterns.py` (all), `claire/speech.py`, `claire/script/loader.py`, `claire/tpv/client.py`

## Do
1. `claire/runtime/pipeline.py`: build STT (Flux, `numerals=True`), Gemini LLM, Cartesia TTS, the protected-read mute strategy, aggregators, worker, runner, FlowManager exactly as in the reference. Return a small `CallRuntime` object.
2. `claire/runtime/call.py` `run_call()`: send `call-events(created)` (blocking; failure -> apology + hang up), then start the rep stage.
3. `claire/runtime/rep_stage.py`: three Flows nodes (code speaks each question via `tts_say`; the LLM reads the value back and calls `submit_client_id` / `submit_agent_id` / `submit_lead_reference` only after a yes). Handlers normalise (`clean_id`; client ID must be an int), call the TPV client with a filler after `FILLER_AFTER_MS`, count attempts (`REP_MAX_ATTEMPTS`), handle `isValid:false`, `TPVUncertain`, and preflight errors as in FLOW.md. After a valid lead: `load_lead()`, store the script, set Deepgram keyterms, go to the handover node (`customer_ready`, timeout `CUSTOMER_HANDOVER_WAIT_SECONDS`).
4. Barge-in muted during the opening; turn detection patient (`eot_threshold` 0.85) during ID capture.
5. Unit tests: the three handlers with a fake TPV client and a fake FlowManager (state dict): valid, invalid then valid, attempts exhausted, uncertain, preflight failure.

## Done when
All checks pass, and a real test call (I make it) gets through the three rep checks on the dev server and hears the handover line.
