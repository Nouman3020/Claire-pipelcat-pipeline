"""Finalization (handover 6.1, 6.4, 6.5): ordered answer commit, then /verification.

Rules:
- category: VERIFIED -> "verified"; DECLINED -> "decline"; INCOMPLETE after a customer hang-up ->
  "customerhangup"; any other INCOMPLETE -> nothing is written (SKIPPED).
- The disposition is selected BEFORE any write. Unresolved -> no writes (DISPOSITION_UNRESOLVED).
- save-answers: one POST per staged answer, in order, skipping keys already saved (idempotent
  replays). The first failure stops the commit (COMMIT_FAILED) and verification is not sent.
- verification: callDropped "yes" only for customerhangup.
- The closing message (rendered from closingScripts) is returned only when the verification was
  acknowledged and the category is verified or decline. `withheld` customer details (not verified
  on this call) are left out of it.
"""

from __future__ import annotations

from collections.abc import Collection
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, Field

from claire.domain.models import LeadScript, Outcome, SaveAnswer
from claire.script.loader import DispositionPolicy, render, select_disposition
from claire.speech import for_speech
from claire.tpv.ack import TPVUncertain


class TPVPort(Protocol):
    async def save_answer(self, answer: SaveAnswer) -> None: ...

    async def verification(
        self, reference_id: str, call_id: str, disposition_id: int, call_dropped: str
    ) -> None: ...


class FinalStatus(StrEnum):
    FINALIZED = "finalized"
    SKIPPED = "skipped"
    DISPOSITION_UNRESOLVED = "disposition_unresolved"
    COMMIT_FAILED = "commit_failed"
    VERIFICATION_FAILED = "verification_failed"


class FinalResult(BaseModel):
    status: FinalStatus
    category: str | None = None
    disposition_id: int | None = None
    saved: list[str] = Field(default_factory=list)  # "leadId:questionId" acknowledged in this run
    closing: str = ""  # rendered closing message, ready for TTS, when allowed


def answer_key(a: SaveAnswer) -> str:
    return f"{a.lead_id}:{a.question_id}"


async def finalize(
    script: LeadScript,
    staged: list[SaveAnswer],
    outcome: Outcome,
    *,
    call_sid: str,
    lead_reference: str,
    port: TPVPort,
    policy: DispositionPolicy,
    hangup: bool = False,
    already_saved: set[str] | None = None,
    withheld: Collection[str] = (),
) -> FinalResult:
    if outcome == Outcome.VERIFIED:
        category = "verified"
    elif outcome == Outcome.DECLINED:
        category = "decline"
    elif hangup:
        category = "customerhangup"
    else:
        return FinalResult(status=FinalStatus.SKIPPED)

    disposition = select_disposition(script, category, policy)
    if disposition is None:
        return FinalResult(status=FinalStatus.DISPOSITION_UNRESOLVED, category=category)

    done = set(already_saved or ())
    saved: list[str] = []
    for answer in staged:
        key = answer_key(answer)
        if key in done:
            continue
        try:
            await port.save_answer(answer)
        except TPVUncertain:
            return FinalResult(
                status=FinalStatus.COMMIT_FAILED,
                category=category,
                disposition_id=disposition,
                saved=saved,
            )
        saved.append(key)
        done.add(key)

    try:
        await port.verification(
            reference_id=lead_reference,
            call_id=call_sid,
            disposition_id=disposition,
            call_dropped="yes" if category == "customerhangup" else "no",
        )
    except TPVUncertain:
        return FinalResult(
            status=FinalStatus.VERIFICATION_FAILED,
            category=category,
            disposition_id=disposition,
            saved=saved,
        )

    closing = ""
    if category == "verified":
        closing = for_speech(render(script, script.verification_message, withheld=withheld))
    elif category == "decline":
        closing = for_speech(render(script, script.decline_message, withheld=withheld))
    return FinalResult(
        status=FinalStatus.FINALIZED,
        category=category,
        disposition_id=disposition,
        saved=saved,
        closing=closing,
    )
