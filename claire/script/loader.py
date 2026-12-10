"""validate-lead response -> LeadScript, plus rendering, eligibility and disposition selection.

Handover sections 4 and 6.5. Every check that fails raises ScriptPreflightError: the call must not
enter the customer stage with a script that is not fully understood (never guess).

ASSUMED raw shapes (confirm against a captured validate-lead fixture, Phase 3):
- question_conditions: [{"leadId": int, "questionId": int, "answer": "positive"|<literal>}]
- editable_field_details: [{"field_id": int, "label": str, "meta_key": str, "tag": "[EMAIL]"}]
- dispositions: {"verified": [{"id": int, "description": str}], "decline": [...], "hangup": [...]}
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

from claire.domain.models import (
    Condition,
    Disposition,
    EnrollmentTag,
    IdentityKind,
    LeadScript,
    Question,
    QuestionType,
)

TAG = re.compile(r"\[[^\[\]]+\]")

QTYPES = {
    "yes_no": QuestionType.YES_NO,
    "yes/no": QuestionType.YES_NO,
    "yesno": QuestionType.YES_NO,
    "open_ended": QuestionType.OPEN_ENDED,
    "open-ended": QuestionType.OPEN_ENDED,
    "open": QuestionType.OPEN_ENDED,
    "statement": QuestionType.STATEMENT,
    "disclosure": QuestionType.STATEMENT,
    "info": QuestionType.STATEMENT,
}

IDENTITY_KEYWORDS: list[tuple[IdentityKind, tuple[str, ...]]] = [
    (IdentityKind.EMAIL, ("email", "e-mail")),
    (IdentityKind.DOB, ("birth", "dob")),
    (IdentityKind.PHONE, ("phone", "mobile", "telephone")),
    (IdentityKind.ADDRESS, ("address", "street", "zip")),
    (IdentityKind.NAME, ("name",)),
]

CATEGORY_KEYS = {"verified": "verified", "decline": "decline", "customerhangup": "hangup"}


class ScriptPreflightError(Exception):
    pass


class DispositionPolicy(BaseModel):
    """Approved category -> exact disposition description (env TPV360_DISPOSITION_POLICY)."""

    approved: bool = False
    descriptions: dict[str, str] = Field(
        default_factory=dict
    )  # e.g. {"decline": "Customer declined"}


# ---------------------------------------------------------------- helpers


def _identity_of(text: str) -> IdentityKind | None:
    low = text.lower()
    for kind, words in IDENTITY_KEYWORDS:
        if any(w in low for w in words):
            return kind
    return None


def edit_meta_key(tag: EnrollmentTag) -> str:
    """edit-tag.metaKey: the tag's meta_key, except the generic "value" maps to the label slug
    ("Email" -> "email"), as in the current backend (handover 6.2)."""
    if tag.meta_key and tag.meta_key != "value":
        return tag.meta_key
    return re.sub(r"[^a-z0-9]+", "_", tag.label.lower()).strip("_")


def _tag_values(script: LeadScript, lead_id: int | None) -> dict[str, str]:
    values: dict[str, str] = {}
    lead_ids = [lead_id] if lead_id is not None else list(script.tags) + list(script.enrollment)
    for lid in lead_ids:
        for k, v in script.tags.get(lid, {}).items():
            values.setdefault(k, v)
        for k, t in script.enrollment.get(lid, {}).items():
            values.setdefault(k, t.value)
    return values


def render(script: LeadScript, text: str, lead_id: int | None = None) -> str:
    """Replace every [TAG] with the lead's current value. Unknown tag -> ScriptPreflightError."""
    values = _tag_values(script, lead_id)

    def sub(m: re.Match) -> str:
        if m.group(0) not in values:
            raise ScriptPreflightError(f"unresolved tag {m.group(0)}")
        return values[m.group(0)]

    return TAG.sub(sub, text)


def apply_edit(script: LeadScript, lead_id: int, tag: str, value: str) -> None:
    """After an ACKNOWLEDGED edit-tag: update the local value so later text uses it."""
    script.enrollment[lead_id][tag].value = value


def eligible(q: Question, outcomes: dict[str, str]) -> bool:
    """outcomes: question_key -> "positive" | "negative" for questions answered so far."""
    if not q.conditions:
        return True
    results = [outcomes.get(c.question_key) == c.expected for c in q.conditions]
    return all(results) if q.condition_operator.upper() == "AND" else any(results)


# ---------------------------------------------------------------- loading


def load_lead(raw: dict[str, Any]) -> LeadScript:
    if raw.get("status") != "success" or raw.get("isValid") is not True:
        raise ScriptPreflightError("lead is not valid")
    if not isinstance(raw.get("parentLeadId"), int):
        raise ScriptPreflightError("parentLeadId missing")
    raw_questions = raw.get("questions") or []
    if not raw_questions:
        raise ScriptPreflightError("no questions")

    tags: dict[int, dict[str, str]] = {}
    enrollment: dict[int, dict[str, EnrollmentTag]] = {}
    for lid_str, block in (raw.get("tags") or {}).items():
        lid = int(lid_str)
        tags[lid] = {k: str(v) for k, v in block.items() if k != "enrollment_tags"}
        enrollment[lid] = {
            tag: EnrollmentTag(
                tag=tag,
                field_id=int(meta["field_id"]),
                label=str(meta.get("label", "")),
                meta_key=str(meta.get("meta_key", "value")),
                value=str(meta.get("value", "")),
            )
            for tag, meta in (block.get("enrollment_tags") or {}).items()
        }

    questions: list[Question] = []
    seen: set[str] = set()
    for rq in raw_questions:
        lead_id, qid = int(rq["leadId"]), int(rq["questionId"])
        key = f"{lead_id}:{qid}"
        if key in seen:
            raise ScriptPreflightError(f"duplicate question {key}")
        qtype = QTYPES.get(str(rq.get("question_type", "")).strip().lower())
        if qtype is None:
            raise ScriptPreflightError(f"{key}: unknown question_type {rq.get('question_type')!r}")
        pos, neg = str(rq.get("positive_ans") or ""), str(rq.get("negative_ans") or "")
        if qtype != QuestionType.STATEMENT and (not pos or not neg):
            raise ScriptPreflightError(f"{key}: positive_ans / negative_ans missing")

        lead_tags = enrollment.get(lead_id, {})
        editable_tags = []
        for d in rq.get("editable_field_details") or []:
            tag = d.get("tag") or next(
                (t for t, m in lead_tags.items() if m.field_id == int(d.get("field_id", -1))), None
            )
            if tag not in lead_tags:
                raise ScriptPreflightError(f"{key}: editable field not in enrollment tags")
            editable_tags.append(tag)
        is_editable = bool(int(rq.get("is_editable") or 0))
        if is_editable and not editable_tags:
            raise ScriptPreflightError(f"{key}: editable question without editable fields")

        conditions = []
        for c in rq.get("question_conditions") or []:
            target = f"{int(c['leadId'])}:{int(c['questionId'])}"
            if target not in seen:
                raise ScriptPreflightError(f"{key}: condition on later/unknown question {target}")
            ans = str(c.get("answer", "")).strip()
            target_q = next(q for q in questions if q.key == target)
            if ans.lower() == "positive" or ans == target_q.positive_ans:
                expected = "positive"
            elif ans.lower() == "negative" or ans == target_q.negative_ans:
                expected = "negative"
            else:
                raise ScriptPreflightError(f"{key}: condition answer {ans!r} not understood")
            conditions.append(Condition(question_key=target, expected=expected))

        identity, identity_tag = None, None
        if qtype == QuestionType.OPEN_ENDED:
            candidates = editable_tags + TAG.findall(rq.get("question", ""))
            for tag in candidates:
                meta = lead_tags.get(tag)
                kind = _identity_of(f"{tag} {meta.label if meta else ''}")
                if kind and meta:
                    identity, identity_tag = kind, tag
                    break
            if identity is None:
                kind = _identity_of(rq.get("question", ""))
                if kind:
                    identity_tag = next(
                        (t for t, m in lead_tags.items() if _identity_of(f"{t} {m.label}") == kind),
                        None,
                    )
                    if identity_tag is None:
                        raise ScriptPreflightError(f"{key}: no enrollment value for {kind}")
                    identity = kind

        questions.append(
            Question(
                lead_id=lead_id,
                question_id=qid,
                text=str(rq.get("question", "")),
                qtype=qtype,
                positive_ans=pos,
                negative_ans=neg,
                is_editable=is_editable,
                continue_on_negative=bool(int(rq.get("continue_on_negative_answer") or 0)),
                condition_operator=str(rq.get("condition_operator") or "AND").upper(),
                conditions=conditions,
                editable_tags=editable_tags,
                identity=identity,
                identity_tag=identity_tag,
            )
        )
        seen.add(key)

    dispositions = {
        cat: [
            Disposition(
                id=int(d.get("id", d.get("dispositionId"))),
                description=str(d.get("description", d.get("name", ""))),
            )
            for d in items
        ]
        for cat, items in (raw.get("dispositions") or {}).items()
    }
    closing = raw.get("closingScripts") or {}
    script = LeadScript(
        parent_lead_id=raw["parentLeadId"],
        questions=questions,
        tags=tags,
        enrollment=enrollment,
        dispositions=dispositions,
        verification_message=str(closing.get("verificationMessage", "")),
        decline_message=str(closing.get("declineMessage", "")),
    )
    for q in questions:  # every tag must resolve
        render(script, q.text, q.lead_id)
    render(script, script.verification_message)
    render(script, script.decline_message)
    return script


def select_disposition(script: LeadScript, category: str, policy: DispositionPolicy) -> int | None:
    """Disposition id for verified / decline / customerhangup, or None when it cannot be resolved
    without guessing (then finalize must NOT write anything)."""
    items = script.dispositions.get(CATEGORY_KEYS[category], [])
    wanted = policy.descriptions.get(category) if policy.approved else None
    if wanted:
        hits = [d for d in items if d.description.strip().lower() == wanted.strip().lower()]
    elif category == "verified":
        hits = items
    else:
        return None
    if category == "decline":
        hits = [d for d in hits if "declined by agent" not in d.description.lower()]
    return hits[0].id if len(hits) == 1 else None
