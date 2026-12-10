"""Domain contract: the TPV360 lead script as Claire uses it, and the engine's inputs/outputs.

THIS FILE IS A CONTRACT shared by the loader, the engine, finalize and the tests.
Change it only together with docs/FLOW.md and the acceptance tests.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field

# ---------------------------------------------------------------- the lead script


class QuestionType(StrEnum):
    YES_NO = "yes_no"
    OPEN_ENDED = "open_ended"  # caller states something (identity capture or free answer)
    STATEMENT = "statement"  # disclosure: spoken, never answered, never saved


class IdentityKind(StrEnum):
    NAME = "name"
    ADDRESS = "address"
    PHONE = "phone"
    EMAIL = "email"
    DOB = "dob"


class EnrollmentTag(BaseModel):
    """One editable enrollment value, e.g. tags[leadId]["enrollment_tags"]["[EMAIL]"]."""

    tag: str  # "[EMAIL]"
    field_id: int
    label: str  # "Email"
    meta_key: str  # "value" (raw) - see edit_meta_key()
    value: str


class Condition(BaseModel):
    """'Ask this question only if <question_key> was answered <expected>'."""

    question_key: str  # "leadId:questionId" of an EARLIER question
    expected: str  # "positive" | "negative"


class Question(BaseModel):
    lead_id: int
    question_id: int
    text: str  # vendor template with [TAGS]
    qtype: QuestionType
    positive_ans: str = ""  # literal saved on a positive answer
    negative_ans: str = ""  # literal saved on a negative answer
    is_editable: bool = False
    continue_on_negative: bool = False
    condition_operator: str = "AND"  # "AND" | "OR"
    conditions: list[Condition] = Field(default_factory=list)
    editable_tags: list[str] = Field(default_factory=list)  # tags from editable_field_details
    identity: IdentityKind | None = None  # set for identity capture questions
    identity_tag: str | None = None  # enrollment tag holding the expected identity value

    @property
    def key(self) -> str:
        return f"{self.lead_id}:{self.question_id}"


class Disposition(BaseModel):
    id: int
    description: str


class LeadScript(BaseModel):
    parent_lead_id: int
    questions: list[Question]  # in vendor order
    tags: dict[int, dict[str, str]] = Field(default_factory=dict)  # plain tags per leadId
    enrollment: dict[int, dict[str, EnrollmentTag]] = Field(default_factory=dict)
    dispositions: dict[str, list[Disposition]] = Field(default_factory=dict)
    verification_message: str = ""  # closingScripts.verificationMessage (template)
    decline_message: str = ""  # closingScripts.declineMessage (template)


# ---------------------------------------------------------------- engine I/O


class Intent(StrEnum):
    YES = "yes"
    NO = "no"
    UNCLEAR = "unclear"
    VALUE = "value"  # caller stated something: see Turn.value / Turn.fields


class Turn(BaseModel):
    """One caller turn, as interpreted by the LLM (or the yes/no fast path).

    fields: structured parts for identity answers, any subset of:
      name, street, unit, city, county, state, zip, phone, email, dob, spelled
    value: a single free value (a corrected email, an answer to a free question)
    """

    intent: Intent
    value: str | None = None
    fields: dict[str, str] = Field(default_factory=dict)
    quote: str = ""


class Expect(StrEnum):
    YES_NO = "yes_no"
    VALUE = "value"  # identity parts or a free value
    SPELLING = "spelling"  # letters of a name or email
    NONE = "none"


class Outcome(StrEnum):
    VERIFIED = "verified"
    DECLINED = "declined"
    INCOMPLETE = "incomplete"  # abort: hang-up, silence, system error


class SaveAnswer(BaseModel):
    """Body of POST /save-answers (field names mapped to camelCase by the TPV client)."""

    parent_lead_id: int
    lead_id: int
    question_id: int
    question: str  # fully rendered question text
    answer: str  # positive_ans or negative_ans literal


class EditTagRequest(BaseModel):
    """Body of POST /edit-tag. Sent only after the caller authorised the change."""

    lead_id: int
    field_id: int
    meta_key: str
    value: str


class Step(BaseModel):
    """What the runtime does next.

    1. If `edit` is set: call edit-tag (blocking), then engine.on_edit_result(ok) for the next step
       (`say` is a short holding line to speak while waiting).
    2. Otherwise speak `say` word for word and wait for `expect`.
    """

    say: str
    expect: Expect
    question_key: str | None = None
    edit: EditTagRequest | None = None
    done: bool = False
    outcome: Outcome | None = None
    flags: list[str] = Field(default_factory=list)  # new flags raised on this transition
