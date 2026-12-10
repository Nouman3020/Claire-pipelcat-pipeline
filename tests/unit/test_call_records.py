"""Default records omit question text. Transcripts are opt-in and mode 0600."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest
from loguru import logger

from claire.domain.models import Outcome, SaveAnswer
from claire.script.finalize import FinalStatus
from claire.store.calls import CallState, Stage
from claire.store.records import (
    TranscriptLine,
    TranscriptRole,
    prune_records,
    record_path,
    transcript_path,
    write_call_record,
)


def _state(**overrides: object) -> CallState:
    now = datetime(2026, 12, 11, 1, 30, tzinfo=UTC)
    values: dict[str, object] = {
        "correlation_id": "corr-1",
        "call_sid": "CA1",
        "stage": Stage.ENDED,
        "stage_path": [Stage.CREATED, Stage.REP_CLIENT, Stage.ENDED],
        "client_id": 161,
        "agent_id": "A1309",
        "lead_reference": "LEAD-9",
        "flags": ["script_preflight_failed"],
        "outcome": Outcome.VERIFIED,
        "disposition_id": 281,
        "final_status": FinalStatus.FINALIZED,
        "created_at": now,
        "updated_at": now,
        "ended_at": now,
        "staged_answers": [
            SaveAnswer(
                parent_lead_id=9,
                lead_id=9,
                question_id=1,
                question="Is your email ada@example.com?",
                answer="Yes",
            )
        ],
    }
    values.update(overrides)
    return CallState.model_validate(values)


def _transcript(at: datetime) -> list[TranscriptLine]:
    return [
        TranscriptLine(
            role=TranscriptRole.CALLER,
            text="My email is ada@example.com and I live at 123 Main Street",
            at=at,
        )
    ]


@pytest.mark.asyncio
async def test_default_record_has_no_question_text_or_transcript(tmp_path) -> None:
    ended = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
    state = _state(ended_at=ended)
    path = await write_call_record(tmp_path, state, _transcript(ended))
    assert path == tmp_path / "records" / "2026-12-11" / "CA1.json"
    assert not transcript_path(path).exists()
    raw = path.read_text(encoding="utf-8")
    document = json.loads(raw)
    assert "ada@example.com" not in raw
    assert "123 Main Street" not in raw
    assert "Is your email" not in raw
    assert "transcript" not in document
    assert document["answers"] == [{"question_key": "9:1", "answer": "Yes"}]
    assert document["stage_path"] == ["created", "rep_client", "ended"]
    assert document["client_id"] == 161
    assert document["agent_id"] == "A1309"
    assert document["lead_reference"] == "LEAD-9"
    assert document["flags"] == ["script_preflight_failed"]
    assert document["outcome"] == "verified"
    assert document["disposition_id"] == 281
    assert document["final_status"] == "finalized"
    assert set(document) == {
        "correlation_id",
        "call_sid",
        "created_at",
        "updated_at",
        "ended_at",
        "stage_path",
        "client_id",
        "agent_id",
        "lead_reference",
        "flags",
        "outcome",
        "disposition_id",
        "final_status",
        "answers",
    }


@pytest.mark.asyncio
async def test_transcript_file_only_when_enabled_and_mode_0600(tmp_path) -> None:
    ended = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
    state = _state(ended_at=ended)
    path = await write_call_record(
        tmp_path,
        state,
        _transcript(ended),
        record_transcripts=True,
    )
    spoken = transcript_path(path)
    assert spoken.is_file()
    assert spoken.name == "CA1.transcript.json"
    assert spoken.stat().st_mode & 0o777 == 0o600
    body = json.loads(spoken.read_text(encoding="utf-8"))
    assert body["transcript"][0]["text"].startswith("My email is ada@example.com")
    default = path.read_text(encoding="utf-8")
    assert "ada@example.com" not in default
    assert "123 Main Street" not in default


@pytest.mark.asyncio
async def test_date_folder_uses_utc_not_local_offset(tmp_path) -> None:
    state = _state()
    state.ended_at = datetime.fromisoformat("2026-12-11T01:00:00+05:30")
    path = record_path(tmp_path, state)
    assert path == tmp_path / "records" / "2026-12-10" / "CA1.json"
    written = await write_call_record(tmp_path, state, [])
    assert written == path


@pytest.mark.asyncio
async def test_record_log_has_no_pi(tmp_path) -> None:
    state = _state()
    captured: list[str] = []
    sink = logger.add(lambda message: captured.append(str(message)), format="{message}")
    try:
        await write_call_record(
            tmp_path,
            state,
            _transcript(state.ended_at or state.updated_at),
            record_transcripts=True,
        )
    finally:
        logger.remove(sink)
    blob = "\n".join(captured)
    assert "call record written" in blob
    assert "ada@example.com" not in blob
    assert "123 Main Street" not in blob
    assert "LEAD-9" not in blob
    assert "A1309" not in blob


@pytest.mark.asyncio
async def test_unsafe_call_sid_is_not_written(tmp_path) -> None:
    state = _state(call_sid="CA1")
    object.__setattr__(state, "call_sid", "../CA1")
    with pytest.raises(ValueError, match="call_sid"):
        await write_call_record(tmp_path, state, [])
    assert list(tmp_path.rglob("*.json")) == []


@pytest.mark.asyncio
async def test_prune_deletes_old_date_folders_only(tmp_path) -> None:
    today = date(2026, 12, 11)
    old = tmp_path / "records" / "2026-11-10"
    boundary = tmp_path / "records" / "2026-11-11"
    current = tmp_path / "records" / "2026-12-11"
    other = tmp_path / "records" / "notes"
    for folder in (old, boundary, current, other):
        folder.mkdir(parents=True)
        (folder / "CA1.json").write_text("{}", encoding="utf-8")
    (tmp_path / "records" / "loose.json").write_text("{}", encoding="utf-8")

    removed = await prune_records(tmp_path, retention_days=30, today=today)
    assert removed == 1
    assert not old.exists()
    assert (boundary / "CA1.json").is_file()
    assert (current / "CA1.json").is_file()
    assert (other / "CA1.json").is_file()
    assert (tmp_path / "records" / "loose.json").is_file()
    assert await prune_records(tmp_path / "missing", retention_days=30, today=today) == 0
