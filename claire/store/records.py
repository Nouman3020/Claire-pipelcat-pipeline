"""Final call record on disk.

The default file is a whitelist: identifiers, flags, outcome, and answer literals.
Question text and the transcript are not written unless `RECORD_TRANSCRIPTS` is on,
and then only into a separate mode-0600 file. Logs never include either.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path

from loguru import logger
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from claire.store.calls import CallState, require_call_sid

_DATE_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RECORD_KEYS = frozenset(
    {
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
)


class TranscriptRole(StrEnum):
    CLAIRE = "claire"
    CALLER = "caller"
    SYSTEM = "system"


class TranscriptLine(BaseModel):
    """One spoken or system line. `text` may contain PI and must not be logged."""

    model_config = ConfigDict(extra="forbid")

    role: TranscriptRole
    text: str
    at: AwareDatetime


class RecordedAnswer(BaseModel):
    """Positive or negative literal only. Never the spoken question."""

    model_config = ConfigDict(extra="forbid")

    question_key: str
    answer: str


class CallRecord(BaseModel):
    """Fields allowed in the default record. Extra keys are rejected."""

    model_config = ConfigDict(extra="forbid")

    correlation_id: str
    call_sid: str
    created_at: AwareDatetime
    updated_at: AwareDatetime
    ended_at: AwareDatetime | None = None
    stage_path: list[str]
    client_id: int | None = None
    agent_id: str | None = None
    lead_reference: str | None = None
    flags: list[str] = Field(default_factory=list)
    outcome: str | None = None
    disposition_id: int | None = None
    final_status: str | None = None
    answers: list[RecordedAnswer] = Field(default_factory=list)


def record_path(data_dir: Path, state: CallState) -> Path:
    """`DATA_DIR/records/<UTC date>/<call_sid>.json`. Date comes from `ended_at`."""
    sid = require_call_sid(state.call_sid)
    when = state.ended_at or state.updated_at
    day = when.astimezone(UTC).date().isoformat()
    return data_dir / "records" / day / f"{sid}.json"


def transcript_path(record: Path) -> Path:
    return record.with_name(f"{record.stem}.transcript.json")


def to_call_record(state: CallState) -> CallRecord:
    """Whitelist copy. Question text on staged answers is dropped."""
    path = [stage.value for stage in state.stage_path] or [state.stage.value]
    return CallRecord(
        correlation_id=state.correlation_id,
        call_sid=state.call_sid,
        created_at=state.created_at,
        updated_at=state.updated_at,
        ended_at=state.ended_at,
        stage_path=path,
        client_id=state.client_id,
        agent_id=state.agent_id,
        lead_reference=state.lead_reference,
        flags=list(state.flags),
        outcome=None if state.outcome is None else state.outcome.value,
        disposition_id=state.disposition_id,
        final_status=None if state.final_status is None else state.final_status.value,
        answers=[
            RecordedAnswer(question_key=f"{item.lead_id}:{item.question_id}", answer=item.answer)
            for item in state.staged_answers
        ],
    )


async def write_call_record(
    data_dir: Path,
    state: CallState,
    transcript: Sequence[TranscriptLine] | None = None,
    *,
    record_transcripts: bool = False,
) -> Path:
    """Write the whitelist record. Transcript file only when `record_transcripts` is true."""
    path = record_path(data_dir, state)
    document = to_call_record(state).model_dump(mode="json")
    if set(document) != _RECORD_KEYS:
        raise RuntimeError("call record keys drifted from the whitelist")
    payload = json.dumps(document, ensure_ascii=False, indent=2)
    await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
    await _write_atomic(path, payload, mode=None)
    if record_transcripts:
        lines = [line.model_dump(mode="json") for line in (transcript or ())]
        body = json.dumps(
            {"call_sid": state.call_sid, "transcript": lines},
            ensure_ascii=False,
            indent=2,
        )
        await _write_atomic(transcript_path(path), body, mode=0o600)
        logger.bind(call_sid=state.call_sid).info("call transcript written")
    logger.bind(call_sid=state.call_sid).info("call record written")
    return path


async def prune_records(
    data_dir: Path,
    *,
    retention_days: int = 30,
    today: date | None = None,
) -> int:
    """Delete `records/<YYYY-MM-DD>` folders strictly older than `retention_days`."""
    if retention_days < 1:
        raise ValueError("retention_days must be positive")
    root = data_dir / "records"
    if not root.is_dir():
        return 0
    cutoff = (today or datetime.now(UTC).date()) - timedelta(days=retention_days)
    removed = 0
    for child in sorted(root.iterdir()):
        if child.is_symlink() or not child.is_dir() or _DATE_DIR.fullmatch(child.name) is None:
            continue
        folder_day = date.fromisoformat(child.name)
        if folder_day < cutoff:
            await asyncio.to_thread(shutil.rmtree, child)
            removed += 1
    return removed


async def _write_atomic(path: Path, payload: str, *, mode: int | None) -> None:
    tmp = path.parent / f".{path.stem}.{uuid.uuid4().hex}.tmp"
    try:
        await asyncio.to_thread(_write_file, tmp, payload, mode)
        await asyncio.to_thread(tmp.replace, path)
        if mode is not None:
            await asyncio.to_thread(os.chmod, path, mode)
    except BaseException:
        await asyncio.to_thread(_discard, tmp)
        raise


def _write_file(path: Path, payload: str, mode: int | None) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    file_mode = 0o600 if mode is not None else 0o644
    fd = os.open(path, flags, file_mode)
    try:
        os.write(fd, payload.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    if mode is not None:
        os.chmod(path, mode)


def _discard(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return
