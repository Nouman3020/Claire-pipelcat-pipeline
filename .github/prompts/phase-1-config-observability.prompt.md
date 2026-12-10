---
description: "Phase 1: typed config and safe logging"
agent: agent
---

# Phase 1: config and observability

## Goal
One typed place for every setting, and logging that never leaks PI or secrets.

## Read first
`.env.example`, `claire/script/engine.py` (`EngineSettings`), `claire/script/loader.py` (`DispositionPolicy`), `docs/FLOW.md`

## Do
1. `claire/config.py`: `Settings(BaseSettings)` covering every key in `.env.example` (secrets as `SecretStr`; `TPV360_DISPOSITION_POLICY` parsed from JSON; `ADDRESS_REQUIRED_PARTS` from a comma list). `get_settings()` cached. Helpers `engine_settings()` -> `EngineSettings` and `disposition_policy()` -> `DispositionPolicy`.
2. `claire/observability.py`: loguru setup (JSON lines when `LOG_LEVEL` is set and not a TTY), `redact(text)` masking emails, phone numbers, digit runs of 4+, and street-like "number + words" patterns; `log_turn(call_sid, stage, metrics: dict)` for one structured latency line per turn.
3. Tests: `tests/unit/test_config.py` (env parsing, JSON policy, defaults), `tests/unit/test_observability.py` (redaction cases).

## Constraints
No secret value may appear in any log line or exception message (add a test that formats `Settings` and checks keys are masked).

## Done when
All checks pass (110 + new tests).
