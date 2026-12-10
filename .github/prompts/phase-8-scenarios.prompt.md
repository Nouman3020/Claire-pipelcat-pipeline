---
description: "Phase 8: scenario tests and a test-call checklist"
agent: agent
---

# Phase 8: scenarios

## Goal
Prove every behaviour before each release, without and with real calls.

## Do
1. `tests/scenarios/`: end-to-end runs through the runtime handlers with a fake TPV server (respx) for: happy path; each rep ID wrong once and three times; TPV timeout at each step; preflight failure; name sounds-alike, name spelled, name wrong; address in pieces and in one go; address mismatch; email correction accepted / refused; continue-on-negative; conditioned question skipped; unclear x3; side question (clarify) does not record an answer; customer hang-up; edit-tag failure; unresolved disposition.
2. Each scenario asserts the exact sequence of TPV calls and bodies.
3. `docs/TEST_CALLS.md`: a checklist of 15 real test calls (who says what) covering the same cases, with a column for observed latency.

## Done when
All scenarios pass in `uv run pytest -q`.
