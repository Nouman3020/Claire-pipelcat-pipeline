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
_ZIP_PATTERN = re.compile(r"\b(\d{5})(?:-\d{4})?\b")
_DIGIT_RUN = re.compile(r"(?<!\d)(?<!\d )\d(?: \d){4,}(?!\d)")
_WORD = re.compile(r"[a-z0-9']+", re.IGNORECASE)
_DIGIT_WORDS = {
    "zero": "0",
    "oh": "0",
    "o": "0",
    "one": "1",
    "two": "2",
    "to": "2",
    "too": "2",
    "three": "3",
    "four": "4",
    "for": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
}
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
_PRIVATE_TAGS = ("NAME", "EMAIL", "PHONE", "ADDRESS", "ACCOUNT", "DOB", "BIRTH", "AGENT")
_END_REASONS = frozenset({"asked_for_human", "refuses_to_continue", "wrong_person", "other"})

YES_TASK = (
    "The caller is answering yes or no. Do not speak. "
    "Call submit_answer with intent yes, no, or unclear. "
    "A side question: call clarify with question, then again with answer set to one sentence "
    "using only the returned facts. Never pricing beyond those tags, never legal or account "
    "advice, and never answer for the customer. "
    "repeat_question hears it again. hold_on means they need a moment. "
    "end_call_request if they want to stop or are the wrong person."
)
VALUE_TASK = (
    "The caller is stating a value. Do not speak. "
    "Call submit_identity with only the parts you heard. "
    "Digit fields are taken from the transcript by code; do not invent digits. "
    "A side question: call clarify with question, then again with one sentence in answer, "
    "using only returned facts. Never pricing beyond those tags, never legal or account "
    "advice, and never answer for the customer. "
    "repeat_question hears it again. end_call_request if they want to stop."
)
SPELL_TASK = (
    "The caller is spelling. Do not speak. Call submit_identity with spelled set to the letters. "
    "Code reads the transcript for the letters. "
    "A side question: call clarify, then one sentence in answer from returned facts only. "
    "Never pricing beyond those tags, never legal or account advice, never answer for them. "
    "repeat_question hears it again. end_call_request if they want to stop."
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
    fields = {key: value for key, value in fields.items() if value}
    value = _text(args.get("value")) or None
    flux = _transcript(fm)
    nova = _nova_text(fm)
    kind = _kind(fm)
    if kind in _DIGIT_KINDS:
        value = None  # the model never supplies digits
    fields = primary_reading(kind, _engine(fm).expect, fields, flux)
    alternates = _alternates(kind, _engine(fm).expect, fields, flux, nova)
    quote = flux or _text(args.get("quote"))
    turn = Turn(intent=Intent.VALUE, value=value, fields=fields, quote=quote, alternates=alternates)
    return await _apply(fm, turn)


async def submit_fast_yes_no(fm: FlowManager) -> NodeResult:
    """Code path for a clear yes or no. The LLM run was already dropped."""
    text = _transcript(fm)
    intent = yes_no_intent(text)
    if intent is None:
        return await clarify({}, fm)
    repeated = _repeat_if_talked_over(fm)
    if repeated is not None:
        return repeated
    return await _apply(fm, Turn(intent=intent, quote=text))


async def clarify(args: FlowArgs, fm: FlowManager) -> NodeResult:
    """One sentence from fixed facts, then the current prompt, both spoken by code."""
    from claire.runtime.rep_stage import REPEAT_FALLBACK
    from claire.runtime.turn_guard import arm_silence_watchdog

    arm_silence_watchdog(fm)
    answer = _text(args.get("answer"))
    question = _text(args.get("question"))
    if not answer:
        if not question:
            await _speak(fm, REPEAT_FALLBACK)
            pending = _pending(fm)
            if pending:
                await _speak(fm, pending)
            # NO_RESPONSE: no second LLM run, which would only end silent and repeat again.
            return {"status": "repeated"}, NO_RESPONSE
        return _clarify_payload(fm), None
    engine = _engine(fm)
    step = engine.aside(answer)
    await _remember(fm)
    return {"status": "aside"}, node_for_step(fm, step)


async def recover_customer_silence(fm: FlowManager) -> None:
    """A customer reply with no tool call must not leave the caller in silence."""
    if fm.state.get("ended") or fm.state.get("closed"):
        return
    await clarify({}, fm)


async def repeat_question(args: FlowArgs, fm: FlowManager) -> NodeResult:
    del args
    from claire.runtime.turn_guard import arm_silence_watchdog

    arm_silence_watchdog(fm)
    engine = _engine(fm)
    return {"status": "repeat"}, node_for_step(fm, engine.repeat())


async def hold_on(args: FlowArgs, fm: FlowManager) -> NodeResult:
    """Accepted only when the caller asked to wait. Otherwise repeat the question."""
    del args
    from claire.runtime.turn_guard import arm_silence_watchdog

    arm_silence_watchdog(fm)
    if not _hold_requested(fm):
        _log_step(fm, "customer hold rejected")
        return await clarify({}, fm)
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


def clarify_facts(script: LeadScript) -> dict[str, str]:
    """Who, why, what TPV360 is, plus non-identity script tags. No advice."""
    facts = {
        "who": "Claire is an independent verification agent.",
        "why": "This call confirms the enrollment the customer agreed to.",
        "tpv": "TPV360 is the verification company conducting this call.",
    }
    for key, value in _plan_tags(script).items():
        facts[key] = value
    return facts


def _tools(expect: Expect) -> list[FlowsFunctionSchema]:
    tools = [_answer_tool(), _clarify_tool(), _repeat_tool(), _end_tool()]
    if expect in (Expect.VALUE, Expect.SPELLING):
        tools.insert(1, _identity_tool())
    else:
        tools.insert(3, _hold_tool())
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


def _clarify_tool() -> FlowsFunctionSchema:
    return FlowsFunctionSchema(
        name="clarify",
        description=(
            "Side question. First call with question. Then call again with answer set to "
            "ONE sentence from the returned facts only. Do not speak. Code repeats the prompt."
        ),
        properties={"question": {"type": "string"}, "answer": {"type": "string"}},
        required=[],
        handler=clarify,
    )


def _repeat_tool() -> FlowsFunctionSchema:
    return FlowsFunctionSchema(
        name="repeat_question",
        description="The caller asked to hear the question again. Do not speak.",
        properties={},
        required=[],
        handler=repeat_question,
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
        if reading and reading != primary and reading not in readings:
            readings.append(reading)
    return readings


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
    zip_code = _zip(text)
    street = text.strip()
    if zip_code:
        street = _ZIP_PATTERN.sub("", _spoken_digits(text)).strip(" ,")
    out: dict[str, str] = {}
    if street:
        out["street"] = street
    if zip_code:
        out["zip"] = zip_code
    return out


def _account(text: str) -> str:
    cleaned = clean_id(text, _ACCOUNT_PATTERN)
    if cleaned:
        return cleaned
    return alnum(text).upper()


def _dob(text: str) -> str:
    """Eight digits said one by one are MM DD YYYY (US callers); other forms pass through."""
    spoken = _spoken_digits(text).strip()
    if re.fullmatch(r"\d{8}", spoken):
        return f"{spoken[:2]}/{spoken[2:4]}/{spoken[4:]}"
    return spoken or text.strip()


def _zip(text: str) -> str:
    match = _ZIP_PATTERN.search(_spoken_digits(text))
    return match.group(1) if match else ""


def _spoken_digits(text: str) -> str:
    parts: list[str] = []
    for token in re.split(r"(\s+)", text.lower()):
        if token.strip() in _DIGIT_WORDS:
            parts.append(_DIGIT_WORDS[token.strip()])
        else:
            parts.append(token)
    # "6 2 7 0 1" (digits said one by one) is one number. Shorter runs stay apart.
    return _DIGIT_RUN.sub(lambda m: m.group(0).replace(" ", ""), "".join(parts))


def _nova_text(fm: FlowManager) -> str:
    hearing = fm.state.pop("id_hearing", None)
    if not isinstance(hearing, dict) or (hearing.get("nova_late") and not hearing.get("nova_text")):
        return ""
    text = hearing.get("nova_text")
    return text if isinstance(text, str) else ""


def _clarify_payload(fm: FlowManager) -> dict[str, Any]:
    script = _engine(fm).script
    facts = clarify_facts(script)
    return {
        "status": "clarify",
        "instruction": (
            "Reply by calling clarify again with answer set to ONE short sentence "
            "using only these facts. Do not speak. Code will repeat the question."
        ),
        "facts": facts,
        "question": _current_question(fm),
        "tags": _plan_tags(script),
    }


def _plan_tags(script: LeadScript) -> dict[str, str]:
    tags: dict[str, str] = {}
    for lead_tags in script.tags.values():
        for key, value in lead_tags.items():
            if any(word in key.upper() for word in _PRIVATE_TAGS):
                continue
            text = "" if value is None else str(value).strip()
            if text:
                tags[key] = text
    return tags


def _current_question(fm: FlowManager) -> str:
    engine = _engine(fm)
    question = engine.current_question
    if question is None:
        return ""
    return for_speech(render(engine.script, question.spoken, question.lead_id))


def _includes_statement(fm: FlowManager, say: str) -> bool:
    engine = fm.state.get("engine")
    if not isinstance(engine, CustomerEngine):
        return False
    for question in engine.script.questions:
        if question.qtype is not QuestionType.STATEMENT:
            continue
        spoken = for_speech(render(engine.script, question.spoken, question.lead_id))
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
