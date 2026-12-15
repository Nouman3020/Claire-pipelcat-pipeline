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
    ACCOUNT_NUMBER = "account_number"


class EnrollmentTag(BaseModel):
    """One enrollment value, e.g. tags[leadId]["enrollment_tags"]["[EMAIL]"].

    Composite tags (a full name, an address) carry their parts from `field_details`:
    {"first_name": "Priya", "last_name": "Sharma"} or {"service_address_1": "...", ...}.
    """

    tag: str  # "[EMAIL]"
    field_id: int
    label: str  # "Email"
    meta_key: str = "value"  # absent on composite tags
    value: str
    parts: dict[str, str] = Field(default_factory=dict)


class EditableField(BaseModel):
    """One entry of a question's editable_field_details: what edit-tag may change."""

    field_id: int
    label: str  # field_label, e.g. "Service and Billing address"
    metas: dict[str, str]  # meta_key -> current value, e.g. {"service_city": "Springfield"}


class Condition(BaseModel):
    """'Ask this question only if <question_key> was answered <expected>'."""

    question_key: str  # "leadId:questionId" of an EARLIER question
    expected: str  # "positive" | "negative"


class Question(BaseModel):
    lead_id: int
    question_id: int
    text: str  # vendor template with [TAGS], as received (saved / audited form)
    spoken: str = ""  # template Claire speaks: text minus agent-only "([TAG])" hints
    qtype: QuestionType
    positive_ans: str = ""  # literal saved on a positive answer
    negative_ans: str = ""  # literal saved on a negative answer
    is_editable: bool = False
    continue_on_negative: bool = False
    condition_operator: str = "AND"  # "AND" | "OR"
    conditions: list[Condition] = Field(default_factory=list)
    editable_fields: list[EditableField] = Field(default_factory=list)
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
      name, street, unit, city, county, state, zip, phone, email, dob, account_number, spelled
    value: a single free value (a corrected email, an answer to a free question)
    alternates: other readings of the same answer (e.g. the second recognizer's transcript,
      normalised into the same field names). The engine uses the first reading, primary
      first, that matches the record; if none matches it continues with the primary.
    independent: readings from a recognizer that was NOT given the record's words as hints
      (the live recognizer is, and can write the record's name for a different one). A name
      passes only if this reading, when present, is close to the record too.
    """

    intent: Intent
    value: str | None = None
    fields: dict[str, str] = Field(default_factory=dict)
    quote: str = ""
    alternates: list[dict[str, str]] = Field(default_factory=list)
    independent: dict[str, str] = Field(default_factory=dict)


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

    1. If `edits` is not empty: speak `say` (a short holding line), call edit-tag once per item,
       in order (stop at the first failure), then engine.on_edit_result(all_ok) for the next step.
       An address correction is several edit-tag calls (street, city, state, zip...).
    2. Otherwise speak `say` word for word and wait for `expect`.
    3. `waiting`: the caller asked for a moment. Don't re-prompt on silence; use the long idle wait.
    """

    say: str
    expect: Expect
    question_key: str | None = None
    edits: list[EditTagRequest] = Field(default_factory=list)
    done: bool = False
    waiting: bool = False
    outcome: Outcome | None = None
    flags: list[str] = Field(default_factory=list)  # new flags raised on this transition
