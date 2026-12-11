"""Turn a caller's own words into an ID. The LLM argument is not trusted."""

from __future__ import annotations

import re

_AS_IN = re.compile(r"\b([a-z])\s+as\s+in\s+[a-z]+\b", re.IGNORECASE)
_SPLIT = re.compile(r"[^a-z0-9]+")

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
    """
    if kind not in MIN_ID_LENGTH:
        kind = "lead"
    cleaned = text.replace("'", "")
    cleaned = _AS_IN.sub(lambda match: match.group(1), cleaned.casefold())
    tokens = [token for token in _SPLIT.split(cleaned) if token]
    out: list[str] = []
    repeat = 1
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in _FILLERS or token in _SKIP:
            index += 1
            continue
        if token in _REPEAT:
            repeat = _REPEAT[token]
            index += 1
            continue
        nxt = tokens[index + 1] if index + 1 < len(tokens) else ""
        count = _DIGIT_WORDS.get(token)
        if count is not None and nxt in _ZERO_WORDS and count != "0":
            out.append("0" * int(count))
            repeat = 1
            index += 2
            continue
        if count is not None:
            out.append(count * repeat)
            repeat = 1
            index += 1
            continue
        if token.isdigit():
            piece = token[0] * repeat + token[1:] if repeat > 1 else token
            out.append(piece)
            repeat = 1
            index += 1
            continue
        if kind != "client" and token.isalnum():
            piece = token.upper()
            out.append(piece[0] * repeat + piece[1:] if repeat > 1 else piece)
            repeat = 1
            index += 1
            continue
        repeat = 1
        index += 1
    return "".join(out)
