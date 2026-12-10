---
description: "Phase 7: measure and cut latency"
agent: agent
---

# Phase 7: latency

## Goal
Measure every caller turn and reach p50 < 1.0 s and p95 < 1.8 s.

## Read first
`.github/copilot-instructions.md` (latency rules), `claire/observability.py`, `claire/runtime/*`

## Do
1. Per-turn timing from Pipecat metrics frames (verify frame names in the installed source): STT end-of-turn, LLM TTFB, TTS TTFB, total; logged with `log_turn` (no PI).
2. `scripts/latency_report.py`: p50 / p95 per stage and expect type from the logs.
3. Yes/no fast path: when `expect == YES_NO` and the whole transcript is in a strict word list ("yes", "yeah", "yep", "correct", "that's right", "no", "nope"), build the `Turn` in code and skip the LLM. Find the interception point in the installed Pipecat source and explain it before coding. Tests include near-misses ("yes but", "no idea", "I guess").
4. Pre-generate TTS audio for fixed lines (opening, rep questions, fillers) at startup; fall back to live TTS.
5. Report before/after numbers from 10+ test calls.

## Constraints
The fast path must never turn an ambiguous reply into yes or no.
