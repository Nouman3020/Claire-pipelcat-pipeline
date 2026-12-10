---
description: "Phase 0: check the environment, install, and record the baseline"
agent: agent
---

# Phase 0: setup and baseline

## Goal
Confirm the project installs and runs its tests on this Mac before any code changes.

## Read first
`.github/copilot-instructions.md`, `README.md`, `docs/FLOW.md`

## Do
1. Check tools: `uv --version`, `docker --version`, `docker compose version`. Report anything missing (do not install system software yourself; tell me the Homebrew command).
2. `uv sync` (uses `uv.lock`), then `uv run pytest -q`. Expected: **110 passed**.
3. `uv run ruff check .` and `uv run ruff format --check .`.
4. `uv run python -c "import reference.pipecat_1_18_patterns"` must import cleanly.
5. Check that `.env` exists and has no empty REQUIRED values: list which keys are empty (print key names only, never values).
6. `docker compose --profile dev config --quiet` must succeed.

## Constraints
Change no files except creating `.env` from `.env.example` if it is missing (leave values empty).

## Done when
You report: tool versions, test result, lint result, empty `.env` keys (names only), compose config result.
