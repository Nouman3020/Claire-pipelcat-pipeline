"""Turn a caller's own words into an ID. The LLM argument is not trusted."""

from __future__ import annotations

import re

_AS_IN = re.compile(r"\b([a-z])\s+as\s+in\s+[a-z]+\b", re.IGNORECASE)
_SPLIT = re.compile(r"[^a-z0-9]+")

# ICAO spelling alphabet. "o"/"oh" stay digits; "oscar" is the letter O.
_NATO = {
    "alpha": "A",
    "bravo": "B",
    "charlie": "C",
    "delta": "D",
    "echo": "E",
    "foxtrot": "F",
    "golf": "G",
    "hotel": "H",
    "india": "I",
    "juliet": "J",
    "kilo": "K",
    "lima": "L",
    "mike": "M",
    "november": "N",
    "oscar": "O",
    "papa": "P",
    "quebec": "Q",
    "romeo": "R",
    "sierra": "S",
    "tango": "T",
    "uniform": "U",
    "victor": "V",
    "whiskey": "W",
    "xray": "X",
    "yankee": "Y",
    "zulu": "Z",
}

# "o" and "oh" are digits on this path. A letter is "A as in apple" or a bare letter.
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
_REPEAT = {"double": 2, "triple": 3}
# Not an ID token, and not a filler for the 60% check ("the client id is 161" stays 50%).
_SKIP = frozenset({"is"})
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
_ZERO_WORDS = frozenset({"zeros", "zeroes"})

MIN_ID_LENGTH = {"client": 1, "agent": 3, "lead": 3}
MAX_ID_LENGTH = {"client": 12, "agent": 20, "lead": 20}


def normalize_spoken_id(text: str, kind: str) -> str:
    """Digits, letters, and "N zeros" from the caller's words. Fillers are dropped.

    ``kind`` is ``client`` (digits only), ``agent``, or ``lead``. "seven zeros"
    is seven zeros; "one zero" stays 10 because "zero" is not plural.
    NATO words and "X as in word" become that letter anywhere in the ID.
    """
    value, _scores = _consume(_scored_tokens(text), kind)
    return value


def align_word_confidence(
    words: list[tuple[str, float]],
    kind: str,
) -> tuple[str, list[float]]:
    """Normalized text plus one score per character, from the word that produced it."""
    tokens: list[tuple[str, float | None]] = []
    for word, score in words:
        for token in _raw_tokens(word):
            tokens.append((token, score))
    return _consume(tokens, kind)


def _scored_tokens(text: str) -> list[tuple[str, float | None]]:
    cleaned = text.replace("'", "")
    cleaned = _AS_IN.sub(lambda match: match.group(1), cleaned.casefold())
    return [(token, None) for token in _raw_tokens(cleaned)]


def _raw_tokens(text: str) -> list[str]:
    return [token for token in _SPLIT.split(text.casefold()) if token]


def _consume(tokens: list[tuple[str, float | None]], kind: str) -> tuple[str, list[float]]:
    if kind not in MIN_ID_LENGTH:
        kind = "lead"
    out: list[str] = []
    scores: list[float] = []
    repeat = 1
    index = 0
    while index < len(tokens):
        token, score = tokens[index]
        used = 1.0 if score is None else score
        if token in _FILLERS or token in _SKIP:
            index += 1
            continue
        if token in _REPEAT:
            repeat = _REPEAT[token]
            index += 1
            continue
        nxt = tokens[index + 1][0] if index + 1 < len(tokens) else ""
        if kind != "client" and len(token) == 1 and token.isalpha() and nxt == "as":
            second = tokens[index + 2][0] if index + 2 < len(tokens) else ""
            third = tokens[index + 3][0] if index + 3 < len(tokens) else ""
            if second == "in" and third.isalpha():
                _emit(out, scores, token.upper(), used, repeat)
                repeat = 1
                index += 4
                continue
        if kind != "client" and token == "x" and nxt == "ray":
            _emit(out, scores, "X", used, repeat)
            repeat = 1
            index += 2
            continue
        nato = _NATO.get(token)
        if kind != "client" and nato is not None:
            _emit(out, scores, nato, used, repeat)
            repeat = 1
            index += 1
            continue
        count = _DIGIT_WORDS.get(token)
        if count is not None and nxt in _ZERO_WORDS and count != "0":
            zero_score = tokens[index + 1][1]
            run_score = used if zero_score is None else min(used, zero_score)
            zeros = "0" * int(count)
            out.append(zeros)
            scores.extend([run_score] * len(zeros))
            repeat = 1
            index += 2
            continue
        if count is not None:
            _emit(out, scores, count, used, repeat)
            repeat = 1
            index += 1
            continue
        if token.isdigit():
            _emit(out, scores, token, used, repeat)
            repeat = 1
            index += 1
            continue
        if kind != "client" and token.isalnum():
            _emit(out, scores, token.upper(), used, repeat)
            repeat = 1
            index += 1
            continue
        repeat = 1
        index += 1
    return "".join(out), scores


def _emit(out: list[str], scores: list[float], piece: str, score: float, repeat: int) -> None:
    if repeat > 1 and piece:
        piece = piece[0] * repeat + piece[1:]
    out.append(piece)
    scores.extend([score] * len(piece))
