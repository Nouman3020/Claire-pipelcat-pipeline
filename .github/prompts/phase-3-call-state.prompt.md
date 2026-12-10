---
description: "Phase 3: per-call state in Redis and call records on disk"
agent: agent
---

# Phase 3: call state

## Goal
A durable record of every call: stage, validated IDs, flags, staged/saved answers, outcome, disposition, timings.

## Read first
`docs/FLOW.md`, `claire/domain/models.py`, `claire/tpv/receipts.py`

## Do
1. `claire/store/calls.py`: `CallState` (Pydantic): `correlation_id`, `call_sid`, `stage` (created, rep_client, rep_agent, rep_lead, handover, customer, finalizing, ended), `client_id`, `agent_id`, `lead_reference`, `attempts` per field, `flags`, `staged_answers`, `saved_keys`, `outcome`, `disposition_id`, `final_status`, timestamps. `CallStore` on Redis: `create`, `get`, `update(call_sid, fn)` with optimistic locking (WATCH/MULTI or a revision field), TTL.
2. One-time media tokens: `issue_media_token(call_sid)` (60 s TTL) and `consume_media_token(token) -> call_sid | None`.
3. `claire/store/records.py`: on call end, write the final `CallState` + transcript to `DATA_DIR/records/<date>/<call_sid>.json` with PI fields kept only in this file.
4. Tests with fakeredis: concurrent updates, TTL set, token single use.

## Done when
All checks pass.
