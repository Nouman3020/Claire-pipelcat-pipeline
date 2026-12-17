"""Sales rep stage: Client ID, Agent ID, Lead Reference, then handover.

Code speaks every question (`tts_say`). The LLM must not speak in a capture
node; it only calls a tool. TPV360 is the check. There is no read-back.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Awaitable, Callable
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
from pipecat.frames.frames import EndFrame, STTUpdateSettingsFrame, TTSSpeakFrame
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService

from claire.config import Settings
from claire.domain.models import LeadScript, Outcome
from claire.observability import log_rep_id_diagnostics
from claire.runtime.close import close_from_flow
from claire.runtime.id_candidates import (
    IdAttempt,
    LeadBuffer,
    build_candidates,
    continuation_piece,
    lead_needs_hold,
    ordered_attempts,
    retry_candidates,
)
from claire.runtime.id_fast import contains_hold_phrase, should_take_fast_path
from claire.runtime.ids import (
    MAX_ID_LENGTH,
    MIN_ID_LENGTH,
    align_word_confidence,
    normalize_spoken_id,
)
from claire.runtime.node_ref import current_node
from claire.runtime.nova_id import arm_nova, disarm_nova
from claire.runtime.pipeline import PATIENT_EOT
from claire.runtime.turn_clock import diagnostic_timings, mark_tpv_end, mark_tpv_start
from claire.script.loader import ScriptPreflightError, load_lead
from claire.script.phrases import GENERIC_GOODBYE
from claire.speech import ID_PATTERN
from claire.store.calls import CallState, Stage
from claire.tpv.ack import TPVUncertain

# Spoken lines from docs/FLOW.md. Tests import these.
ASK_CLIENT = "May I have the Client ID, please?"
ASK_AGENT = "And the Agent ID?"
ASK_LEAD = "And the Lead Reference number?"
ACKS = ("Got it.", "Perfect, thanks.", "Great.", "Thank you.")
HANDOVER_LINE = "Perfect, that's all set. Please hand the phone to the customer. I'll wait."
HANDOVER_STILL = "I'm still here whenever the customer is ready."
HOLD_LINE = "Sure, take your time."
HOLD_STILL = "I'm still here whenever you're ready."
HOLD_SILENCE_SECONDS = 60.0
NOT_FOUND = "Sorry, I couldn't find that {field}. Could you say it again, a little slower?"
LEAD_GROUPS = (
    "Sorry, I couldn't find that Lead Reference. Could you say it again in small groups, "
    "like one-zero-one, then double-zero?"
)
AGENT_SPELL = (
    "Sorry, I couldn't find that Agent ID. Could you spell any letters using words, "
    "like B as in Bravo, T as in Tango?"
)
_AMBIGUOUS_DIGITS = frozenset("80125")
# The "B as in Bravo" hint only once the Agent ID has been missed this many times (any kind).
AGENT_SPELL_AFTER = 2
GO_ON = "Go on."
LEAD_HOLD_S = 1.5
LEAD_CONTINUATION_S = 1.2
LEAD_RETRY_JOIN_S = 4.0
_ID_NODES = frozenset({"opening", "client_id", "agent_id", "lead_reference"})
_KIND_NODE = {"client": "client_id", "agent": "agent_id", "lead": "lead_reference"}
NOT_HEARD = "Sorry, I didn't catch that {field}. Could you repeat it?"
NOT_CAUGHT = "Sorry, could you say the {field} again?"
REPEAT_FALLBACK = "Sorry, let me repeat that."
TOO_SHORT = "Sorry, I didn't get the full {field}. Could you say it again slowly?"
UNCERTAIN_LINE = "I'm having trouble reaching the verification system. Please call back shortly."
PREFLIGHT_LINE = "I'm unable to load this enrollment. Please contact support."
UNABLE_LINE = "We're unable to take this call right now. Please try again shortly."
FILLER = "One moment."
STILL_CHECKING = "Still checking, thank you for waiting."
STILL_AFTER_S = 4.0
FORMAT_MISS_CAP = 3

FIELD_CLIENT = "Client ID"
FIELD_AGENT = "Agent ID"
FIELD_LEAD = "Lead Reference"

_CLIENT_PATTERN = re.compile(r"^\d{1,12}$")
_END_REASONS = frozenset({"asked_for_human", "refuses_to_continue", "wrong_person", "other"})
_STREET_KEYS = ("address_1", "street")
_CITY_KEY = "city"

ROLE = (
    "You are Claire, a verification agent on a phone call. Be brief. "
    "In an ID capture turn, do not speak. Call exactly one tool. Never decide the next step."
)
_STOP = "If they ask to stop or to speak to a person, call end_call_request."
CLIENT_TASK = (
    "The caller may be giving a Client ID, or asking a side question. Do not speak. "
    "Call clarify, hold_on, or end_call_request. Never invent digits. " + _STOP
)
AGENT_TASK = (
    "The caller may be giving an Agent ID, or asking a side question. Do not speak. "
    "Call clarify, hold_on, or end_call_request. Never invent digits. " + _STOP
)
LEAD_TASK = (
    "The caller may be giving a Lead Reference, or asking a side question. Do not speak. "
    "Call clarify, hold_on, or end_call_request. Never invent digits. " + _STOP
)
HANDOVER_TASK = (
    "The phone is being handed to the customer. Do not speak. "
    "When a new person speaks, call customer_ready. " + _STOP
)
# Gemini function-calling mode ANY is not a per-node GoogleLLMService API.
# `tool_config` is stored on the service in `__init__` and applied to every
# `generate_content` (`pipecat/services/google/llm.py`). Capture silence is
# handled by code submitting the stored transcript instead.

NodeResult = tuple[dict[str, str], Any]


def opening_line(settings: Settings) -> str:
    return f"{settings.opening_text.rstrip()} {ASK_CLIENT}"


def acknowledged(fm: FlowManager, question: str) -> str:
    """Next fixed acknowledgement, in order, then the unchanged question."""
    turn = int(fm.state.get("ack_turn") or 0)
    fm.state["ack_turn"] = turn + 1
    return f"{ACKS[turn % len(ACKS)]} {question}"


def clarify_facts(settings: Settings) -> dict[str, str]:
    """Fixed facts only. Recording is included only when the opening already says so."""
    facts = {
        "who": "Claire is an independent verification agent.",
        "why_ids": (
            "The Client ID, Agent ID, and Lead Reference are needed to find the enrollment."
        ),
    }
    if "recorded" in settings.opening_text.casefold():
        facts["recording"] = "This call is recorded for quality and verification purposes."
    return facts


def filler_schedule(filler_after_ms: int) -> list[tuple[float, str]]:
    """When to speak each holding line, measured from the start of the TPV call."""
    first = max(filler_after_ms, 0) / 1000
    marks = [(first, FILLER), (STILL_AFTER_S, STILL_CHECKING)]
    marks.sort(key=lambda item: item[0])
    return marks


def enrollment_keyterms(script: LeadScript) -> list[str]:
    """Names, street, city and email from the enrollment. Nothing else, and never logged."""
    terms: list[str] = []
    seen: set[str] = set()
    for tags in script.enrollment.values():
        # Full names as shown. A first/last field that is not in any of them is stale (a lead
        # edited in the TPV backend) and must not bias the recognizer.
        full_words = {
            word.casefold()
            for tag, item in tags.items()
            if _term_kind(tag, item.label) == "name"
            and {"first_name", "last_name"} & set(item.parts)
            for word in item.value.split()
        }
        for tag, item in tags.items():
            kind = _term_kind(tag, item.label)
            if kind == "name":
                if "->" not in tag or _in_full_names(item.value, full_words):
                    _add_term(terms, seen, item.value)
                for part in item.parts.values():
                    if _in_full_names(part, full_words):
                        _add_term(terms, seen, part)
            elif kind == "email":
                _add_term(terms, seen, item.value)
            elif kind == "address":
                for key, part in item.parts.items():
                    low = key.lower()
                    if any(token in low for token in _STREET_KEYS) or _CITY_KEY in low:
                        _add_term(terms, seen, part)
    return terms


def opening_node(settings: Settings) -> NodeConfig:
    return _capture_node(
        "opening",
        opening_line(settings),
        CLIENT_TASK,
        _client_tool(),
        repeat=ASK_CLIENT,
        opening=True,
    )


async def submit_client_id(args: FlowArgs, fm: FlowManager) -> NodeResult:
    await cancel_hold(fm)
    try:
        return await _submit_client_id(args, fm)
    except Exception as exc:
        return await _handler_failed(fm, exc)


async def submit_agent_id(args: FlowArgs, fm: FlowManager) -> NodeResult:
    await cancel_hold(fm)
    try:
        return await _submit_agent_id(args, fm)
    except Exception as exc:
        return await _handler_failed(fm, exc)


async def submit_lead_reference(args: FlowArgs, fm: FlowManager) -> NodeResult:
    await cancel_hold(fm)
    try:
        return await _submit_lead_reference(args, fm)
    except Exception as exc:
        return await _handler_failed(fm, exc)


_ID_RECOVER = {
    "opening": ("client", submit_client_id),
    "client_id": ("client", submit_client_id),
    "agent_id": ("agent", submit_agent_id),
    "lead_reference": ("lead", submit_lead_reference),
}


async def recover_capture_silence(fm: FlowManager, node: str) -> None:
    """An ID-node reply with no tool call must not leave the caller in silence.

    Code submits the stored transcript itself. Handover is not an ID field.
    """
    from claire.runtime.turn_guard import arm_silence_watchdog

    arm_silence_watchdog(fm)
    found = _ID_RECOVER.get(current_node(fm) or node)
    if found is None or fm.state.get("ended") or fm.state.get("closed"):
        return
    _, handler = found
    spoken = fm.state.get("last_transcript")
    text = spoken if isinstance(spoken, str) else ""
    if not should_take_fast_path(text):
        try:
            result = await _format_problem(fm, found[0], "empty")
        except Exception as exc:
            _log(fm, "capture recover failed: {}", type(exc).__name__)
            return
        await _surface_node(fm, result)
        return
    try:
        _result, next_node = await handler({}, fm)
    except Exception as exc:
        _log(fm, "capture recover failed: {}", type(exc).__name__)
        return
    if next_node is None or next_node is NO_RESPONSE:
        return
    try:
        if await move_to(fm, next_node):
            return
    except Exception as exc:
        _log(fm, "capture recover transition failed: {}", type(exc).__name__)
    text = ""
    actions = next_node.get("pre_actions", []) if isinstance(next_node, dict) else []
    for action in actions:
        if isinstance(action, dict) and action.get("type") in {"tts_say", "end_conversation"}:
            spoken = action.get("text")
            if isinstance(spoken, str):
                text = spoken
                break
    if text:
        await _speak(fm, text)


async def customer_ready(args: FlowArgs, fm: FlowManager) -> NodeResult:
    """Customer is on the line. The engine speaks the script from here."""
    del args
    fm.state["customer_ready"] = True
    await cancel_handover(fm)
    await cancel_hold(fm)
    from claire.runtime.customer_stage import begin_customer

    return await begin_customer(fm)


async def clarify(args: FlowArgs, fm: FlowManager) -> NodeResult:
    """Speak one fixed fact, then repeat the pending question. The model does not speak.

    Empty arguments still speak. Silence is not an answer.
    """
    from claire.runtime.turn_guard import arm_silence_watchdog

    arm_silence_watchdog(fm)
    question = args.get("question") if isinstance(args, dict) else None
    pending = node_question(fm)
    if not isinstance(question, str) or not question.strip():
        await _speak(fm, REPEAT_FALLBACK)
        if pending:
            await _speak(fm, pending)
        # NO_RESPONSE: code already spoke. Another LLM run would only end silent and
        # trigger the repeat a second time.
        return {"status": "repeated"}, NO_RESPONSE
    facts = clarify_facts(_settings(fm))
    await _speak(fm, facts["why_ids"])
    if pending:
        await _speak(fm, pending)
    return {"facts": facts}, NO_RESPONSE


async def hold_on(args: FlowArgs, fm: FlowManager) -> NodeResult:
    """Give the caller time. One nudge after 60s of silence, then goodbye.

    A hold is accepted only when the caller actually asked to wait. Otherwise
    the turn is ID input, or the pending question is repeated.
    """
    del args
    from claire.runtime.turn_guard import arm_silence_watchdog

    arm_silence_watchdog(fm)
    transcript = fm.state.get("last_transcript")
    text = transcript if isinstance(transcript, str) else ""
    if not contains_hold_phrase(text):
        return await _hold_rejected(fm, text)
    await cancel_hold(fm)
    await cancel_handover(fm)
    fm.state["holding"] = True
    await _speak(fm, HOLD_LINE)
    fm.state["hold_task"] = asyncio.create_task(_hold_wait(fm))
    return {"status": "holding"}, NO_RESPONSE


async def end_call_request(args: FlowArgs, fm: FlowManager) -> NodeResult:
    reason = args.get("reason")
    if reason not in _END_REASONS:
        reason = "other"
    return await _end(fm, GENERIC_GOODBYE, flag=f"end_call:{reason}")


async def tune_stt(fm: FlowManager, keyterms: list[str], patient: bool) -> None:
    """Mid-call Flux update. Matches reference/pipecat_1_18_patterns.py tune_stt."""
    terms = ["Claire"]
    for term in keyterms:
        if term and term.casefold() != "claire" and term not in terms:
            terms.append(term)
    frame = STTUpdateSettingsFrame(
        delta=DeepgramFluxSTTService.Settings(
            keyterm=terms[:40],
            eot_threshold=PATIENT_EOT if patient else 0.7,
        )
    )
    worker = fm.state.get("worker")
    if worker is None:
        return
    await worker.queue_frame(frame)


async def tune_capture(action: dict[str, Any], fm: FlowManager) -> None:
    patient = bool(action.get("patient", True))
    raw = action.get("keyterms")
    terms = list(raw) if isinstance(raw, list) else list(fm.state.get("keyterms") or [])
    try:
        await tune_stt(fm, terms, patient)
    except Exception as exc:
        _log(fm, "stt tune failed: {}", type(exc).__name__)


async def protect_reads(action: dict[str, Any], fm: FlowManager) -> None:
    mute = fm.state.get("mute")
    if mute is None:
        return
    protected = bool(action.get("protected"))
    mute.protected = protected
    mute.clear_after_speech = protected


async def arm_handover(action: dict[str, Any], fm: FlowManager) -> None:
    del action
    await cancel_handover(fm)
    fm.state["handover_wait"] = True
    fm.state["handover_task"] = asyncio.create_task(_handover_wait(fm))


async def cancel_handover(fm: FlowManager) -> None:
    fm.state["handover_wait"] = False
    task = fm.state.get("handover_task")
    if task is None or task.done() or task is asyncio.current_task():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def cancel_hold(fm: FlowManager) -> None:
    fm.state["holding"] = False
    task = fm.state.get("hold_task")
    if task is None or task.done() or task is asyncio.current_task():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def remember(fm: FlowManager, fn: Callable[[CallState], None]) -> None:
    """Best-effort Redis update. A store error must not change what Claire says."""
    calls = fm.state.get("calls")
    call_sid = fm.state.get("call_sid")
    if calls is None or not isinstance(call_sid, str):
        return
    try:
        await calls.update(call_sid, fn)
    except Exception as exc:
        _log(fm, "call record update failed: {}", type(exc).__name__)


async def finish_call(fm: FlowManager, flag: str) -> None:
    await close_from_flow(fm, flag=flag)


async def hang_up(fm: FlowManager, goodbye: str) -> None:
    worker = fm.state.get("worker")
    if worker is None:
        return
    await worker.queue_frames(
        [TTSSpeakFrame(text=goodbye, append_to_context=False), EndFrame(reason="rep-end")]
    )


async def _submit_client_id(args: FlowArgs, fm: FlowManager) -> NodeResult:
    judged = await _judge(fm, args, "client_id", "client")
    if not isinstance(judged, str):
        return judged
    client_id = int(judged)
    fm.state["client_id"] = client_id

    def apply(state: CallState) -> None:
        state.client_id = client_id
        state.stage = Stage.REP_AGENT
        state.attempts.update(dict(fm.state.get("attempts") or {}))

    await remember(fm, apply)
    return {"status": "ok"}, _agent_node(acknowledged(fm, ASK_AGENT))


async def _submit_agent_id(args: FlowArgs, fm: FlowManager) -> NodeResult:
    client_id = fm.state.get("client_id")
    if not isinstance(client_id, int):
        return await _end(fm, UNCERTAIN_LINE, flag="rep_state_missing")
    judged = await _judge(fm, args, "agent_id", "agent")
    if not isinstance(judged, str):
        return judged
    cleaned = judged
    fm.state["agent_id"] = cleaned

    def apply(state: CallState) -> None:
        state.agent_id = cleaned
        state.stage = Stage.REP_LEAD
        state.attempts.update(dict(fm.state.get("attempts") or {}))

    await remember(fm, apply)
    return {"status": "ok"}, _lead_node(acknowledged(fm, ASK_LEAD))


async def _submit_lead_reference(args: FlowArgs, fm: FlowManager) -> NodeResult:
    client_id = fm.state.get("client_id")
    agent_id = fm.state.get("agent_id")
    if not isinstance(client_id, int) or not isinstance(agent_id, str):
        return await _end(fm, UNCERTAIN_LINE, flag="rep_state_missing")
    judged = await _judge(fm, args, "lead_reference", "lead")
    if not isinstance(judged, str):
        return judged
    return await _accept_lead(fm, judged)


async def _accept_lead(fm: FlowManager, cleaned: str) -> NodeResult:
    payload = fm.state.get("lead_payload")
    if not isinstance(payload, dict):
        return await _end(fm, UNCERTAIN_LINE, flag="tpv_uncertain")
    try:
        script = load_lead(payload)
    except ScriptPreflightError:
        return await _end(fm, PREFLIGHT_LINE, flag="script_preflight_failed")
    except Exception as exc:
        _log(fm, "script preflight failed: {}", type(exc).__name__)
        return await _end(fm, PREFLIGHT_LINE, flag="script_preflight_failed")
    terms = enrollment_keyterms(script)
    fm.state["script"] = script
    fm.state["keyterms"] = terms
    fm.state["lead_reference"] = cleaned
    fm.state.pop("lead_rejected", None)
    fm.state.pop("lead_rejected_at", None)
    try:
        await tune_stt(fm, terms, patient=False)
    except Exception as exc:
        _log(fm, "stt tune failed: {}", type(exc).__name__)

    def apply(state: CallState) -> None:
        state.lead_reference = cleaned
        state.stage = Stage.HANDOVER
        state.attempts.update(dict(fm.state.get("attempts") or {}))

    await remember(fm, apply)
    return {"status": "ok"}, _handover_node()


async def _judge(fm: FlowManager, args: FlowArgs, key: str, kind: str) -> str | NodeResult:
    """Try at most three candidates. One attempt per caller turn, not per candidate."""
    hearing = _consume_hearing(fm, kind)
    if kind == "lead" and _settings(fm).lead_reference_length is None:
        return await _begin_unknown_lead(fm, args, key, hearing)
    piece = _piece(fm, args, key, kind, hearing)
    if kind == "lead":
        held = _absorb_lead(fm, piece, hearing)
        if isinstance(held, tuple):
            _log_ids(fm, kind, hearing, candidates=[piece] if piece else [])
            return held
        if held is not None:
            values = held
        else:
            values = _candidate_values(fm, args, key, kind, hearing)
        values = retry_candidates(values, _rejected_if_recent(fm, time.monotonic()))
    else:
        values = _candidate_values(fm, args, key, kind, hearing)
    return await _validate_candidates(fm, kind, key, hearing, values)


def _consume_hearing(fm: FlowManager, kind: str) -> dict[str, Any] | None:
    raw = fm.state.get("id_hearing")
    if not isinstance(raw, dict) or raw.get("kind") != kind:
        return None
    fm.state.pop("id_hearing", None)
    return raw


def _candidate_values(
    fm: FlowManager,
    args: FlowArgs,
    key: str,
    kind: str,
    hearing: dict[str, Any] | None,
) -> list[str]:
    if hearing is None:
        value = _transcript_or_argument(fm, args, key, kind)
        return [value] if value else []
    return [
        item.value
        for item in build_candidates(
            kind=kind,
            nova_text=str(hearing.get("nova_text") or ""),
            nova_confidence=float(hearing.get("nova_confidence") or 0),
            flux_text=str(hearing.get("flux_text") or ""),
            flux_confidence=float(hearing.get("flux_confidence") or 0),
            nova_late=bool(hearing.get("nova_late")),
        )
    ]


async def _validate_candidates(
    fm: FlowManager,
    kind: str,
    key: str,
    hearing: dict[str, Any] | None,
    values: list[str],
) -> str | NodeResult:
    if not values:
        _log_ids(fm, kind, hearing, candidates=[])
        return await _format_problem(fm, kind, "empty")
    attempts = _attempts(fm, kind, hearing, values)
    if not attempts:
        problem = _id_problem(values[0], kind) or "bad"
        _log_ids(fm, kind, hearing, candidates=values)
        if problem == "bad" and all(value in _rejected(fm) for value in values if value):
            return await _reject(
                fm, key, _FIELD[kind], _again(kind), _reject_line(fm, kind, values[0])
            )
        return await _format_problem(fm, kind, problem)
    results = await _check_attempts(fm, kind, attempts)
    winner, reason = _choose(attempts, results)
    _remember_invalid(fm, attempts, results, winner)
    accepted = attempts[winner].value if winner is not None else None
    variant = attempts[winner].variant if winner is not None else "none"
    _log_ids(
        fm,
        kind,
        hearing,
        candidates=[item.value for item in attempts],
        accepted=accepted,
        variant=variant,
    )
    if winner is not None:
        payload = results[winner]
        if kind == "lead" and isinstance(payload, dict):
            fm.state["lead_payload"] = payload
        _log_variant(fm, variant)
        _cancel_lead_hold(fm)
        return accepted or ""
    if reason == "uncertain":
        return await _end(fm, UNCERTAIN_LINE, flag="tpv_uncertain")
    if kind == "lead":
        bases = [item.value for item in attempts if item.variant == "none"]
        _remember_lead_rejection(fm, bases or [item.value for item in attempts])
    heard = next((item.value for item in attempts if item.variant == "none"), attempts[0].value)
    return await _reject(fm, key, _FIELD[kind], _again(kind), _reject_line(fm, kind, heard))


def _attempts(
    fm: FlowManager,
    kind: str,
    hearing: dict[str, Any] | None,
    values: list[str],
) -> list[IdAttempt]:
    flux = ""
    nova = ""
    flux_scores: list[float] = []
    nova_scores: list[float] = []
    if hearing is not None:
        flux = normalize_spoken_id(str(hearing.get("flux_text") or ""), kind)
        nova = normalize_spoken_id(str(hearing.get("nova_text") or ""), kind)
        flux_scores = _hearing_scores(hearing, "flux", flux, kind)
        nova_scores = _hearing_scores(hearing, "nova", nova, kind)
    return ordered_attempts(
        kind,
        values,
        flux=flux,
        nova=nova,
        flux_confidence=flux_scores,
        nova_confidence=nova_scores,
        rejected=_rejected(fm),
        keep=lambda value: _id_problem(value, kind) is None,
    )


def _hearing_scores(
    hearing: dict[str, Any],
    side: str,
    normalized: str,
    kind: str,
) -> list[float]:
    rows = hearing.get(f"{side}_words")
    if isinstance(rows, list) and rows:
        pairs: list[tuple[str, float]] = []
        for row in rows:
            if isinstance(row, dict):
                pairs.append((str(row.get("word") or ""), float(row.get("confidence") or 1)))
            elif isinstance(row, (list, tuple)) and len(row) >= 2:
                pairs.append((str(row[0]), float(row[1])))
        if pairs:
            produced, scores = align_word_confidence(pairs, kind)
            if produced == normalized:
                return scores
    flat = hearing.get(f"{side}_word_confidence")
    if (
        isinstance(flat, list)
        and len(flat) == len(normalized)
        and all(isinstance(item, (int, float)) for item in flat)
    ):
        return [float(item) for item in flat]
    return []


def _rejected(fm: FlowManager) -> set[str]:
    current = fm.state.get("rejected_ids")
    if isinstance(current, set):
        return current
    stored: set[str] = set(current) if isinstance(current, list) else set()
    fm.state["rejected_ids"] = stored
    return stored


async def _check_attempts(
    fm: FlowManager,
    kind: str,
    attempts: list[IdAttempt],
) -> list[Any]:
    async def one(value: str) -> Any:
        try:
            return await _validate(fm, kind, value)
        except TPVUncertain as exc:
            return exc

    mark_tpv_start(fm)
    try:
        found = await _with_filler(fm, asyncio.gather(*(one(item.value) for item in attempts)))
    finally:
        mark_tpv_end(fm)
    return list(found)


def _choose(attempts: list[IdAttempt], results: list[Any]) -> tuple[int | None, str]:
    """Highest-ranked valid wins. Uncertain with no higher valid fails closed."""
    winner: int | None = None
    blocked = False
    for index, result in enumerate(results):
        if isinstance(result, BaseException) and not isinstance(result, TPVUncertain):
            raise result
        if isinstance(result, TPVUncertain):
            if winner is None:
                blocked = True
            continue
        if blocked:
            return None, "uncertain"
        if winner is None and _is_valid(result):
            winner = index
    if blocked and winner is None:
        return None, "uncertain"
    if winner is None:
        return None, "invalid"
    return winner, "ok"


def _remember_invalid(
    fm: FlowManager,
    attempts: list[IdAttempt],
    results: list[Any],
    winner: int | None,
) -> None:
    rejected = _rejected(fm)
    for index, (attempt, result) in enumerate(zip(attempts, results, strict=True)):
        if index == winner or isinstance(result, BaseException):
            continue
        if not _is_valid(result):
            rejected.add(attempt.value)


def _reject_line(fm: FlowManager, kind: str, heard: str) -> str:
    if kind == "lead":
        return LEAD_GROUPS
    if (
        kind == "agent"
        and _agent_misses(fm) + 1 >= AGENT_SPELL_AFTER
        and (
            any(char.isalpha() for char in heard)
            or any(char in _AMBIGUOUS_DIGITS for char in heard)
        )
    ):
        return AGENT_SPELL
    return NOT_FOUND.format(field=_FIELD[kind])


def _agent_misses(fm: FlowManager) -> int:
    """Agent ID misses so far: not found by TPV360 plus not heard as an ID."""
    key = _KEY["agent"]
    found = int((fm.state.get("attempts") or {}).get(key, 0))
    heard = int((fm.state.get("format_misses") or {}).get(key, 0))
    return found + heard


def _log_variant(fm: FlowManager, variant: str) -> None:
    call_sid = fm.state.get("call_sid")
    logger.bind(
        call_sid=call_sid if isinstance(call_sid, str) else "",
        variant=variant,
    ).info("rep id accepted")


async def _begin_unknown_lead(
    fm: FlowManager,
    args: FlowArgs,
    key: str,
    hearing: dict[str, Any] | None,
) -> NodeResult:
    """Length unknown: always wait 1.2 s, and join speech that arrives in that window."""
    continuing = bool(fm.state.get("lead_hold_token")) and bool(fm.state.get("lead_chunks"))
    previous = _joined_best(fm.state.get("lead_chunks") or []) if continuing else ""
    nova, flux, nova_c, flux_c = _recognizer_pair(fm, args, key, hearing, previous)
    piece = nova if nova and (not flux or nova_c >= flux_c) else flux
    if not piece:
        if continuing:
            return {"status": "holding"}, NO_RESPONSE
        _log_ids(fm, "lead", hearing, candidates=[])
        return await _format_problem(fm, "lead", "empty")
    if not continuing:
        fm.state["lead_chunks"] = []
        fm.state["lead_turn_at"] = time.monotonic()
    chunks = fm.state.setdefault("lead_chunks", [])
    chunks.append({"nova": nova, "flux": flux, "nova_c": nova_c, "flux_c": flux_c})
    _arm_lead_hold(fm, LEAD_CONTINUATION_S)
    logged = [value for value in (nova, flux) if value]
    _log_ids(fm, "lead", hearing, candidates=list(dict.fromkeys(logged)))
    return {"status": "holding"}, NO_RESPONSE


async def _validate_unknown_lead(
    fm: FlowManager,
    chunks: list[dict[str, Any]],
    turn_at: object,
) -> NodeResult:
    arrived = turn_at if isinstance(turn_at, float) else None
    values = retry_candidates(_chunk_values(chunks), _rejected_if_recent(fm, arrived))
    judged = await _validate_candidates(fm, "lead", "lead_reference", None, values)
    if not isinstance(judged, str):
        return judged
    return await _accept_lead(fm, judged)


def _recognizer_pair(
    fm: FlowManager,
    args: FlowArgs,
    key: str,
    hearing: dict[str, Any] | None,
    previous: str,
) -> tuple[str, str, float, float]:
    if hearing is None:
        value = _transcript_or_argument(fm, args, key, "lead")
        if previous:
            value = continuation_piece(previous, value)
        return value, "", 1.0, 0.0
    # nova_late means the flush tail missed the wait. Text already in the hearing
    # arrived in time and must stay a base, or a late flush hides the right ID.
    nova = normalize_spoken_id(str(hearing.get("nova_text") or ""), "lead")
    flux = normalize_spoken_id(str(hearing.get("flux_text") or ""), "lead")
    if previous:
        nova = continuation_piece(previous, nova)
        flux = continuation_piece(previous, flux)
    return (
        nova,
        flux,
        float(hearing.get("nova_confidence") or 0),
        float(hearing.get("flux_confidence") or 0),
    )


def _chunk_values(chunks: list[dict[str, Any]]) -> list[str]:
    """Best-piece join, then each recognizer's own join. Never Flux parts only."""
    if not chunks:
        return []
    values: list[str] = []

    def add(value: str) -> None:
        if value and value not in values:
            values.append(value)

    add("".join(_best_piece(chunk) for chunk in chunks))
    for side in ("nova", "flux"):
        add(_side_join(chunks, side))
    return values


def _side_join(chunks: list[dict[str, Any]], side: str) -> str:
    other = "flux" if side == "nova" else "nova"
    parts: list[str] = []
    for chunk in chunks:
        piece = str(chunk.get(side) or "") or str(chunk.get(other) or "")
        parts.append(piece)
    return "".join(parts)


def _joined_best(chunks: object) -> str:
    if not isinstance(chunks, list):
        return ""
    return "".join(_best_piece(chunk) for chunk in chunks if isinstance(chunk, dict))


def _best_piece(chunk: dict[str, Any]) -> str:
    nova = str(chunk.get("nova") or "")
    flux = str(chunk.get("flux") or "")
    if nova and (not flux or float(chunk.get("nova_c") or 0) >= float(chunk.get("flux_c") or 0)):
        return nova
    return flux


def _rejected_if_recent(fm: FlowManager, turn_at: float | None) -> str | None:
    previous = fm.state.get("lead_rejected")
    rejected_at = fm.state.get("lead_rejected_at")
    if not isinstance(previous, str) or not previous or not isinstance(rejected_at, float):
        return None
    if turn_at is None or turn_at - rejected_at > LEAD_RETRY_JOIN_S:
        return None
    return previous


def _remember_lead_rejection(fm: FlowManager, values: list[str]) -> None:
    chosen = max(values, key=len, default="")
    if not chosen:
        return
    fm.state["lead_rejected"] = chosen
    fm.state["lead_rejected_at"] = time.monotonic()


async def _surface_node(fm: FlowManager, result: NodeResult) -> None:
    """Apply a timer result. A tool handler is not on the stack, so code must move the node."""
    fm.state["lead_outcome"] = result
    status, node = result
    if node is None or node is NO_RESPONSE:
        return
    try:
        moved = await move_to(fm, node)
    except Exception as exc:
        _log(fm, "lead transition failed: {}", type(exc).__name__)
        moved = False
    if moved:
        return
    text = ""
    actions = node.get("pre_actions", []) if isinstance(node, dict) else []
    for action in actions:
        if isinstance(action, dict) and action.get("type") in {"tts_say", "end_conversation"}:
            spoken = action.get("text")
            if isinstance(spoken, str):
                text = spoken
                break
    if isinstance(status, dict) and status.get("status") == "ended":
        await hang_up(fm, text or GENERIC_GOODBYE)
        return
    if text:
        await _speak(fm, text)


def _piece(
    fm: FlowManager,
    args: FlowArgs,
    key: str,
    kind: str,
    hearing: dict[str, Any] | None,
) -> str:
    if hearing is None:
        return _transcript_or_argument(fm, args, key, kind)
    nova = ""
    if not hearing.get("nova_late"):
        nova = normalize_spoken_id(str(hearing.get("nova_text") or ""), kind)
    flux = normalize_spoken_id(str(hearing.get("flux_text") or ""), kind)
    nova_confidence = float(hearing.get("nova_confidence") or 0)
    flux_confidence = float(hearing.get("flux_confidence") or 0)
    if nova and (not flux or nova_confidence >= flux_confidence):
        return nova
    return flux


def _transcript_or_argument(fm: FlowManager, args: FlowArgs, key: str, kind: str) -> str:
    """Transcript wins when this turn stored one. Lengths only, never the values."""
    argued = normalize_spoken_id(_as_text(args.get(key)), kind)
    if "last_transcript" not in fm.state:
        return argued
    raw = fm.state.get("last_transcript")
    derived = normalize_spoken_id(raw if isinstance(raw, str) else "", kind)
    if derived != argued:
        call_sid = fm.state.get("call_sid")
        logger.bind(call_sid=call_sid if isinstance(call_sid, str) else "").info(
            "id_source=transcript transcript_len={} argument_len={}",
            len(derived),
            len(argued),
        )
    return derived


def _absorb_lead(
    fm: FlowManager,
    piece: str,
    hearing: dict[str, Any] | None,
) -> list[str] | NodeResult | None:
    expected = _settings(fm).lead_reference_length
    buffer = _lead_buffer(fm)
    previous = "".join(buffer.parts)
    if previous:
        piece = continuation_piece(previous, piece)
        if hearing is not None:
            nova = ""
            if not hearing.get("nova_late"):
                nova = normalize_spoken_id(str(hearing.get("nova_text") or ""), "lead")
            flux = normalize_spoken_id(str(hearing.get("flux_text") or ""), "lead")
            trimmed = [continuation_piece(previous, item) for item in (nova, flux)]
            trimmed = [item for item in trimmed if item]
            if trimmed:
                piece = min(trimmed, key=len)
    needs = lead_needs_hold(piece, minimum=MIN_ID_LENGTH["lead"], expected=expected)
    if not buffer.parts and not needs:
        return None
    decision = buffer.add(
        piece,
        time.monotonic(),
        expected=expected,
        minimum=MIN_ID_LENGTH["lead"],
        hold_s=LEAD_HOLD_S,
    )
    if decision.action == "hold":
        _arm_lead_hold(fm)
        return {"status": "holding"}, NO_RESPONSE
    _cancel_lead_hold(fm)
    return [decision.value] if decision.value else []


def _lead_buffer(fm: FlowManager) -> LeadBuffer:
    buffer = fm.state.get("lead_buffer")
    if not isinstance(buffer, LeadBuffer):
        buffer = LeadBuffer()
        fm.state["lead_buffer"] = buffer
    return buffer


def _arm_lead_hold(fm: FlowManager, delay: float = LEAD_HOLD_S) -> None:
    _cancel_lead_hold(fm)
    token = object()
    fm.state["lead_hold_token"] = token
    fm.state["lead_hold_delay"] = delay

    def fire() -> None:
        fm.state["lead_hold_task"] = asyncio.create_task(expire_lead_hold(fm, token))

    fm.state["lead_hold_handle"] = asyncio.get_running_loop().call_later(delay, fire)


def _cancel_lead_hold(fm: FlowManager) -> None:
    handle = fm.state.get("lead_hold_handle")
    if handle is not None:
        handle.cancel()
    task = fm.state.get("lead_hold_task")
    if (
        task is not None
        and not task.done()
        and task is not asyncio.current_task()
        and not fm.state.get("lead_validating")
    ):
        task.cancel()
    fm.state["lead_hold_handle"] = None
    fm.state["lead_hold_token"] = None


async def expire_lead_hold(fm: FlowManager, token: object) -> None:
    """Validate an unknown-length lead, or finish a known-length short hold."""
    if fm.state.get("lead_hold_token") is not token or fm.state.get("ended"):
        return
    handle = fm.state.get("lead_hold_handle")
    if handle is not None:
        handle.cancel()
    fm.state["lead_hold_token"] = None
    fm.state["lead_hold_handle"] = None
    if _settings(fm).lead_reference_length is None:
        chunks = list(fm.state.get("lead_chunks") or [])
        fm.state["lead_chunks"] = []
        turn_at = fm.state.get("lead_turn_at")
        if not chunks:
            return
        fm.state["lead_validating"] = True
        try:
            result = await _validate_unknown_lead(fm, chunks, turn_at)
        finally:
            fm.state["lead_validating"] = False
        await _surface_node(fm, result)
        return
    buffer = _lead_buffer(fm)
    if not buffer.parts:
        return
    joined = "".join(buffer.parts)
    expected = _settings(fm).lead_reference_length
    if not lead_needs_hold(joined, minimum=MIN_ID_LENGTH["lead"], expected=expected):
        return
    if expected is not None and len(joined) < expected:
        buffer.kept = True
        await _speak(fm, GO_ON)
        return
    buffer.parts = []
    buffer.kept = False
    await _surface_node(fm, await _format_problem(fm, "lead", "short"))


def _log_ids(
    fm: FlowManager,
    kind: str,
    hearing: dict[str, Any] | None,
    *,
    candidates: list[str],
    accepted: str | None = None,
    variant: str = "none",
) -> None:
    stage = current_node(fm) or _KIND_NODE[kind]
    fields: dict[str, Any] = {
        "candidates": candidates,
        "accepted": accepted,
        "variant": variant,
        **diagnostic_timings(fm),
    }
    if hearing is not None:
        fields.update(
            nova_transcript=hearing.get("nova_text") or "",
            flux_transcript=hearing.get("flux_text") or "",
            nova_confidence=hearing.get("nova_confidence"),
            flux_confidence=hearing.get("flux_confidence"),
            nova_word_confidence=hearing.get("nova_word_confidence") or [],
            flux_word_confidence=hearing.get("flux_word_confidence") or [],
            nova_finalize_ms=hearing.get("nova_finalize_ms"),
            nova_final_present=hearing.get("nova_final_present"),
            nova_late=hearing.get("nova_late"),
        )
    log_rep_id_diagnostics(_settings(fm), stage=stage, **fields)


async def _validate(fm: FlowManager, kind: str, value: str) -> Any:
    client_id = fm.state.get("client_id")
    agent_id = fm.state.get("agent_id")
    if kind == "client":
        return await _tpv(fm).validate_client(int(value))
    if kind == "agent":
        if not isinstance(client_id, int):
            raise TPVUncertain("client id missing")
        return await _tpv(fm).validate_agent(client_id, value)
    if not isinstance(client_id, int) or not isinstance(agent_id, str):
        raise TPVUncertain("lead context missing")
    return await _tpv(fm).validate_lead(client_id, agent_id, value)


def _is_valid(payload: object) -> bool:
    if payload is True:
        return True
    return isinstance(payload, dict) and payload.get("isValid") is True


_FIELD = {"client": FIELD_CLIENT, "agent": FIELD_AGENT, "lead": FIELD_LEAD}
_KEY = {"client": "client_id", "agent": "agent_id", "lead": "lead_reference"}


def _again(kind: str) -> Callable[[str], NodeConfig]:
    return {"client": _client_node, "agent": _agent_node, "lead": _lead_node}[kind]


async def _format_problem(fm: FlowManager, kind: str, problem: str) -> NodeResult:
    label = _FIELD[kind]
    phrase = {"empty": NOT_CAUGHT, "short": TOO_SHORT, "bad": NOT_HEARD}[problem]
    text = phrase.format(field=label)
    if kind == "agent" and problem != "empty" and _agent_misses(fm) + 1 >= AGENT_SPELL_AFTER:
        text = AGENT_SPELL
    return await _format_miss(fm, _KEY[kind], label, _again(kind), text)


def _id_problem(value: str, kind: str) -> str | None:
    if not value:
        return "empty"
    if len(value) < MIN_ID_LENGTH[kind]:
        return "short"
    if len(value) > MAX_ID_LENGTH[kind]:
        return "bad"
    if kind == "client":
        return None if _CLIENT_PATTERN.match(value) else "bad"
    return None if ID_PATTERN.match(value) else "bad"


async def _reject(
    fm: FlowManager,
    field: str,
    label: str,
    again: Callable[[str], NodeConfig],
    text: str | None = None,
) -> NodeResult:
    count = _bump(fm, field)
    await remember(fm, lambda state: state.attempts.update(dict(fm.state.get("attempts") or {})))
    call_sid = fm.state.get("call_sid")
    logger.bind(call_sid=call_sid if isinstance(call_sid, str) else "").info(
        "rep id not found field={} attempt={}", field, count
    )
    limit = _settings(fm).rep_max_attempts
    if count >= limit:
        return await _end(fm, GENERIC_GOODBYE, flag="failed_gate")
    return {"status": "invalid"}, again(text or NOT_FOUND.format(field=label))


async def _format_miss(
    fm: FlowManager,
    field: str,
    label: str,
    again: Callable[[str], NodeConfig],
    text: str | None = None,
) -> NodeResult:
    misses = fm.state.setdefault("format_misses", {})
    count = int(misses.get(field, 0)) + 1
    misses[field] = count
    if count >= FORMAT_MISS_CAP:
        return await _end(fm, GENERIC_GOODBYE, flag="rep_format_exhausted")
    return {"status": "repeat"}, again(text or NOT_HEARD.format(field=label))


async def _end(fm: FlowManager, text: str, *, flag: str) -> NodeResult:
    async with _lock(fm):
        if fm.state.get("ended"):
            return {"status": "ended"}, NO_RESPONSE
        fm.state["ended"] = True
        fm.state["outcome"] = Outcome.INCOMPLETE.value
    await cancel_handover(fm)
    await cancel_hold(fm)
    await finish_call(fm, flag)
    return {"status": "ended"}, _end_node(text)


async def _handler_failed(fm: FlowManager, exc: Exception) -> NodeResult:
    _log(fm, "rep handler failed: {}", type(exc).__name__)
    try:
        return await _end(fm, UNCERTAIN_LINE, flag="tpv_uncertain")
    except Exception as inner:
        _log(fm, "rep end failed: {}", type(inner).__name__)
        return {"status": "ended"}, _end_node(UNCERTAIN_LINE)


async def _with_filler(fm: FlowManager, awaitable: Awaitable[Any]) -> Any:
    fm.state["checking"] = True
    task = asyncio.create_task(_fillers(fm))
    try:
        return await awaitable
    finally:
        fm.state["checking"] = False
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _fillers(fm: FlowManager) -> None:
    elapsed = 0.0
    for at, text in filler_schedule(_settings(fm).filler_after_ms):
        await asyncio.sleep(at - elapsed)
        elapsed = at
        await _speak(fm, text)


async def _speak(fm: FlowManager, text: str) -> None:
    worker = fm.state.get("worker")
    if worker is None:
        return
    try:
        await worker.queue_frame(TTSSpeakFrame(text=text, append_to_context=False))
    except Exception as exc:
        _log(fm, "filler failed: {}", type(exc).__name__)


async def _handover_wait(fm: FlowManager) -> None:
    total = float(_settings(fm).customer_handover_wait_seconds)
    half = total / 2
    try:
        if half > 0:
            await asyncio.sleep(half)
            if _handover_done(fm):
                return
            await _speak(fm, HANDOVER_STILL)
            await asyncio.sleep(total - half)
        else:
            await asyncio.sleep(total)
    except asyncio.CancelledError:
        return
    if _handover_done(fm):
        return
    async with _lock(fm):
        if _handover_done(fm):
            return
        fm.state["ended"] = True
        fm.state["outcome"] = Outcome.INCOMPLETE.value
    fm.state["handover_wait"] = False
    await finish_call(fm, "handover_timeout")
    await hang_up(fm, GENERIC_GOODBYE)


async def _hold_wait(fm: FlowManager) -> None:
    try:
        if not await _quiet_for(fm, HOLD_SILENCE_SECONDS):
            return
        await _speak(fm, HOLD_STILL)
        idle = _settings(fm).idle_seconds
        if not await _quiet_for(fm, idle):
            return
    except asyncio.CancelledError:
        return
    if fm.state.get("ended") or not fm.state.get("holding"):
        return
    async with _lock(fm):
        if fm.state.get("ended"):
            return
        fm.state["ended"] = True
        fm.state["outcome"] = Outcome.INCOMPLETE.value
    fm.state["holding"] = False
    await finish_call(fm, "idle_timeout")
    await hang_up(fm, GENERIC_GOODBYE)


async def _quiet_for(fm: FlowManager, seconds: float) -> bool:
    """True when `seconds` passed with no caller speech and the hold is still on."""
    speech = fm.state.get("speech")
    take = getattr(speech, "take_caller_spoke", None)
    remaining = seconds
    while remaining > 0:
        if not fm.state.get("holding") or fm.state.get("ended") or fm.state.get("closed"):
            return False
        step = min(0.05, remaining) if callable(take) else remaining
        await asyncio.sleep(step)
        remaining -= step
        if callable(take) and take():
            remaining = seconds
    return (
        bool(fm.state.get("holding")) and not fm.state.get("ended") and not fm.state.get("closed")
    )


def _handover_done(fm: FlowManager) -> bool:
    return bool(fm.state.get("customer_ready") or fm.state.get("ended") or fm.state.get("closed"))


def _capture_node(
    name: str,
    say: str,
    task: str,
    tool: FlowsFunctionSchema,
    *,
    repeat: str,
    opening: bool = False,
    patient: bool = True,
    arm: bool = False,
) -> NodeConfig:
    pre: list[dict[str, Any]] = [
        {"type": "tune_capture", "handler": tune_capture, "patient": patient},
        {"type": "protect_reads", "handler": protect_reads, "protected": opening},
        {"type": "remember_prompt", "handler": remember_prompt, "text": repeat, "node": name},
    ]
    if name in _ID_NODES:
        pre.append({"type": "arm_nova", "handler": arm_nova, "node": name})
    elif name == "handover":
        pre.append({"type": "disarm_nova", "handler": disarm_nova})
    pre.append({"type": "tts_say", "text": say})
    if arm:
        pre.append({"type": "arm_handover", "handler": arm_handover})
    return NodeConfig(
        name=name,
        task_messages=[{"role": "developer", "content": task}],
        functions=_node_tools(name, tool),
        pre_actions=pre,
        respond_immediately=False,
        context_strategy=ContextStrategyConfig(strategy=ContextStrategy.RESET),
    )


def _client_node(say: str) -> NodeConfig:
    return _capture_node("client_id", say, CLIENT_TASK, _client_tool(), repeat=ASK_CLIENT)


def _agent_node(say: str) -> NodeConfig:
    return _capture_node("agent_id", say, AGENT_TASK, _agent_tool(), repeat=ASK_AGENT)


def _lead_node(say: str) -> NodeConfig:
    return _capture_node("lead_reference", say, LEAD_TASK, _lead_tool(), repeat=ASK_LEAD)


def _handover_node() -> NodeConfig:
    return _capture_node(
        "handover",
        HANDOVER_LINE,
        HANDOVER_TASK,
        _ready_tool(),
        repeat=HANDOVER_LINE,
        patient=False,
        arm=True,
    )


async def remember_prompt(action: dict[str, Any], fm: FlowManager) -> None:
    text = action.get("text")
    if isinstance(text, str):
        fm.state["pending_prompt"] = text


def _end_node(text: str) -> NodeConfig:
    return NodeConfig(
        name="end",
        task_messages=[],
        functions=[],
        pre_actions=[{"type": "end_conversation", "text": text}],
        respond_immediately=False,
    )


def node_question(fm: FlowManager) -> str:
    """The question the caller is waiting on. The pending line is that question."""
    pending = fm.state.get("pending_prompt")
    if isinstance(pending, str) and pending:
        return pending
    return {
        "opening": ASK_CLIENT,
        "client_id": ASK_CLIENT,
        "agent_id": ASK_AGENT,
        "lead_reference": ASK_LEAD,
        "handover": HANDOVER_LINE,
    }.get(current_node(fm), "")


async def move_to(fm: FlowManager, node: NodeConfig) -> bool:
    """Every transition goes through FlowManager. Its current node is the record."""
    setter = getattr(fm, "set_node_from_config", None)
    if not callable(setter):
        return False
    await setter(node)
    return True


def _node_tools(name: str, tool: FlowsFunctionSchema) -> list[FlowsFunctionSchema]:
    side = [_clarify_tool(), _hold_tool(), _end_tool()]
    if name in _ID_NODES:
        return side
    return [tool, *side]


async def _hold_rejected(fm: FlowManager, text: str) -> NodeResult:
    """The model called hold_on, but the caller did not ask to wait."""
    kind = {
        "opening": "client",
        "client_id": "client",
        "agent_id": "agent",
        "lead_reference": "lead",
    }.get(current_node(fm))
    if kind and should_take_fast_path(text):
        handler = {
            "client": submit_client_id,
            "agent": submit_agent_id,
            "lead": submit_lead_reference,
        }[kind]
        return await handler({}, fm)
    if kind:
        return await _format_problem(fm, kind, "empty")
    pending = fm.state.get("pending_prompt")
    if isinstance(pending, str) and pending:
        await _speak(fm, pending)
    return {"status": "reask"}, NO_RESPONSE


def _client_tool() -> FlowsFunctionSchema:
    return FlowsFunctionSchema(
        name="submit_client_id",
        description="Submit the Client ID the caller just said. Do not speak.",
        properties={
            "client_id": {"type": "string", "description": "Client ID digits the caller said."},
        },
        required=["client_id"],
        handler=submit_client_id,
    )


def _agent_tool() -> FlowsFunctionSchema:
    return FlowsFunctionSchema(
        name="submit_agent_id",
        description="Submit the Agent ID the caller just said. Do not speak.",
        properties={
            "agent_id": {"type": "string", "description": "Agent ID the caller said."},
        },
        required=["agent_id"],
        handler=submit_agent_id,
    )


def _lead_tool() -> FlowsFunctionSchema:
    return FlowsFunctionSchema(
        name="submit_lead_reference",
        description="Submit the Lead Reference the caller just said. Do not speak.",
        properties={
            "lead_reference": {
                "type": "string",
                "description": "Lead Reference the caller said.",
            },
        },
        required=["lead_reference"],
        handler=submit_lead_reference,
    )


def _ready_tool() -> FlowsFunctionSchema:
    return FlowsFunctionSchema(
        name="customer_ready",
        description="The customer is now on the line. Call this instead of speaking.",
        properties={},
        required=[],
        handler=customer_ready,
    )


def _clarify_tool() -> FlowsFunctionSchema:
    return FlowsFunctionSchema(
        name="clarify",
        description=(
            "The caller asked a side question. Do not speak. "
            "Code will say one fixed fact and repeat the question."
        ),
        properties={},
        required=[],
        handler=clarify,
    )


def _hold_tool() -> FlowsFunctionSchema:
    return FlowsFunctionSchema(
        name="hold_on",
        description="The caller needs a moment. Do not speak. Code will acknowledge the pause.",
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


def _tpv(fm: FlowManager) -> Any:
    tpv = fm.state.get("tpv")
    if tpv is None:
        raise TPVUncertain("tpv client missing")
    return tpv


def _settings(fm: FlowManager) -> Settings:
    settings = fm.state.get("settings")
    if not isinstance(settings, Settings):
        raise TPVUncertain("call settings missing")
    return settings


def _lock(fm: FlowManager) -> asyncio.Lock:
    lock = fm.state.get("end_lock")
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        fm.state["end_lock"] = lock
    return lock


def _bump(fm: FlowManager, field: str) -> int:
    attempts = fm.state.setdefault("attempts", {})
    count = int(attempts.get(field, 0)) + 1
    attempts[field] = count
    return count


def _as_text(value: object) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value
    return ""


def _in_full_names(part: str, full_words: set[str]) -> bool:
    words = part.casefold().split()
    return bool(words) and (not full_words or all(w in full_words for w in words))


def _term_kind(tag: str, label: str) -> str | None:
    text = f"{tag} {label}".lower()
    if "email" in text or "e-mail" in text:
        return "email"
    if "name" in text:
        return "name"
    if "address" in text or "street" in text:
        return "address"
    return None


def _add_term(terms: list[str], seen: set[str], value: str) -> None:
    text = " ".join(value.split())
    if len(text) < 2 or len(text) > 60:
        return
    key = text.casefold()
    if key in seen:
        return
    seen.add(key)
    terms.append(text)


def _log(fm: FlowManager, message: str, *args: object) -> None:
    call_sid = fm.state.get("call_sid")
    if not isinstance(call_sid, str):
        call_sid = ""
    logger.bind(call_sid=call_sid).error(message, *args)
