"""Customer stage: CustomerEngine drives the script. Code speaks every line.

The LLM only fills tool arguments. Checked against the installed Pipecat 1.18
sources already used by the rep stage: `pipecat/flows/types.py` (NodeConfig,
ContextStrategy, FlowsFunctionSchema) and `pipecat/frames/frames.py`
(TTSSpeakFrame, EndFrame, STTUpdateSettingsFrame). Patterns copied from
`reference/pipecat_1_18_patterns.py` and `claire/runtime/rep_stage.py`.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from dataclasses import dataclass
from typing import Any

from loguru import logger
from pipecat.flows.manager import FlowManager
from pipecat.flows.types import (
    NO_RESPONSE,
    ContextStrategy,
    ContextStrategyConfig,
    FlowArgs,
    FlowsFunctionSchema,
    NodeConfig,
)
from pipecat.frames.frames import TTSSpeakFrame

from claire.config import Settings, engine_settings
from claire.domain.models import (
    Expect,
    IdentityKind,
    Intent,
    LeadScript,
    Outcome,
    QuestionType,
    Step,
    Turn,
)
from claire.matching.identity import phone_digits
from claire.script.engine import CustomerEngine
from claire.script.loader import render
from claire.script.phrases import GENERIC_GOODBYE
from claire.speech import alnum, clean_id, for_speech
from claire.store.calls import CallState, Stage
from claire.tpv.ack import TPVUncertain

YES_NO_KIND = "yesno"
HOLD_SILENCE_SECONDS = 60.0
_ACCOUNT_PATTERN = re.compile(r"^[A-Z0-9]+$")
_WORD = re.compile(r"[a-z0-9']+", re.IGNORECASE)
_NUMBER_WORD = re.compile(r"[a-z0-9]+", re.IGNORECASE)
_DIGITS = {
    "zero": "0",
    "oh": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
}
# Words that are digits only between other digits ("six two to oh one"), else words.
_MAYBE_DIGITS = {"o": "0", "to": "2", "too": "2", "for": "4"}
_TEENS = {
    "ten": "10",
    "eleven": "11",
    "twelve": "12",
    "thirteen": "13",
    "fourteen": "14",
    "fifteen": "15",
    "sixteen": "16",
    "seventeen": "17",
    "eighteen": "18",
    "nineteen": "19",
}
_TENS = {
    "twenty": "2",
    "thirty": "3",
    "forty": "4",
    "fifty": "5",
    "sixty": "6",
    "seventy": "7",
    "eighty": "8",
    "ninety": "9",
}
_REPEATS = {"double": 2, "triple": 3}
_YES = frozenset({"yes", "yeah", "yep", "correct", "that's right", "thats right", "sure", "i do"})
_NO = frozenset({"no", "nope", "not really", "i don't", "i dont"})
_IDENTITY_FIELDS = (
    "name",
    "street",
    "unit",
    "city",
    "county",
    "state",
    "zip",
    "phone",
    "email",
    "dob",
    "account_number",
    "spelled",
)
_DIGIT_FIELDS = frozenset({"phone", "account_number", "dob", "zip"})
_DIGIT_KINDS = frozenset({IdentityKind.PHONE, IdentityKind.ACCOUNT_NUMBER, IdentityKind.DOB})
_END_REASONS = frozenset({"asked_for_human", "refuses_to_continue", "wrong_person", "other"})

_SIDE = (
    "If the caller asks something, makes small talk, or asks to hear it again instead of "
    "answering, call answer_question with the closest topic (other if none fits); code answers "
    "and repeats the question. Never answer them yourself, never invent facts. "
    "hold_on only when they ask you to wait. end_call_request if they refuse to continue, ask "
    "for a person, or say this is the wrong person."
)
YES_TASK = (
    "The caller is answering a yes or no question. Do not speak. "
    "Call submit_answer with intent yes, no, or unclear. " + _SIDE
)
VALUE_TASK = (
    "The caller is stating a value. Do not speak. "
    "Call submit_identity with only the parts you heard. "
    "Digit fields are taken from the transcript by code; do not invent digits. " + _SIDE
)
SPELL_TASK = (
    "The caller is spelling. Do not speak. Call submit_identity with spelled set to the letters. "
    "Code reads the transcript for the letters. " + _SIDE
)

NodeResult = tuple[dict[str, str], Any]


def yes_no_intent(text: str) -> Intent | None:
    """A clear yes or no, and nothing else. Questions and holds are not this."""
    cleaned = " ".join(_WORD.findall(text.casefold())).replace("'", "")
    folded = " ".join(text.casefold().replace("'", "").split())
    folded = re.sub(r"[^a-z\s]", "", folded)
    folded = " ".join(folded.split())
    if folded in _YES or cleaned in _YES:
        return Intent.YES
    if folded in _NO or cleaned in _NO:
        return Intent.NO
    return None


def fast_kind(node: str, text: str) -> str:
    """Yes/no nodes skip the LLM only for a clear yes or no."""
    if node.startswith("customer_yes_") and yes_no_intent(text) is not None:
        return YES_NO_KIND
    return ""


def is_customer_node(node: str) -> bool:
    return node.startswith("customer_")


def node_for_step(fm: FlowManager, step: Step) -> NodeConfig:
    """Flows node for one engine step. Code speaks `step.say` unchanged."""
    if step.done:
        return _done_node(step.say)
    name = _node_name(step)
    expect = step.expect
    task = {Expect.VALUE: VALUE_TASK, Expect.SPELLING: SPELL_TASK}.get(expect, YES_TASK)
    patient = expect in (Expect.VALUE, Expect.SPELLING)
    guarded = _includes_statement(fm, step.say)
    pre: list[dict[str, Any]] = [
        {
            "type": "tune_capture",
            "handler": _tune,
            "patient": patient,
        },
        {
            "type": "protect_reads",
            "handler": _protect,
            "protected": guarded,
        },
        {
            "type": "remember_prompt",
            "handler": _remember_prompt,
            "text": step.say,
        },
        {
            "type": "guard_statement",
            "handler": _guard_statement,
            "text": step.say if guarded else "",
        },
    ]
    if patient:
        pre.append({"type": "arm_nova", "handler": _arm_nova, "node": name})
    else:
        pre.append({"type": "disarm_nova", "handler": _disarm_nova})
    if step.waiting:
        pre.append({"type": "arm_customer_hold", "handler": arm_customer_hold})
    else:
        pre.append({"type": "cancel_customer_hold", "handler": _cancel_hold_action})
    pre.append({"type": "tts_say", "text": step.say})
    return NodeConfig(
        name=name,
        task_messages=[{"role": "developer", "content": task}],
        functions=_tools(expect),
        pre_actions=pre,
        respond_immediately=False,
        context_strategy=ContextStrategyConfig(strategy=ContextStrategy.RESET),
    )


async def begin_customer(fm: FlowManager) -> NodeResult:
    """Start the script that validate-lead already stored. No second TPV call."""
    script = fm.state.get("script")
    if not isinstance(script, LeadScript):
        from claire.runtime.rep_stage import PREFLIGHT_LINE, _end

        return await _end(fm, PREFLIGHT_LINE, flag="script_preflight_failed")
    engine = CustomerEngine(script, engine_settings(_settings(fm)))
    fm.state["engine"] = engine
    step = engine.start()
    await _remember(fm)
    _log_step(fm, "customer start")
    return {"status": "ok"}, node_for_step(fm, step)


async def submit_answer(args: FlowArgs, fm: FlowManager) -> NodeResult:
    from claire.runtime.turn_guard import arm_silence_watchdog

    arm_silence_watchdog(fm)
    if _hold_requested(fm):
        return await hold_on({}, fm)
    repeated = _repeat_if_talked_over(fm)
    if repeated is not None:
        return repeated
    intent = _intent(args.get("intent"))
    value = _text(args.get("value")) or None
    quote = _transcript(fm) or _text(args.get("quote"))
    turn = Turn(intent=intent, value=value, quote=quote)
    return await _apply(fm, turn)


async def submit_identity(args: FlowArgs, fm: FlowManager) -> NodeResult:
    from claire.runtime.turn_guard import arm_silence_watchdog

    arm_silence_watchdog(fm)
    if _hold_requested(fm):
        return await hold_on({}, fm)
    repeated = _repeat_if_talked_over(fm)
    if repeated is not None:
        return repeated
    fields = {key: _text(args.get(key)) for key in _IDENTITY_FIELDS}
    turn = identity_turn(
        _kind(fm),
        _engine(fm).expect,
        {key: value for key, value in fields.items() if value},
        value=_text(args.get("value")) or None,
        flux=_transcript(fm),
        nova=_nova_text(fm),
        quote=_text(args.get("quote")),
    )
    return await _apply(fm, turn)


def identity_turn(
    kind: IdentityKind | None,
    expect: Expect,
    fields: dict[str, str],
    *,
    value: str | None,
    flux: str,
    nova: str,
    quote: str = "",
) -> Turn:
    """The engine's view of one identity answer: the model's structure with digits from the
    transcript, the other readings (Flux raw, Nova), and Nova's unhinted name reading."""
    if kind in _DIGIT_KINDS:
        value = None  # the model never supplies digits
    fields = primary_reading(kind, expect, fields, flux)
    return Turn(
        intent=Intent.VALUE,
        value=value,
        fields=fields,
        quote=flux or quote,
        alternates=_alternates(kind, expect, fields, flux, nova),
        independent=_independent(kind, expect, nova),
    )


async def submit_fast_yes_no(fm: FlowManager) -> NodeResult:
    """Code path for a clear yes or no. The LLM run was already dropped."""
    text = _transcript(fm)
    intent = yes_no_intent(text)
    if intent is None:
        return await repeat_fallback(fm)
    repeated = _repeat_if_talked_over(fm)
    if repeated is not None:
        return repeated
    return await _apply(fm, Turn(intent=intent, quote=text))


async def repeat_fallback(fm: FlowManager) -> NodeResult:
    """Nothing usable was understood: say so and repeat the pending question. Code speaks."""
    from claire.runtime.rep_stage import REPEAT_FALLBACK
    from claire.runtime.turn_guard import arm_silence_watchdog

    arm_silence_watchdog(fm)
    await _speak(fm, REPEAT_FALLBACK)
    pending = _pending(fm)
    if pending:
        await _speak(fm, pending)
    # NO_RESPONSE: no second LLM run, which would only end silent and repeat again.
    return {"status": "repeated"}, NO_RESPONSE


async def answer_question(args: FlowArgs, fm: FlowManager) -> NodeResult:
    """A side question or small talk: a fixed answer from the script, then the question again."""
    from claire.runtime.asides import TOPICS, answer
    from claire.runtime.turn_guard import arm_silence_watchdog

    arm_silence_watchdog(fm)
    topic = args.get("topic")
    if topic not in TOPICS:
        topic = "other"
    engine = _engine(fm)
    _log_step(fm, f"customer aside topic={topic}")
    if topic == "repeat":
        return {"status": "repeat"}, node_for_step(fm, engine.repeat())
    sentence = answer(topic, engine, opening_text=_settings(fm).opening_text)
    step = engine.aside(sentence)
    await _remember(fm)
    return {"status": "aside"}, node_for_step(fm, step)


async def recover_customer_silence(fm: FlowManager) -> None:
    """A customer reply with no tool call must not leave the caller in silence."""
    if fm.state.get("ended") or fm.state.get("closed"):
        return
    await repeat_fallback(fm)


async def hold_on(args: FlowArgs, fm: FlowManager) -> NodeResult:
    """Accepted only when the caller asked to wait. Otherwise repeat the question."""
    del args
    from claire.runtime.turn_guard import arm_silence_watchdog

    arm_silence_watchdog(fm)
    if not _hold_requested(fm):
        _log_step(fm, "customer hold rejected")
        return await repeat_fallback(fm)
    step = _engine(fm).hold()
    return {"status": "holding"}, node_for_step(fm, step)


async def end_call_request(args: FlowArgs, fm: FlowManager) -> NodeResult:
    reason = args.get("reason")
    if reason not in _END_REASONS:
        reason = "other"
    _engine(fm).abort()
    await _remember(fm)
    return await _finish(fm, GENERIC_GOODBYE, flag=f"end_call:{reason}")


async def surface_customer(fm: FlowManager, result: NodeResult) -> None:
    """Fast-path transitions are not inside a tool return, so code moves the node."""
    _status, node = result
    if node is None or node is NO_RESPONSE:
        return
    from claire.runtime.rep_stage import hang_up, move_to

    try:
        moved = await move_to(fm, node)
    except Exception as exc:
        _log(fm, "customer transition failed: {}", type(exc).__name__)
        moved = False
    if moved:
        return
    text = _node_text(node)
    if isinstance(_status, dict) and _status.get("status") == "ended":
        await hang_up(fm, text or GENERIC_GOODBYE)
        return
    if text:
        await _speak(fm, text)


async def customer_handler_failed(fm: FlowManager, exc: Exception) -> NodeResult:
    _log(fm, "customer handler failed: {}", type(exc).__name__)
    from claire.runtime.rep_stage import UNCERTAIN_LINE

    return await _finish(fm, UNCERTAIN_LINE, flag="tpv_uncertain")


async def arm_customer_hold(action: dict[str, Any], fm: FlowManager) -> None:
    del action
    await cancel_customer_hold(fm)
    fm.state["holding"] = True
    fm.state["customer_hold_task"] = asyncio.create_task(_hold_wait(fm))


async def cancel_customer_hold(fm: FlowManager) -> None:
    fm.state["holding"] = False
    task = fm.state.get("customer_hold_task")
    if task is None or task.done() or task is asyncio.current_task():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def _tools(expect: Expect) -> list[FlowsFunctionSchema]:
    """At most five: answer, (identity), side question, hold, end."""
    tools = [_answer_tool(), _question_tool(), _hold_tool(), _end_tool()]
    if expect in (Expect.VALUE, Expect.SPELLING):
        tools.insert(1, _identity_tool())
    return tools


def _answer_tool() -> FlowsFunctionSchema:
    return FlowsFunctionSchema(
        name="submit_answer",
        description="Record a yes, no, or unclear. Do not speak.",
        properties={
            "intent": {"type": "string", "enum": ["yes", "no", "unclear"]},
            "value": {"type": "string", "description": "Optional correction, not a digit field."},
            "quote": {"type": "string"},
        },
        required=["intent"],
        handler=submit_answer,
    )


def _identity_tool() -> FlowsFunctionSchema:
    properties = {key: {"type": "string"} for key in (*_IDENTITY_FIELDS, "value", "quote")}
    return FlowsFunctionSchema(
        name="submit_identity",
        description=(
            "Record the caller's stated value. Include account_number when they say one. "
            "Do not speak. Code replaces phone, account_number, zip and dob from the transcript."
        ),
        properties=properties,
        required=[],
        handler=submit_identity,
    )


def _question_tool() -> FlowsFunctionSchema:
    from claire.runtime.asides import TOPIC_HELP, TOPICS

    return FlowsFunctionSchema(
        name="answer_question",
        description=(
            "The caller asked something or made small talk instead of answering. Pick the "
            f"closest topic: {TOPIC_HELP}. Do not speak; code answers and repeats the question."
        ),
        properties={"topic": {"type": "string", "enum": list(TOPICS)}},
        required=["topic"],
        handler=answer_question,
    )


def _hold_tool() -> FlowsFunctionSchema:
    return FlowsFunctionSchema(
        name="hold_on",
        description="The caller needs a moment. Do not speak.",
        properties={},
        required=[],
        handler=hold_on,
    )


def _end_tool() -> FlowsFunctionSchema:
    return FlowsFunctionSchema(
        name="end_call_request",
        description="The caller wants to stop, speak to a person, or says this is the wrong call.",
        properties={
            "reason": {
                "type": "string",
                "enum": ["asked_for_human", "refuses_to_continue", "wrong_person", "other"],
            }
        },
        required=["reason"],
        handler=end_call_request,
    )


async def _apply(fm: FlowManager, turn: Turn) -> NodeResult:
    await cancel_customer_hold(fm)
    engine = _engine(fm)
    try:
        step = engine.handle(turn)
    except Exception as exc:
        return await customer_handler_failed(fm, exc)
    await _remember(fm)
    if step.edits:
        step = await _run_edits(fm, step)
    if step.done:
        return await _complete(fm, step)
    return {"status": "ok"}, node_for_step(fm, step)


async def _run_edits(fm: FlowManager, step: Step) -> Step:
    """Edit-tag in order; stop at the first failure. Never resent (fail closed)."""
    await _speak(fm, step.say)
    engine = _engine(fm)
    client = fm.state.get("tpv")
    ok = client is not None
    fm.state["checking"] = True
    task = asyncio.create_task(_fillers(fm))
    try:
        for request in step.edits if ok else []:
            try:
                await client.edit_tag(request)
            except TPVUncertain:
                _log_step(fm, "edit-tag not acknowledged")
                ok = False
                break
            except Exception as exc:
                _log(fm, "edit-tag failed: {}", type(exc).__name__)
                ok = False
                break
        return engine.on_edit_result(ok)
    finally:
        fm.state["checking"] = False
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _complete(fm: FlowManager, step: Step) -> NodeResult:
    """The script ended. Say the hold line, close once (finalize inside), then the closing."""
    await _speak(fm, step.say)
    return await _finish(fm, None, flag=None)


async def _finish(fm: FlowManager, text: str | None, *, flag: str | None) -> NodeResult:
    """End the call once. `text` None: the closing finalize produced, if any."""
    async with _lock(fm):
        if fm.state.get("ended"):
            return {"status": "ended"}, NO_RESPONSE
        fm.state["ended"] = True
    await cancel_customer_hold(fm)
    from claire.runtime.rep_stage import finish_call

    await finish_call(fm, flag or "customer_done")
    if text is None:
        text = _closing(fm)
    return {"status": "ended"}, _done_node(text)


def _closing(fm: FlowManager) -> str:
    """The TPV360 closing when finalize sent it; a goodbye for a finished script without
    one; nothing after an early end, whose last step already said goodbye."""
    from claire.script.finalize import FinalResult

    result = fm.state.get("final_result")
    if isinstance(result, FinalResult) and result.closing:
        return result.closing
    engine = fm.state.get("engine")
    outcome = engine.outcome if isinstance(engine, CustomerEngine) else None
    if outcome in (Outcome.VERIFIED, Outcome.DECLINED):
        return GENERIC_GOODBYE
    return ""


def _done_node(text: str) -> NodeConfig:
    return NodeConfig(
        name="end",
        task_messages=[],
        functions=[],
        pre_actions=[{"type": "end_conversation", "text": text}],
        respond_immediately=False,
    )


def primary_reading(
    kind: IdentityKind | None,
    expect: Expect,
    fields: dict[str, str],
    flux: str,
) -> dict[str, str]:
    """The model's structure, with every digit field replaced from the transcript.

    Names, emails, streets and spelled letters keep the model's clean reading (the raw
    transcript is an alternate). Phone, account number, ZIP and date of birth never come
    from the model's retype: it drops digits.
    """
    del expect
    reading = {key: value for key, value in fields.items() if key not in _DIGIT_FIELDS}
    reading.update(_digit_reading(kind, flux))
    return {key: value for key, value in reading.items() if value}


def _alternates(
    kind: IdentityKind | None,
    expect: Expect,
    primary: dict[str, str],
    flux: str,
    nova: str,
) -> list[dict[str, str]]:
    """Other readings of the same answer: the raw transcript, then Nova's."""
    readings: list[dict[str, str]] = []
    for text in (flux, nova):
        reading = _text_reading(kind, expect, text)
        if text is nova:
            reading.update(_digit_reading(kind, text))
        reading = {key: value for key, value in reading.items() if value}
        if kind is IdentityKind.ADDRESS and reading:
            # Street and ZIP from the raw text; state, city... as the model heard them.
            reading = {**primary, **reading}
        if reading and reading != primary and reading not in readings:
            readings.append(reading)
    return readings


def _independent(kind: IdentityKind | None, expect: Expect, nova: str) -> dict[str, str]:
    """Nova is never given the record's words as keyterms (Flux is), so its reading of a
    name, spoken or said as a word at the spelling, is the engine's cross-check."""
    if kind is IdentityKind.NAME and expect in (Expect.VALUE, Expect.SPELLING) and nova.strip():
        return {"name": nova.strip()}
    return {}


def _digit_reading(kind: IdentityKind | None, text: str) -> dict[str, str]:
    if not text.strip():
        return {}
    if kind is IdentityKind.PHONE:
        return {"phone": phone_digits(text)}
    if kind is IdentityKind.ACCOUNT_NUMBER:
        return {"account_number": _account(text)}
    if kind is IdentityKind.DOB:
        return {"dob": _dob(text)}
    if kind is IdentityKind.ADDRESS:
        zip_code = _zip(text)
        return {"zip": zip_code} if zip_code else {}
    return {}


def _text_reading(kind: IdentityKind | None, expect: Expect, text: str) -> dict[str, str]:
    """A raw reading for the non-digit parts. The engine keeps it only if it matches."""
    spoken = text.strip()
    if not spoken:
        return {}
    if expect is Expect.SPELLING:
        return {"spelled": spoken}
    if kind is IdentityKind.NAME:
        return {"name": spoken}
    if kind is IdentityKind.EMAIL:
        return {"email": spoken}
    if kind is IdentityKind.ADDRESS:
        return _address_from_nova(spoken)
    return {}


def _address_from_nova(text: str) -> dict[str, str]:
    zip_run = _zip_run(text)
    street = text.strip()
    if zip_run:
        street = re.sub(r"\s+", " ", text[: zip_run.start] + text[zip_run.end :]).strip(" ,.")
    out: dict[str, str] = {}
    if street:
        out["street"] = street
    if zip_run:
        out["zip"] = zip_run.digits[:5]
    return out


# Said before the number: "yeah, my account number is ...", "it's ...".
_ACCOUNT_LEAD_IN = re.compile(
    r"^\s*(?:(?:yes|yeah|sure|so|um|uh|okay|ok)[\s,.]+)*"
    r"(?:(?:(?:my|the)\s+)?account\s+(?:number|no\.?)(?:\s+is)?[\s,:]+|it'?s\s+|it\s+is\s+)?",
    re.IGNORECASE,
)


def _account(text: str) -> str:
    text = _ACCOUNT_LEAD_IN.sub("", text.replace("\u2019", "'"), count=1)
    cleaned = clean_id(text, _ACCOUNT_PATTERN)
    if cleaned:
        return cleaned
    return alnum(text).upper()


def _dob(text: str) -> str:
    """Eight digits said one by one or in groups ("oh one, fifteen, nineteen eighty") are
    MM/DD/YYYY (US callers). Other forms ("January 15, 1980") pass through to the matcher."""
    runs = _number_runs(text)
    if len(runs) == 1 and len(runs[0].digits) == 8 and len(runs[0].groups[0][0]) != 4:
        d = runs[0].digits
        return f"{d[:2]}/{d[2:4]}/{d[4:]}"
    return text.strip()


def _zip(text: str) -> str:
    run = _zip_run(text)
    return run.digits[:5] if run else ""


_Group = tuple[str, int, int]  # digits, start, end in the text


@dataclass(frozen=True)
class _Run:
    """Digits said together, and where they sit in the text."""

    groups: tuple[_Group, ...]

    @property
    def digits(self) -> str:
        return "".join(g[0] for g in self.groups)

    @property
    def start(self) -> int:
        return self.groups[0][1]

    @property
    def end(self) -> int:
        return self.groups[-1][2]


def _zip_run(text: str) -> _Run | None:
    """The last five (or nine) digits said together. A number said just before the ZIP code
    ("apartment 4, 21401") is left off: the ZIP code is the end of its run."""
    for run in reversed(_number_runs(text)):
        for k in range(len(run.groups)):
            tail = _Run(run.groups[k:])
            if len(tail.digits) in (5, 9):
                return tail
    return None


def _number_runs(text: str) -> list[_Run]:
    """Numbers the way people say them, as runs of digits. "two one four, oh one", "21 401"
    and "twenty one four oh one" are each one run "21401": punctuation between the parts does
    not split a run, any other word does."""
    words = [(m.group(0).lower(), m.start(), m.end()) for m in _NUMBER_WORD.finditer(text)]
    tokens: list[tuple[str | None, int, int, bool]] = []  # digits, start, end, maybe a word
    i = 0
    while i < len(words):
        word, start, end = words[i]
        after = words[i + 1][0] if i + 1 < len(words) else ""
        value, maybe = None, False
        if word.isdigit():
            value = word
        elif word in _DIGITS:
            value = _DIGITS[word]
        elif word in _TEENS:
            value = _TEENS[word]
        elif word in _TENS:
            value = _TENS[word] + "0"
            if _DIGITS.get(after, "0") != "0":
                value, end, i = _TENS[word] + _DIGITS[after], words[i + 1][2], i + 1
        elif word in _REPEATS and (digit := _DIGITS.get(after) or _MAYBE_DIGITS.get(after)):
            value, end, i = digit * _REPEATS[word], words[i + 1][2], i + 1
        elif word in _MAYBE_DIGITS:
            value, maybe = _MAYBE_DIGITS[word], True
        tokens.append((value, start, end, maybe))
        i += 1

    def sure(j: int) -> bool:
        return 0 <= j < len(tokens) and tokens[j][0] is not None and not tokens[j][3]

    runs: list[_Run] = []
    groups: list[_Group] = []
    for j, (value, start, end, maybe) in enumerate(tokens):
        if value is not None and (not maybe or (sure(j - 1) and sure(j + 1))):
            groups.append((value, start, end))
            continue
        if groups:
            runs.append(_Run(tuple(groups)))
            groups = []
    if groups:
        runs.append(_Run(tuple(groups)))
    return runs


def _nova_text(fm: FlowManager) -> str:
    hearing = fm.state.pop("id_hearing", None)
    if not isinstance(hearing, dict) or (hearing.get("nova_late") and not hearing.get("nova_text")):
        return ""
    text = hearing.get("nova_text")
    return text if isinstance(text, str) else ""


def _includes_statement(fm: FlowManager, say: str) -> bool:
    engine = fm.state.get("engine")
    if not isinstance(engine, CustomerEngine):
        return False
    for question in engine.script.questions:
        if question.qtype is not QuestionType.STATEMENT:
            continue
        # Rendered exactly as the engine says statements (unverified details left out).
        spoken = for_speech(
            render(engine.script, question.spoken, question.lead_id, engine.withheld_tags())
        )
        if spoken and spoken in say:
            return True
    return False


def _repeat_if_talked_over(fm: FlowManager) -> NodeResult | None:
    if not fm.state.get("guarded_say"):
        return None
    speech = fm.state.get("speech")
    take = getattr(speech, "take_overlap", None)
    if not callable(take) or not take():
        return None
    fm.state["guarded_say"] = ""
    step = _engine(fm).repeat()
    return {"status": "repeated"}, node_for_step(fm, step)


def _hold_requested(fm: FlowManager) -> bool:
    from claire.runtime.id_fast import contains_hold_phrase

    return contains_hold_phrase(_transcript(fm))


def _kind(fm: FlowManager) -> IdentityKind | None:
    question = _engine(fm).current_question
    if question is None:
        return None
    return question.identity


def _node_name(step: Step) -> str:
    kind = {
        Expect.YES_NO: "yes",
        Expect.VALUE: "value",
        Expect.SPELLING: "spell",
    }.get(step.expect, "wait")
    key = (step.question_key or "wait").replace(":", "_")
    return f"customer_{kind}_{key}"


def _intent(value: object) -> Intent:
    if value == "yes":
        return Intent.YES
    if value == "no":
        return Intent.NO
    return Intent.UNCLEAR


def _text(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    return ""


def _transcript(fm: FlowManager) -> str:
    raw = fm.state.get("last_transcript")
    return raw if isinstance(raw, str) else ""


def _pending(fm: FlowManager) -> str:
    raw = fm.state.get("pending_prompt")
    return raw if isinstance(raw, str) else ""


def _engine(fm: FlowManager) -> CustomerEngine:
    engine = fm.state.get("engine")
    if not isinstance(engine, CustomerEngine):
        raise TPVUncertain("customer engine missing")
    return engine


def _settings(fm: FlowManager) -> Settings:
    settings = fm.state.get("settings")
    if not isinstance(settings, Settings):
        raise TPVUncertain("call settings missing")
    return settings


def _tpv(fm: FlowManager) -> Any:
    client = fm.state.get("tpv")
    if client is None:
        raise TPVUncertain("tpv client missing")
    return client


def _lock(fm: FlowManager) -> asyncio.Lock:
    lock = fm.state.get("end_lock")
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        fm.state["end_lock"] = lock
    return lock


async def _remember(fm: FlowManager) -> None:
    engine = fm.state.get("engine")
    if not isinstance(engine, CustomerEngine):
        return
    from claire.runtime.rep_stage import remember

    def apply(state: CallState) -> None:
        if state.stage is not Stage.ENDED:
            state.stage = Stage.CUSTOMER
        state.staged_answers = list(engine.staged)
        state.outcome = engine.outcome
        for flag in engine.flags:
            if flag not in state.flags:
                state.flags.append(flag)

    await remember(fm, apply)


async def _speak(fm: FlowManager, text: str) -> None:
    if not text:
        return
    worker = fm.state.get("worker")
    if worker is None:
        return
    try:
        await worker.queue_frame(TTSSpeakFrame(text=text, append_to_context=False))
    except Exception as exc:
        _log(fm, "customer speak failed: {}", type(exc).__name__)


async def _fillers(fm: FlowManager) -> None:
    from claire.runtime.rep_stage import FILLER, filler_schedule

    elapsed = 0.0
    for at, text in filler_schedule(_settings(fm).filler_after_ms):
        await asyncio.sleep(at - elapsed)
        elapsed = at
        if text != FILLER:  # the hold line already said "one moment"
            await _speak(fm, text)


async def _hold_wait(fm: FlowManager) -> None:
    try:
        await asyncio.sleep(HOLD_SILENCE_SECONDS)
        if not fm.state.get("holding") or fm.state.get("ended"):
            return
        await _speak(fm, "I'm still here whenever you're ready.")
        await asyncio.sleep(_settings(fm).idle_seconds)
    except asyncio.CancelledError:
        return
    if fm.state.get("ended") or not fm.state.get("holding"):
        return
    fm.state["holding"] = False
    _engine(fm).abort()
    result = await _finish(fm, GENERIC_GOODBYE, flag="idle_timeout")
    await surface_customer(fm, result)


async def _tune(action: dict[str, Any], fm: FlowManager) -> None:
    from claire.runtime.rep_stage import enrollment_keyterms, tune_stt

    patient = bool(action.get("patient"))
    script = fm.state.get("script")
    terms = enrollment_keyterms(script) if isinstance(script, LeadScript) else []
    stored = fm.state.get("keyterms")
    if isinstance(stored, list) and stored:
        terms = list(stored)
    try:
        await tune_stt(fm, terms, patient)
    except Exception as exc:
        _log(fm, "stt tune failed: {}", type(exc).__name__)


async def _protect(action: dict[str, Any], fm: FlowManager) -> None:
    from claire.runtime.rep_stage import protect_reads

    await protect_reads(action, fm)


async def _remember_prompt(action: dict[str, Any], fm: FlowManager) -> None:
    from claire.runtime.rep_stage import remember_prompt

    await remember_prompt(action, fm)


async def _guard_statement(action: dict[str, Any], fm: FlowManager) -> None:
    text = action.get("text")
    fm.state["guarded_say"] = text if isinstance(text, str) else ""
    # An overlap from an earlier line must not repeat this one.
    take = getattr(fm.state.get("speech"), "take_overlap", None)
    if callable(take):
        take()


async def _arm_nova(action: dict[str, Any], fm: FlowManager) -> None:
    from claire.runtime.nova_id import arm_nova

    await arm_nova(action, fm)


async def _disarm_nova(action: dict[str, Any], fm: FlowManager) -> None:
    from claire.runtime.nova_id import disarm_nova

    await disarm_nova(action, fm)


async def _cancel_hold_action(action: dict[str, Any], fm: FlowManager) -> None:
    del action
    await cancel_customer_hold(fm)


def _node_text(node: object) -> str:
    actions = node.get("pre_actions", []) if isinstance(node, dict) else []
    for action in actions:
        if isinstance(action, dict) and action.get("type") in {"tts_say", "end_conversation"}:
            spoken = action.get("text")
            if isinstance(spoken, str):
                return spoken
    return ""


def _log(fm: FlowManager, message: str, *args: object) -> None:
    call_sid = fm.state.get("call_sid")
    if not isinstance(call_sid, str):
        call_sid = ""
    logger.bind(call_sid=call_sid).error(message, *args)


def _log_step(fm: FlowManager, message: str) -> None:
    call_sid = fm.state.get("call_sid")
    if not isinstance(call_sid, str):
        call_sid = ""
    logger.bind(call_sid=call_sid).info(message)
