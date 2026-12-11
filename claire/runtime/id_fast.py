"""Decide when an ID-node turn can skip the LLM.

The model is only for side questions and holds. A turn that is mostly an ID,
and is not a hold or a question, is submitted by code.
"""

from __future__ import annotations

import re

_HOLD_PHRASES = (
    "hold on",
    "wait",
    "one moment",
    "one sec",
    "a second",
    "give me",
    "let me check",
    "hang on",
)
_QUESTION_STARTS = frozenset(
    {"who", "what", "why", "how", "where", "when", "can", "could", "is", "are"}
)
_DIGIT_WORDS = frozenset(
    {
        "zero",
        "oh",
        "o",
        "one",
        "two",
        "to",
        "too",
        "three",
        "four",
        "for",
        "five",
        "six",
        "seven",
        "eight",
        "nine",
    }
)
_ID_WORDS = _DIGIT_WORDS | {"double", "triple", "zeros", "zeroes"}
_FILLERS = frozenset(
    {
        "its",
        "my",
        "the",
        "number",
        "lead",
        "reference",
        "agent",
        "id",
        "client",
        "um",
        "uh",
        "okay",
        "ok",
    }
)
_AS_IN = re.compile(r"\b([a-z])\s+as\s+in\s+[a-z]+\b", re.IGNORECASE)
_WORD = re.compile(r"[a-z0-9]+", re.IGNORECASE)
_FAST_SHARE = 0.6


def contains_hold_phrase(text: str) -> bool:
    folded = text.casefold()
    return any(phrase in folded for phrase in _HOLD_PHRASES)


def is_question(text: str) -> bool:
    if "?" in text:
        return True
    match = _WORD.search(text)
    return bool(match and match.group(0).casefold() in _QUESTION_STARTS)


def id_token_share(text: str) -> float:
    """Share of non-filler words that are ID tokens. An 'as in' letter counts as one."""
    cleaned = _AS_IN.sub(lambda match: match.group(1), text.replace("'", ""))
    words = [word.casefold() for word in _WORD.findall(cleaned) if word.casefold() not in _FILLERS]
    if not words:
        return 0.0
    hits = sum(1 for word in words if _is_id_token(word))
    return hits / len(words)


def should_take_fast_path(text: str) -> bool:
    """True when code should submit the ID and the LLM must not run."""
    if not text.strip():
        return False
    if contains_hold_phrase(text) or is_question(text):
        return False
    return id_token_share(text) >= _FAST_SHARE


def _is_id_token(word: str) -> bool:
    if word in _ID_WORDS or word.isdigit() or (len(word) == 1 and word.isalpha()):
        return True
    return any(char.isdigit() for char in word) and word.isalnum()
