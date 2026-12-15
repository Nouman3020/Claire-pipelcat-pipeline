"""validate-lead response -> LeadScript, plus rendering, eligibility and disposition selection.

Handover sections 4 and 6.5, checked against a real newdev response (client 161,
tests/fixtures/validate_lead_real.json). Every check that fails raises ScriptPreflightError: the
call must not enter the customer stage with a script that is not fully understood.

Real shapes:
- editable_field_details: [{"field_id", "field_label", "field_meta_details": [{"meta_key",
  "meta_value"}]}]
- tags[leadId]: plain tags (values may be null or numbers) + "enrollment_tags": {"[TAG]":
  {"field_id", "label", "value", "meta_key"?, "field_details"?: [{"meta_key", "meta_value"}]}}
- dispositions: {"verified" | "decline" | "hangup": [{"id", "type", "description"}]}
- Open-ended questions end with an agent-only hint naming the expected value, e.g.
  "Please state your first and last name. ([ACCOUNT HOLDER FULL NAME])". The hint is never spoken.
ASSUMED (not seen yet): question_conditions: [{"leadId", "questionId", "answer"}].
"""

from __future__ import annotations

import re
from collections.abc import Collection
from typing import Any

from pydantic import BaseModel, Field

from claire.domain.models import (
    Condition,
    Disposition,
    EditableField,
    EnrollmentTag,
    IdentityKind,
    LeadScript,
    Question,
    QuestionType,
)

TAG = re.compile(r"\[[^\[\]]+\]")
HINT = re.compile(r"\s*\(\s*(?:\[[^\[\]]+\]\s*)+\)")

QTYPES = {
    "yes_no": QuestionType.YES_NO, "yes/no": QuestionType.YES_NO, "yesno": QuestionType.YES_NO,
    "open_ended": QuestionType.OPEN_ENDED, "open-ended": QuestionType.OPEN_ENDED,
    "open": QuestionType.OPEN_ENDED, "statement": QuestionType.STATEMENT,
    "disclosure": QuestionType.STATEMENT, "info": QuestionType.STATEMENT,
}  # fmt: skip

IDENTITY_KEYWORDS: list[tuple[IdentityKind, tuple[str, ...]]] = [
    (IdentityKind.EMAIL, ("email", "e-mail")),
    (IdentityKind.DOB, ("birth", "dob")),
    (IdentityKind.PHONE, ("phone", "mobile", "telephone")),
    (IdentityKind.ACCOUNT_NUMBER, ("account number", "account no")),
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


def _str(value: Any) -> str:
    return "" if value is None else str(value)


def edit_meta_key(meta_key: str, label: str) -> str:
    """edit-tag.metaKey: the field's meta_key, except the generic "value" maps to the label slug
    ("Email" -> "email"), as in the current backend (handover 6.2)."""
    if meta_key and meta_key != "value":
        return meta_key
    return re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")


def spoken_template(text: str) -> str:
    """Drop agent-only hints such as " ([ACCOUNT HOLDER FULL NAME])" from what Claire says."""
    return HINT.sub("", text).strip()


def _tag_values(script: LeadScript, lead_id: int | None) -> dict[str, str]:
    values: dict[str, str] = {}
    lead_ids = [lead_id] if lead_id is not None else list(script.tags) + list(script.enrollment)
    for lid in lead_ids:
        for k, v in script.tags.get(lid, {}).items():
            values.setdefault(k, v)
        for k, t in script.enrollment.get(lid, {}).items():
            values.setdefault(k, t.value)
    return values


_GAP = "\x00"


def render(
    script: LeadScript,
    text: str,
    lead_id: int | None = None,
    withheld: Collection[str] = (),
) -> str:
    """Replace every [TAG] with the lead's current value (null -> empty) and tidy spacing.
    Unknown tag -> ScriptPreflightError.

    `withheld` tags render as nothing, and the sentence around them is tidied:
    "Hi, [NAME] This verification" -> "Hi. This verification".
    """
    values = _tag_values(script, lead_id)

    def sub(m: re.Match) -> str:
        if m.group(0) not in values:
            raise ScriptPreflightError(f"unresolved tag {m.group(0)}")
        if m.group(0) in withheld:
            return _GAP
        return values[m.group(0)]

    out = TAG.sub(sub, text)
    out = re.sub(rf",\s*{_GAP}\s*(?=[A-Z])", ". ", out)  # "Hi, <name> This" -> "Hi. This"
    out = re.sub(rf"[,]?\s*{_GAP}\s*(?=[.?!,])", "", out)  # "Thanks, <name>." -> "Thanks."
    out = out.replace(_GAP, "")
    out = re.sub(r"\s+([.,?!])", r"\1", out)
    return re.sub(r"\s{2,}", " ", out).strip()


def customer_tags(script: LeadScript) -> dict[str, IdentityKind]:
    """Enrollment tags that hold a customer's identity detail, with the detail's kind."""
    out: dict[str, IdentityKind] = {}
    for tags in script.enrollment.values():
        for tag, meta in tags.items():
            kind = _identity_of(f"{tag} {meta.label}")
            if kind is not None:
                out[tag] = kind
    return out


def apply_edits(script: LeadScript, lead_id: int, field_id: int, changes: dict[str, str]) -> None:
    """After ACKNOWLEDGED edit-tag call(s): update every local copy of the changed metas
    (editable field details, enrollment tag values and composite parts)."""
    for q in script.questions:
        for f in q.editable_fields:
            if f.field_id == field_id:
                f.metas.update({k: v for k, v in changes.items() if k in f.metas})
    for tag in script.enrollment.get(lead_id, {}).values():
        if tag.field_id != field_id:
            continue
        if tag.meta_key in changes:
            tag.value = changes[tag.meta_key]
        if tag.parts:
            tag.parts.update({k: v for k, v in changes.items() if k in tag.parts})
            if "value" in changes and not any(k in tag.parts for k in changes):
                tag.value = changes["value"]


def eligible(q: Question, outcomes: dict[str, str]) -> bool:
    """outcomes: question_key -> "positive" | "negative" for questions answered so far."""
    if not q.conditions:
        return True
    results = [outcomes.get(c.question_key) == c.expected for c in q.conditions]
    return all(results) if q.condition_operator.upper() == "AND" else any(results)


# ---------------------------------------------------------------- loading


def _enrollment(block: dict[str, Any]) -> dict[str, EnrollmentTag]:
    out = {}
    for tag, meta in (block.get("enrollment_tags") or {}).items():
        out[tag] = EnrollmentTag(
            tag=tag,
            field_id=int(meta["field_id"]),
            label=_str(meta.get("label")),
            meta_key=_str(meta.get("meta_key")) or "value",
            value=_str(meta.get("value")),
            parts={
                _str(d.get("meta_key")): _str(d.get("meta_value"))
                for d in meta.get("field_details") or []
            },
        )
    return out


def _identity_tag(
    kind: IdentityKind, tags: dict[str, EnrollmentTag], prefer: list[str]
) -> str | None:
    """The enrollment tag holding the expected value: a hinted tag first, else the composite /
    top-level tag of that kind (e.g. "[ACCOUNT HOLDER FULL NAME]", not "... -> FIRST NAME")."""
    for tag in prefer:
        if tag in tags and _identity_of(f"{tag} {tags[tag].label}") == kind:
            return tag
    candidates = [t for t, m in tags.items() if _identity_of(f"{t} {m.label}") == kind]
    candidates.sort(key=lambda t: ("->" in t, not tags[t].parts))
    return candidates[0] if candidates else None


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
        tags[lid] = {k: _str(v) for k, v in block.items() if k != "enrollment_tags"}
        enrollment[lid] = _enrollment(block)

    questions: list[Question] = []
    seen: set[str] = set()
    for rq in raw_questions:
        lead_id, qid = int(rq["leadId"]), int(rq["questionId"])
        key = f"{lead_id}:{qid}"
        if key in seen:
            raise ScriptPreflightError(f"duplicate question {key}")
        qtype = QTYPES.get(_str(rq.get("question_type")).strip().lower())
        if qtype is None:
            raise ScriptPreflightError(f"{key}: unknown question_type {rq.get('question_type')!r}")
        pos, neg = _str(rq.get("positive_ans")), _str(rq.get("negative_ans"))
        if qtype != QuestionType.STATEMENT and (not pos or not neg):
            raise ScriptPreflightError(f"{key}: positive_ans / negative_ans missing")
        text = _str(rq.get("question"))

        editable_fields = [
            EditableField(
                field_id=int(d["field_id"]),
                label=_str(d.get("field_label") or d.get("label")),
                metas={
                    _str(m.get("meta_key")): _str(m.get("meta_value"))
                    for m in d.get("field_meta_details") or []
                },
            )
            for d in rq.get("editable_field_details") or []
        ]
        is_editable = bool(int(rq.get("is_editable") or 0))
        if is_editable and not any(f.metas for f in editable_fields):
            raise ScriptPreflightError(f"{key}: editable question without editable fields")

        conditions = []
        for c in rq.get("question_conditions") or []:
            target = f"{int(c['leadId'])}:{int(c['questionId'])}"
            if target not in seen:
                raise ScriptPreflightError(f"{key}: condition on later/unknown question {target}")
            ans = _str(c.get("answer")).strip()
            target_q = next(q for q in questions if q.key == target)
            if ans.lower() == "positive" or ans == target_q.positive_ans:
                expected = "positive"
            elif ans.lower() == "negative" or ans == target_q.negative_ans:
                expected = "negative"
            else:
                raise ScriptPreflightError(f"{key}: condition answer {ans!r} not understood")
            conditions.append(Condition(question_key=target, expected=expected))

        lead_tags = enrollment.get(lead_id, {})
        identity, identity_tag = None, None
        if qtype == QuestionType.OPEN_ENDED:
            hinted = [t for h in HINT.findall(text) for t in TAG.findall(h)]
            for tag in hinted + TAG.findall(text):
                meta = lead_tags.get(tag)
                if meta and (kind := _identity_of(f"{tag} {meta.label}")):
                    identity = kind
                    break
            if identity is None:
                identity = _identity_of(spoken_template(text))
            if identity is None and editable_fields:
                identity = _identity_of(editable_fields[0].label)
            if identity is not None:
                identity_tag = _identity_tag(identity, lead_tags, hinted)
                if identity_tag is None:
                    raise ScriptPreflightError(f"{key}: no enrollment value for {identity}")

        questions.append(
            Question(
                lead_id=lead_id,
                question_id=qid,
                text=text,
                spoken=spoken_template(text),
                qtype=qtype,
                positive_ans=pos,
                negative_ans=neg,
                is_editable=is_editable,
                continue_on_negative=bool(int(rq.get("continue_on_negative_answer") or 0)),
                condition_operator=_str(rq.get("condition_operator") or "AND").upper(),
                conditions=conditions,
                editable_fields=editable_fields,
                identity=identity,
                identity_tag=identity_tag,
            )
        )
        seen.add(key)

    dispositions = {
        cat: [
            Disposition(
                id=int(d.get("id", d.get("dispositionId"))),
                description=_str(d.get("description", d.get("name"))),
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
        verification_message=_str(closing.get("verificationMessage")),
        decline_message=_str(closing.get("declineMessage")),
    )
    for q in questions:  # every spoken tag must resolve
        render(script, q.spoken, q.lead_id)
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
