---
description: "Phase 2: TPV360 HTTP client, idempotency receipts, and capturing a real validate-lead"
agent: agent
---

# Phase 2: TPV360 client

## Goal
A client for the 7 TPV360 operations that follows the contract exactly and never resends.

## Read first
`docs/TPV360_CONTRACT.md`, `claire/tpv/ack.py`, `claire/domain/models.py` (`SaveAnswer`, `EditTagRequest`), `claire/script/finalize.py` (`TPVPort`), `claire/config.py`

## Do
1. `claire/tpv/receipts.py`: `ReceiptStore` on Redis: `run(call_sid, key, payload, fn)` -> if a receipt exists with the same payload hash return its result without calling `fn`; different hash -> `ReceiptConflict`; otherwise call `fn`, store the result (TTL `REDIS_CALL_TTL_SECONDS`). An uncertain result is stored as uncertain and is never retried automatically.
2. `claire/tpv/client.py`: `TPV360Client(settings, http: httpx.AsyncClient, receipts)` with `call_event(call_sid, event_type, disposition_id=None)`, `validate_client`, `validate_agent`, `validate_lead` (returns the raw dict), `edit_tag(EditTagRequest)`, `save_answer(SaveAnswer)`, `verification(...)`. Exact camelCase bodies from the contract; headers `api-key` and `secret`; `follow_redirects=False`; timeouts from config; every response through `parse_validation` / `check_mutation`; network errors -> `TPVUncertain`. It must satisfy `finalize.TPVPort`.
3. Tests with `respx` + `fakeredis`: exact URL, headers and body for each op; ack cases; timeout -> TPVUncertain; receipt replay makes no second HTTP call; conflict on a changed payload.
4. `scripts/capture_lead.py`: CLI `uv run python scripts/capture_lead.py --client 161 --agent <ID> --lead <REF>` that calls validate-client, -agent, -lead on the dev server (CallSid `CA_CAPTURE_<timestamp>`), replaces every enrollment value and name with fake values of the same shape, and writes `tests/fixtures/captured/validate_lead_<n>.json`. It must print only status lines, never response bodies.
5. When I have run the capture: compare the captured shape with `tests/fixtures/validate_lead_synthetic.json` and list every difference. **Do not change the loader yet**: report the differences and wait.

## Constraints
No resend on uncertain. No secrets or response bodies in logs.

## Done when
All checks pass and the capture script works against the dev server (I will run it and paste the status lines).
