"""Answers to a customer's side questions. The model picks a topic; code says the sentence.

Every sentence is fixed wording filled only from the script's plan tags (brand, rate, term,
fees, support number). Customer details (name, address, email, account...) are never used,
and a topic the script has no data for gets the honest "I can't help with that" line.
After the answer, the engine repeats the pending question (`CustomerEngine.aside`).
"""

from __future__ import annotations

from claire.domain.models import Expect, IdentityKind, LeadScript, QuestionType
from claire.script.engine import CustomerEngine
from claire.speech import for_speech

TOPICS = (
    "who",
    "why",
    "tpv360",
    "rate",
    "term",
    "monthly_fee",
    "cancellation_fee",
    "call_length",
    "recording",
    "contact",
    "small_talk",
    "explain_question",
    "repeat",
    "other",
)
TOPIC_HELP = (
    "who (who is calling), why (why this call), tpv360 (what TPV360 is), rate (price per unit), "
    "term (contract length), monthly_fee, cancellation_fee (early termination fee), "
    "call_length (how long this takes), recording (is this recorded), contact (supplier's "
    "phone number), small_talk (how are you, thanks, greetings), explain_question (what the "
    "current question means or what to say), repeat (say the question again), other "
    "(anything else, including account, billing, legal or pricing questions not listed)"
)

_UNITS = {"KWH": "kilowatt hour", "THERM": "therm", "THERMS": "therm", "CCF": "hundred cubic feet"}
_VALUE_WHAT = {
    IdentityKind.NAME: "your first and last name",
    IdentityKind.ADDRESS: "the service address, with the street, state and ZIP code",
    IdentityKind.PHONE: "your phone number",
    IdentityKind.EMAIL: "your email address",
    IdentityKind.DOB: "your date of birth",
    IdentityKind.ACCOUNT_NUMBER: "your account number, as it appears on your bill",
}


def answer(topic: str, engine: CustomerEngine, *, opening_text: str = "") -> str:
    """One or two short sentences for `topic`. Never empty (unknown topics -> `other`)."""
    script = engine.script
    brand = plan_tag(script, "BRAND")
    supplier = brand or "your supplier"
    if topic == "who":
        return "I'm Claire, a verification agent with TPV360."
    if topic == "why":
        return f"I'm calling to confirm the enrollment you agreed to with {supplier}."
    if topic == "tpv360":
        return (
            "TPV360 is an independent third-party verification company. "
            f"We confirm enrollments on behalf of {supplier}."
        )
    if topic == "rate":
        return _rate(script) or _other(script)
    if topic == "term":
        term = plan_tag(script, "TERM")
        return f"The term is {term} months." if term else _other(script)
    if topic == "monthly_fee":
        fee = _money(script, "MSF")
        return f"The monthly service fee is {fee}." if fee else _other(script)
    if topic == "cancellation_fee":
        fee = _money(script, "ETF")
        return f"The early termination fee is {fee}." if fee else _other(script)
    if topic == "call_length":
        return _call_length(engine)
    if topic == "recording":
        if _mentions_recording(script, opening_text):
            return "Yes, this call is recorded for quality assurance."
        return _other(script)
    if topic == "contact":
        number = plan_tag(script, "BRAND CONTACT")
        if number:
            return f"You can reach {supplier} customer support at {for_speech(number)}."
        return _other(script)
    if topic == "small_talk":
        return "I'm doing well, thank you for asking."
    if topic == "explain_question":
        return _explain(engine)
    return _other(script)


def plan_tag(script: LeadScript, name: str) -> str:
    """A plan tag by name, for any commodity: "[RATE IN CENT -> ELECTRIC]" for "RATE IN CENT".

    Only plain tags, never enrollment (customer) tags. Empty when absent or blank.
    """
    for tags in script.tags.values():
        for key, value in tags.items():
            if key == f"[{name}]" or key.startswith(f"[{name} ->"):
                text = "" if value is None else str(value).strip()
                if text:
                    return text
    return ""


def _rate(script: LeadScript) -> str:
    cents = plan_tag(script, "RATE IN CENT")
    if not cents:
        return ""
    unit_raw = plan_tag(script, "UNIT")
    unit = _UNITS.get(unit_raw.upper(), unit_raw.lower()) if unit_raw else ""
    sentence = f"Your rate is {cents} cents" + (f" per {unit}." if unit else ".")
    kind = plan_tag(script, "RATE TYPE")
    if kind:
        sentence += f" It is a {kind.lower()} rate."
    return sentence


def _money(script: LeadScript, name: str) -> str:
    words = plan_tag(script, f"{name} IN TEXT")
    if words:
        return words
    amount = plan_tag(script, name)
    return f"{amount} dollars" if amount else ""


def _call_length(engine: CustomerEngine) -> str:
    left = remaining_questions(engine)
    if left <= 0:
        return "This is the last question."
    if left == 1:
        return "We're almost done, just one more question after this one."
    return f"We're almost done, just {left} more questions after this one."


def remaining_questions(engine: CustomerEngine) -> int:
    """Questions still to ask after the current one (statements and skipped ones not counted)."""
    current = engine.current_question
    if current is None:
        return 0
    questions = engine.script.questions
    index = questions.index(current)
    return sum(
        1
        for q in questions[index + 1 :]
        if q.qtype is not QuestionType.STATEMENT and not q.conditions
    )


def _mentions_recording(script: LeadScript, opening_text: str) -> bool:
    texts = [opening_text, *(q.spoken for q in script.questions)]
    return any("record" in text.lower() for text in texts if text)


def _explain(engine: CustomerEngine) -> str:
    if engine.expect is Expect.YES_NO:
        return "For this one, I just need a yes or a no."
    if engine.expect is Expect.SPELLING:
        return "Please spell it out for me, one letter at a time."
    question = engine.current_question
    kind = question.identity if question is not None else None
    if kind is not None:
        return f"I just need {_VALUE_WHAT[kind]}."
    return "I just need your answer to the question."


def _other(script: LeadScript) -> str:
    brand = plan_tag(script, "BRAND")
    number = plan_tag(script, "BRAND CONTACT")
    if brand and number:
        return (
            "I'm sorry, I can't help with that on this call, but "
            f"{brand} customer support can, at {for_speech(number)}."
        )
    return "I'm sorry, I can't help with that on this call."
