"""Customer-stage engine: runs the TPV360 script one caller turn at a time.

Pure Python (no Pipecat, network, LLM, clock or randomness). Spec: docs/FLOW.md and
tests/acceptance/test_engine.py + test_engine_real.py.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel

from claire.domain.models import (
    EditableField,
    EditTagRequest,
    Expect,
    IdentityKind,
    Intent,
    LeadScript,
    Outcome,
    Question,
    QuestionType,
    SaveAnswer,
    Step,
    Turn,
)
from claire.matching.address import (
    PARTS,
    Address,
    AddressCheck,
    AddressSlots,
    AddressStatus,
    address_from_parts,
    check_address,
    format_address,
    meta_part,
    norm_zip,
    parse_record,
    state_like,
)
from claire.matching.identity import (
    match_account,
    match_dob,
    match_email,
    match_phone,
    normalize_email,
    phone_digits,
)
from claire.matching.name import (
    NameVerdict,
    letter_runs,
    letters,
    match_name,
    spelled_readings,
)
from claire.matching.name import tokens as name_tokens
from claire.script import loader
from claire.script import phrases as P
from claire.speech import alnum, for_speech, say_digits, say_email, spell_out


class EngineSettings(BaseModel):
    name_threshold: float = 0.90  # TPV360_NAME_CONFIRMATION_THRESHOLD
    name_cross_check: float = 0.80  # TPV360_NAME_CROSS_CHECK_THRESHOLD (unhinted recognizer)
    max_unclear: int = 3  # TPV360_IDENTITY_MAX_UNCLEAR
    correction_max_attempts: int = 3  # TPV360_IDENTITY_MAX_ATTEMPTS
    identity_max_tries: int = 3  # TPV360_IDENTITY_MAX_TRIES: wrong answers before the negative path
    # Identity kinds Claire may offer to update (TPV360_EDITABLE_IDENTITIES). None: every field
    # the script marks editable. A kind left out is checked like a non-editable field.
    editable_kinds: frozenset[IdentityKind] | None = None
    max_turns_per_question: int = 10
    address_required: tuple[str, ...] = ("street", "state", "zip")
    introduction: str = ""  # TPV360_CUSTOMER_INTRODUCTION
    vary_acknowledgements: bool = True  # "Got it." / "Great, thank you." ... instead of one phrase
    max_asides: int = 3  # side questions answered per script question before steering back


class Phase(StrEnum):
    ASK = "ask"
    SPELL = "spell"
    ADDRESS = "address"
    OFFER = "offer"
    CAPTURE = "capture"
    READBACK = "readback"
    PERMISSION = "permission"
    WAIT_EDIT = "wait_edit"


REPEAT_LABELS = {
    IdentityKind.PHONE: "phone number",
    IdentityKind.DOB: "date of birth",
    IdentityKind.ACCOUNT_NUMBER: "account number",
}


class CustomerEngine:
    def __init__(self, script: LeadScript, settings: EngineSettings | None = None):
        self.script = script
        self.s = settings or EngineSettings()
        self.staged: list[SaveAnswer] = []
        self.outcomes: dict[str, str] = {}
        self.flags: list[str] = []
        self.outcome: Outcome | None = None
        self._i = -1
        self._started = False
        self._new_flags: list[str] = []
        self._customer_tags = loader.customer_tags(script)
        self._verified: set[IdentityKind] = set()  # details the caller confirmed on this call
        self._reset_question()

    # ------------------------------------------------------------ public API
    @property
    def finished(self) -> bool:
        return self.outcome is not None

    @property
    def current_question(self) -> Question | None:
        if self.finished or not (0 <= self._i < len(self.script.questions)):
            return None
        return self.script.questions[self._i]

    @property
    def expect(self) -> Expect:
        if self.finished or self._phase == Phase.WAIT_EDIT:
            return Expect.NONE
        if self._phase == Phase.SPELL:
            return Expect.SPELLING
        if self._phase in (Phase.ADDRESS, Phase.CAPTURE):
            return Expect.VALUE
        if self._phase == Phase.ASK and self.current_question.qtype == QuestionType.OPEN_ENDED:
            return Expect.VALUE
        return Expect.YES_NO

    def withheld_tags(self) -> set[str]:
        """Customer details not yet verified on this call. Statements and closings never say
        them (no name in the greeting before the caller has given and confirmed it)."""
        return {tag for tag, kind in self._customer_tags.items() if kind not in self._verified}

    def start(self) -> Step:
        if self._started:
            raise RuntimeError("start() called twice")
        self._started = True
        return self._advance([self.s.introduction])

    def repeat(self) -> Step:
        """Caller asked to hear it again: same prompt, no counters change."""
        if self.finished:
            raise RuntimeError("finished")
        return self._step(self._last_say)

    def hold(self) -> Step:
        """Caller asked for a moment ("hold on", "one sec"): acknowledge and wait. No counters
        change; the next turn answers the same question."""
        self._require_active()
        self._new_flags = []
        q = self.current_question
        return Step(
            say=P.TAKE_YOUR_TIME,
            expect=self.expect,
            question_key=q.key if q else None,
            waiting=True,
        )

    def aside(self, answer: str) -> Step:
        """Caller went off-script (a side question, small talk). `answer` is ONE short sentence
        from the runtime (LLM, fixed facts only). Claire says it, then repeats the pending
        prompt, word for word. After `max_asides` on one question she steers back instead."""
        self._require_active()
        self._new_flags = []
        self._asides += 1
        if self._asides > self.s.max_asides:
            if self._asides == self.s.max_asides + 1:
                self._flag(f"aside_limit:{self.current_question.key}")
            return self._step(P.join(P.BACK_TO_SCRIPT, self._last_say))
        return self._step(P.join(answer, self._last_say))

    def _require_active(self) -> None:
        if self.finished:
            raise RuntimeError("finished")
        if self._phase == Phase.WAIT_EDIT:
            raise RuntimeError("waiting for on_edit_result()")

    def abort(self) -> Outcome:
        if not self.finished:
            self.outcome = Outcome.INCOMPLETE
        return self.outcome

    def handle(self, turn: Turn) -> Step:
        if self.finished:
            raise RuntimeError("finished")
        if self._phase == Phase.WAIT_EDIT:
            raise RuntimeError("waiting for on_edit_result()")
        self._new_flags = []
        q = self.current_question
        turn = self._pick_reading(q, turn)
        self._turns += 1
        if self._turns > self.s.max_turns_per_question:
            self._flag(f"turn_limit:{q.key}")
            return self._negative_final(q)
        return {
            Phase.ASK: self._on_ask,
            Phase.SPELL: self._on_spell,
            Phase.ADDRESS: self._on_address,
            Phase.OFFER: self._on_offer,
            Phase.CAPTURE: self._on_capture,
            Phase.READBACK: self._on_readback,
            Phase.PERMISSION: self._on_permission,
        }[self._phase](q, turn)

    def on_edit_result(self, ok: bool) -> Step:
        """Call after the edit-tag request(s) of the last Step: ok = every one acknowledged."""
        if self._phase != Phase.WAIT_EDIT:
            raise RuntimeError("no edit pending")
        self._new_flags = []
        q = self.current_question
        if not ok:
            self._flag(f"edit_failed:{q.key}")
            self.outcome = Outcome.INCOMPLETE
            return self._done(P.EDIT_FAILED)
        field = self._field(q)
        loader.apply_edits(self.script, q.lead_id, field.field_id, self._changes)
        self._flag(f"edited:{q.key}")
        return self._positive(q, prefix=P.UPDATED)

    # ------------------------------------------------------------ readings
    def _pick_reading(self, q: Question, t: Turn) -> Turn:
        """Several recognizers may hear the same answer differently. Use the first reading
        (primary, then alternates) that matches the record; otherwise keep the primary."""
        if not t.alternates or t.intent != Intent.VALUE:
            return t
        readings = [t.fields, *t.alternates]
        for i, fields in enumerate(readings):
            if self._reading_matches(q, t.model_copy(update={"fields": fields})):
                if i:
                    self._flag(f"alternate_reading:{q.key}")
                    return t.model_copy(update={"fields": dict(fields)})
                return t
        return t

    def _reading_matches(self, q: Question, t: Turn) -> bool:
        kind = q.identity
        if self._phase == Phase.SPELL:
            spelled = t.fields.get("spelled") or t.fields.get(kind.value if kind else "") or ""
            if not spelled.strip():
                return False
            if kind == IdentityKind.EMAIL:
                return normalize_email(spelled) == normalize_email(self._spell_target)
            return self._spelled_name(q, spelled, t)
        if self._phase == Phase.ADDRESS or (
            self._phase == Phase.ASK and kind == IdentityKind.ADDRESS
        ):
            if not any(t.fields.get(p) for p in PARTS):
                return False
            slots = AddressSlots(heard=self._slots.heard.model_copy())
            slots.merge(t.fields)
            check = check_address(self._record_address(q), slots.heard, self.s.address_required)
            return check.status == AddressStatus.MATCH
        if self._phase != Phase.ASK:
            return False
        if q.qtype == QuestionType.YES_NO:
            cand = self._candidate_from(q, t) if q.is_editable else None
            return bool(cand) and self._same_as_record(q, cand)
        if kind is None:
            return False
        heard = (t.fields.get(kind.value) or "").strip()
        if not heard:
            return False
        if kind == IdentityKind.NAME:
            res = match_name(self._record_name(q), heard, self.s.name_threshold)
            return res.verdict == NameVerdict.MATCH
        record = self._record_tag(q).value
        checks = {
            IdentityKind.EMAIL: match_email,
            IdentityKind.PHONE: match_phone,
            IdentityKind.DOB: match_dob,
            IdentityKind.ACCOUNT_NUMBER: match_account,
        }
        return bool(checks[kind](record, heard))

    # ------------------------------------------------------------ phases
    def _on_ask(self, q: Question, t: Turn) -> Step:
        if q.qtype == QuestionType.YES_NO:
            if t.intent == Intent.YES:
                return self._positive(q)
            if t.intent == Intent.NO:
                return self._negative(q, candidate=self._candidate_from(q, t))
            if t.intent == Intent.VALUE and self._can_edit(q):
                cand = self._candidate_from(q, t)
                if cand and self._same_as_record(q, cand):
                    return self._positive(q)
                if cand:
                    return self._negative(q, candidate=cand)
            return self._unclear(q)

        # OPEN_ENDED
        if q.identity is None:
            if t.intent in (Intent.VALUE, Intent.YES):
                return self._positive(q)
            if t.intent == Intent.NO:
                return self._negative(q)
            return self._unclear(q)
        if t.intent == Intent.NO:
            return self._negative(q)
        if t.intent != Intent.VALUE:
            return self._unclear(q)
        return self._check_identity(q, t)

    def _check_identity(self, q: Question, t: Turn) -> Step:
        kind = q.identity
        if kind == IdentityKind.ADDRESS:
            self._phase = Phase.ADDRESS
            return self._on_address(q, t)
        heard = (t.fields.get(kind.value) or t.value or "").strip()
        if not heard:
            return self._unclear(q)
        if kind == IdentityKind.NAME:
            record = self._record_name(q)
            res = match_name(record, heard, self.s.name_threshold)
            if res.verdict == NameVerdict.MATCH:
                disagree = self._unhinted_disagrees(record, t)
                if not disagree:
                    return self._positive(q)
                self._flag(f"name_cross_check:{q.key}")
                res = res.model_copy(update={"verdict": NameVerdict.SPELL, "weak": disagree})
            if res.verdict == NameVerdict.INCOMPLETE:
                return self._ask(P.ASK_FULL_NAME)  # not wrong, only partial: not a try
            self._mismatches += 1
            self._spell_target = " ".join(res.weak)
            words = record.split()
            if len(res.weak) > 1 or len(words) == 1:
                part = "full name"
            elif res.weak[0] == words[0]:
                part = "first name"
            else:
                part = "last name"
            self._spell_part = part
            self._phase = Phase.SPELL
            return self._ask(P.ASK_SPELL.format(part=part))
        record = self._record_tag(q).value
        if kind == IdentityKind.EMAIL:
            if match_email(record, heard):
                return self._positive(q)
            self._mismatches += 1
            self._spell_target = record
            self._spell_part = "email address"
            self._phase = Phase.SPELL
            return self._ask(P.ASK_SPELL.format(part="email address"))
        checks = {
            IdentityKind.PHONE: match_phone,
            IdentityKind.DOB: match_dob,
            IdentityKind.ACCOUNT_NUMBER: match_account,
        }
        if checks[kind](record, heard):
            return self._positive(q)
        label = REPEAT_LABELS[kind]
        return self._mismatch_reask(
            q,
            P.REPEAT_VALUE.format(label=label),
            heard,
            again=P.REPEAT_VALUE_SLOW.format(label=label),
        )

    def _on_spell(self, q: Question, t: Turn) -> Step:
        spelled = (
            t.fields.get("spelled") or t.fields.get(q.identity.value) or t.value or ""
        ).strip()
        if t.intent != Intent.VALUE or not spelled:
            return self._unclear(q)
        if q.identity == IdentityKind.EMAIL:
            if normalize_email(spelled) == normalize_email(self._spell_target):
                return self._positive(q)
            if self._can_edit(q):  # a different email: read it back; a new one may be updated
                self._mismatches += 1
                return self._negative(q, candidate=normalize_email(spelled), flag="email_mismatch")
            return self._spell_again(q, flag="email_mismatch")
        if self._spelled_name(q, spelled, t):
            return self._positive(q)
        return self._spell_again(q, flag="name_mismatch")

    def _spelled_name(self, q: Question, spelled: str, t: Turn) -> bool:
        """The part asked for, or the whole name if the caller spelled it all. Letters said one
        by one count as they are. The name said as a word counts only if the unhinted
        recognizer, when it heard anything, agrees: the hinted one may write the record's word."""
        targets = {letters(self._spell_target), letters(self._record_name(q))} - {""}
        if any(run in targets for run in letter_runs(spelled)):
            return True
        if letters(spelled) not in targets:
            return False
        other = (t.independent.get("name") or "").strip()
        return not other or any(r in targets for r in spelled_readings(other))

    def _unhinted_disagrees(self, record: str, t: Turn) -> list[str]:
        """Record name parts the unhinted recognizer did not hear as close. Empty when it
        agrees, or when it heard nothing or only part of the name (no evidence)."""
        other = (t.independent.get("name") or "").strip()
        if not other:
            return []
        res = match_name(record, other, self.s.name_cross_check)
        return res.weak if res.verdict == NameVerdict.SPELL else []

    def _spell_again(self, q: Question, flag: str) -> Step:
        """A wrong spelling is one more try. After the last one, the negative path."""
        self._mismatches += 1
        if self._mismatches >= self.s.identity_max_tries:
            return self._negative(q, flag=flag)
        return self._ask(P.ASK_SPELL_AGAIN.format(part=self._spell_part))

    def _on_address(self, q: Question, t: Turn) -> Step:
        if t.intent == Intent.NO:
            return self._negative(q)
        if t.intent != Intent.VALUE or not any(t.fields.get(p) for p in PARTS):
            return self._unclear(q)
        self._slots.merge(t.fields)
        self._heard_all.merge(t.fields)  # never cleared: latest value of every part heard
        record = self._record_address(q)
        check = check_address(record, self._slots.heard, self.s.address_required)
        for part in check.optional_mismatched:
            self._flag(f"address_optional_mismatch:{part}")
        if check.status == AddressStatus.MATCH:
            return self._positive(q)
        if check.partly and not self._full_asked:
            return self._ask_full_address(check)
        if check.status == AddressStatus.NEED_MORE:
            return self._ask_missing(q, check.missing)
        self._mismatches += 1
        if self._mismatches >= self.s.identity_max_tries:
            cand = self._address_candidate(q, self._heard_all.heard)
            return self._negative(q, candidate=cand, flag="address_mismatch")
        self._slots.clear(check.mismatched)
        self._last_missing = None
        words = P.list_words([P.PART_WORDS[p] for p in check.mismatched])
        again = P.ADDRESS_REPEAT if self._mismatches == 1 else P.ADDRESS_REPEAT_SLOW
        return self._ask(again.format(parts=words))

    def _ask_full_address(self, check: AddressCheck) -> Step:
        """Part of the answer fits the record: ask once, free, for the full address by its
        required parts. Parts already right are kept; this ask counts as the ask for every
        part still needed, so asking for the same parts again is one of the tries."""
        self._full_asked = True
        self._slots.clear(check.mismatched)
        needed = set(check.missing) | set(check.mismatched)
        self._last_missing = [p for p in PARTS if p in needed]
        words = P.list_words([P.PART_WORDS[p] for p in self.s.address_required])
        return self._ask(P.ADDRESS_ASK_FULL.format(parts=words))

    def _ask_missing(self, q: Question, missing: list[str]) -> Step:
        """Ask for the required parts not heard yet. The first ask for a set of parts is free;
        asking again for the same parts is one of the tries, so it cannot loop for ever."""
        words = P.list_words([P.PART_WORDS[p] for p in missing])
        if missing != self._last_missing:
            self._last_missing = list(missing)
            return self._ask(P.ADDRESS_ASK_MISSING.format(parts=words))
        self._mismatches += 1
        if self._mismatches >= self.s.identity_max_tries:
            return self._negative(q, flag="address_incomplete")
        if missing == ["zip"]:
            return self._ask(P.ADDRESS_ZIP_AGAIN)
        return self._ask(P.ADDRESS_ASK_MISSING_AGAIN.format(parts=words))

    def _on_offer(self, q: Question, t: Turn) -> Step:
        if t.intent == Intent.YES:
            self._phase = Phase.CAPTURE
            return self._ask(P.ASK_CORRECT.format(label=self._label(q)))
        if t.intent == Intent.VALUE and (cand := self._candidate_from(q, t)):
            return self._readback(q, cand)
        if t.intent == Intent.NO:
            return self._refused(q)
        return self._unclear(q)

    def _on_capture(self, q: Question, t: Turn) -> Step:
        if t.intent == Intent.VALUE and (cand := self._candidate_from(q, t)):
            return self._readback(q, cand)
        if t.intent == Intent.NO:
            return self._refused(q)
        return self._unclear(q)

    def _on_readback(self, q: Question, t: Turn) -> Step:
        if q.identity == IdentityKind.EMAIL and t.intent in (Intent.NO, Intent.VALUE):
            return self._email_not_confirmed(q, t)
        if t.intent == Intent.YES:
            self._changes = self._changes_for(q)
            if not self._changes:  # the "new" value is what we already have
                return self._positive(q)
            self._phase = Phase.PERMISSION
            return self._ask(
                P.PERMISSION.format(label=self._label(q), value=self._spoken(q, self._candidate))
            )
        if t.intent in (Intent.NO, Intent.VALUE):
            self._attempts += 1
            if self._attempts >= self.s.correction_max_attempts:
                self._flag(f"correction_attempts_exhausted:{q.key}")
                return self._refused(q)
            cand = self._candidate_from(q, t) if t.intent == Intent.VALUE else None
            if cand:
                return self._readback(q, cand)
            self._phase = Phase.CAPTURE
            return self._ask(P.ASK_CORRECT.format(label=self._label(q)))
        return self._unclear(q)

    def _email_not_confirmed(self, q: Question, t: Turn) -> Step:
        """The caller did not confirm the email read back. Spelled again: checked like any
        spelling (the record's email passes at once). A "no": spell it once more, unless the
        three tries are used up. Every spelling is a try, so this cannot loop."""
        self._phase = Phase.SPELL
        spelled = t.fields.get("spelled") or t.fields.get("email") or t.value
        if spelled and spelled.strip():  # "no, it's p r i y a ..." is a new spelling
            turn = t.model_copy(
                update={"intent": Intent.VALUE, "fields": {**t.fields, "spelled": spelled}}
            )
            return self._on_spell(q, self._pick_reading(q, turn))  # any reading of the record
        if self._mismatches >= self.s.identity_max_tries:
            self._flag(f"correction_attempts_exhausted:{q.key}")
            return self._refused(q)
        return self._ask(P.ASK_SPELL_AGAIN.format(part=self._spell_part or "email address"))

    def _on_permission(self, q: Question, t: Turn) -> Step:
        if t.intent == Intent.YES:
            field = self._field(q)
            self._phase = Phase.WAIT_EDIT
            edits = [
                EditTagRequest(
                    lead_id=q.lead_id,
                    field_id=field.field_id,
                    meta_key=loader.edit_meta_key(mk, field.label),
                    value=value,
                )
                for mk, value in self._changes.items()
            ]
            return Step(
                say=P.HOLD_EDIT,
                expect=Expect.NONE,
                question_key=q.key,
                edits=edits,
                flags=list(self._new_flags),
            )
        if t.intent == Intent.NO:
            return self._refused(q)
        return self._unclear(q)

    # ------------------------------------------------------------ outcomes
    def _negative(self, q: Question, candidate: str | None = None, flag: str | None = None) -> Step:
        """The four is_editable x continue_on_negative cases (handover 6.3)."""
        if flag:
            self._flag(f"{flag}:{q.key}")
        if not self._can_edit(q):
            return self._negative_final(q)
        if candidate:
            return self._readback(q, candidate)
        if q.continue_on_negative:
            self._phase = Phase.OFFER
            return self._ask(P.OFFER_UPDATE.format(label=self._label(q)))
        self._phase = Phase.CAPTURE
        return self._ask(P.ASK_CORRECT.format(label=self._label(q)))

    def _refused(self, q: Question) -> Step:
        return self._negative_final(q)

    def _negative_final(self, q: Question) -> Step:
        self._stage(q, positive=False)
        if q.continue_on_negative:
            return self._advance([self._ack(positive=False)])
        self.outcome = Outcome.DECLINED
        return self._done(P.HOLD_DECLINE)

    def _positive(self, q: Question, prefix: str | None = None) -> Step:
        kind = q.identity or (self._edit_kind(q) if q.editable_fields else None)
        if kind is not None:
            self._verified.add(kind)
        self._stage(q, positive=True)
        return self._advance([prefix or self._ack(positive=True)])

    def _ack(self, positive: bool) -> str:
        """Deterministic variety: rotates with the number of answers given so far."""
        if not self.s.vary_acknowledgements:
            return P.ACK
        options = P.ACKS if positive else P.NEUTRAL_ACKS
        return options[(len(self.staged) - 1) % len(options)]

    def _unclear(self, q: Question) -> Step:
        self._unclear_n += 1
        if self._unclear_n >= self.s.max_unclear:
            self._flag(f"unclear_exhausted:{q.key}")
            if self._phase in (Phase.OFFER, Phase.CAPTURE, Phase.READBACK, Phase.PERMISSION):
                return self._refused(q)
            return self._negative(q)
        prefix = P.REASK_YES_NO if self.expect == Expect.YES_NO else P.REASK_VALUE
        return self._step(P.join(prefix, self._last_say))

    def _mismatch_reask(self, q: Question, say: str, heard: str, again: str = "") -> Step:
        """`identity_max_tries` wrong answers in all; the second re-ask may be worded slower."""
        self._mismatches += 1
        if self._mismatches >= self.s.identity_max_tries:
            return self._negative(q, candidate=self._normalise(q, heard), flag="identity_mismatch")
        return self._ask(again if again and self._mismatches > 1 else say)

    # ------------------------------------------------------------ helpers
    def _reset_question(self) -> None:
        self._phase = Phase.ASK
        self._unclear_n = 0
        self._turns = 0
        self._attempts = 0
        self._mismatches = 0
        self._candidate: str | None = None
        self._cand_address: Address | None = None
        self._changes: dict[str, str] = {}
        self._spell_target = ""
        self._spell_part = ""
        self._asides = 0
        self._slots = AddressSlots()
        self._heard_all = AddressSlots()
        self._last_missing: list[str] | None = None
        self._full_asked = False
        self._asked_text = ""
        self._last_say = ""

    def _flag(self, f: str) -> None:
        self.flags.append(f)
        self._new_flags.append(f)

    def _stage(self, q: Question, positive: bool) -> None:
        self.outcomes[q.key] = "positive" if positive else "negative"
        self.staged.append(
            SaveAnswer(
                parent_lead_id=self.script.parent_lead_id,
                lead_id=q.lead_id,
                question_id=q.question_id,
                question=self._asked_text,
                answer=q.positive_ans if positive else q.negative_ans,
            )
        )

    def _advance(self, prefix: list[str]) -> Step:
        parts = [p for p in prefix if p]
        while True:
            self._i += 1
            self._reset_question()
            if self._i >= len(self.script.questions):
                self.outcome = Outcome.VERIFIED
                return self._done(P.HOLD_FINAL)
            q = self.script.questions[self._i]
            if not loader.eligible(q, self.outcomes):
                continue
            if q.qtype == QuestionType.STATEMENT:
                said = loader.render(self.script, q.spoken, q.lead_id, self.withheld_tags())
                parts.append(for_speech(said))
                continue
            text = loader.render(self.script, q.spoken, q.lead_id)
            self._asked_text = text  # saved with the answer (rendered, hint removed)
            self._last_say = for_speech(text)
            return self._step(P.join(*parts, self._last_say))

    def _ask(self, say: str) -> Step:
        self._last_say = say
        return self._step(say)

    def _step(self, say: str) -> Step:
        q = self.current_question
        return Step(
            say=say,
            expect=self.expect,
            question_key=q.key if q else None,
            flags=list(self._new_flags),
        )

    def _done(self, say: str) -> Step:
        return Step(
            say=say,
            expect=Expect.NONE,
            done=True,
            outcome=self.outcome,
            flags=list(self._new_flags),
        )

    def _readback(self, q: Question, value: str) -> Step:
        self._candidate = value
        self._phase = Phase.READBACK
        return self._ask(P.READBACK.format(value=self._spoken(q, value)))

    # -- records and editable fields
    def _record_tag(self, q: Question):
        return self.script.enrollment[q.lead_id][q.identity_tag]

    def _record_name(self, q: Question) -> str:
        """The full name as the lead shows it. The first/last fields only when it is empty: a
        lead edited in the TPV backend can keep stale ones (flagged, values never logged)."""
        tag = self._record_tag(q)
        first, last = tag.parts.get("first_name", ""), tag.parts.get("last_name", "")
        from_parts = f"{first} {last}".strip()
        if not tag.value.strip():
            return from_parts
        shown = name_tokens(tag.value)
        if from_parts and name_tokens(from_parts) != [shown[0], shown[-1]][: len(shown)]:
            flag = f"record_name_parts_differ:{q.key}"
            if flag not in self.flags:
                self._flag(flag)
        return tag.value

    def _record_address(self, q: Question) -> Address:
        tag = self._record_tag(q)
        return address_from_parts(tag.parts) if tag.parts else parse_record(tag.value)

    def _field(self, q: Question) -> EditableField | None:
        if not q.editable_fields:
            return None
        if q.identity_tag:
            fid = self._record_tag(q).field_id
            for f in q.editable_fields:
                if f.field_id == fid:
                    return f
        return q.editable_fields[0]

    def _can_edit(self, q: Question) -> bool:
        """The script marks the field editable, and the policy allows updating this kind."""
        if not q.is_editable or self._field(q) is None:
            return False
        allowed = self.s.editable_kinds
        return allowed is None or self._edit_kind(q) in allowed

    def _edit_kind(self, q: Question) -> IdentityKind | None:
        if q.identity:
            return q.identity
        field = self._field(q)
        return loader._identity_of(field.label) if field else None

    def _label(self, q: Question) -> str:
        if self._edit_kind(q) == IdentityKind.ADDRESS:
            return "address"
        field = self._field(q)
        return field.label.lower() if field else "details"

    def _normalise(self, q: Question, value: str) -> str:
        kind = self._edit_kind(q)
        if kind == IdentityKind.EMAIL:
            return normalize_email(value)
        if kind == IdentityKind.PHONE:
            return phone_digits(value)
        if kind == IdentityKind.ACCOUNT_NUMBER:
            return alnum(value).upper()
        return value.strip()

    def _address_candidate(self, q: Question, heard: Address) -> str:
        merged = self._record_address(q).model_copy()
        for part in PARTS:
            if getattr(heard, part):
                setattr(merged, part, getattr(heard, part))
        self._cand_address = merged
        return format_address(merged)

    def _candidate_from(self, q: Question, t: Turn) -> str | None:
        if not self._can_edit(q):
            return None
        kind = self._edit_kind(q)
        if kind == IdentityKind.ADDRESS:
            if not any(t.fields.get(p) for p in PARTS):
                return None
            heard = Address(**{p: t.fields.get(p) or None for p in PARTS})
            return self._address_candidate(q, heard)
        raw = (t.fields.get(kind.value) if kind else None) or t.value
        return self._normalise(q, raw) if raw and raw.strip() else None

    def _current_value(self, q: Question) -> str:
        field = self._field(q)
        return next(iter(field.metas.values()), "") if field else ""

    def _same_as_record(self, q: Question, value: str) -> bool:
        record, kind = self._current_value(q), self._edit_kind(q)
        if kind == IdentityKind.EMAIL:
            return match_email(record, value)
        if kind == IdentityKind.PHONE:
            return match_phone(record, value)
        if kind == IdentityKind.ACCOUNT_NUMBER:
            return match_account(record, value)
        return record.strip().lower() == value.strip().lower()

    def _changes_for(self, q: Question) -> dict[str, str]:
        """meta_key -> new value for the editable field, only where something changes."""
        field = self._field(q)
        changes: dict[str, str] = {}
        if self._edit_kind(q) == IdentityKind.ADDRESS and self._cand_address:
            for mk, cur in field.metas.items():
                part = meta_part(mk)
                new = getattr(self._cand_address, part) if part else None
                if new is None:
                    continue
                if part == "state":
                    new = state_like(new, cur)
                elif part == "zip":
                    new = norm_zip(new) or new
                if new != cur:
                    changes[mk] = new
            return changes
        if self._edit_kind(q) == IdentityKind.NAME and {"first_name", "last_name"} <= set(
            field.metas
        ):
            first, _, last = self._candidate.strip().partition(" ")
            new = {"first_name": first, "last_name": last.split(" ")[-1] if last else ""}
            return {k: v for k, v in new.items() if v and v != field.metas[k]}
        mk, cur = next(iter(field.metas.items()))
        return {} if self._same_as_record(q, self._candidate) else {mk: self._candidate}

    def _spoken(self, q: Question, value: str) -> str:
        kind = self._edit_kind(q)
        if kind == IdentityKind.EMAIL:
            return say_email(value)
        if kind == IdentityKind.NAME:
            return spell_out(value)
        if kind in (IdentityKind.PHONE, IdentityKind.ACCOUNT_NUMBER):
            return say_digits(value)
        return value
