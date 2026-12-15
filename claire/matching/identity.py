"""Local checks for phone, email and date of birth (no TPV API call)."""

from __future__ import annotations

import re

from dateutil import parser as dateparser

from claire.speech import _DIGIT_WORDS, alnum, clean_id

_EMAIL_WORDS = [
    (r"\s+at\s+", "@"),
    (r"\s+dot\s+", "."),
    (r"\s+underscore\s+", "_"),
    (r"\s+dash\s+", "-"),
    (r"\s+hyphen\s+", "-"),
    (r"\s+plus\s+", "+"),
]


_NUMBER_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
}  # fmt: skip
_EMAIL_DIGITS = r"(?<![a-z])(" + "|".join(_NUMBER_WORDS) + r")(?![a-z])"


def phone_digits(value: str) -> str:
    words = re.split(r"[\s,.\-()]+", value.lower())
    out = []
    repeat = 1
    for w in words:
        if w in ("double", "triple"):
            repeat = 2 if w == "double" else 3
            continue
        if w in _DIGIT_WORDS:
            out.append(_DIGIT_WORDS[w] * repeat)
        else:
            out.append(re.sub(r"\D", "", w) * (repeat if len(w) == 1 else 1))
        repeat = 1
    return "".join(out)


def match_phone(record: str, heard: str) -> bool:
    """Equal on the last 10 digits (ignores +1 / country code, spaces, words like 'double')."""
    a, b = phone_digits(record)[-10:], phone_digits(heard)[-10:]
    return len(a) >= 7 and a == b


_EMAIL_SYMBOL_WORDS = r"(?:at|dot|underscore|dash|hyphen|plus)"
# Said before the address: "yeah, my email is ...", "it's ...". Only these exact phrases.
_EMAIL_LEAD_IN = re.compile(
    r"^\s*(?:(?:yes|yeah|sure|so|um|uh|okay|ok)[\s,.]+)*"
    r"(?:(?:(?:my|the)\s+)?e-?mail(?:\s+address)?\s+is\s+|it's\s+|it\s+is\s+|that's\s+)?"
)


def normalize_email(value: str) -> str:
    """An email as the recognizer writes it -> the address. Understands spoken symbols ("dot",
    "dash", "at the rate"), spelled letters with commas, full stops or hyphens between them
    ("S, T, E", "S. T. E.", "S-T-E"), "number seven", and sentence punctuation at the end.
    A dash is only a dash when said: hyphens between spelled letters are separators."""
    v = " " + _EMAIL_LEAD_IN.sub("", value.lower().replace("\u2019", "'"), count=1).strip() + " "
    v = re.sub(r"[,;!?]", " ", v)
    v = re.sub(r"\bat\s+(?:the\s+rate(?:\s+of)?|sign|symbol)\b", " at ", v)
    # "S. T. E." and "Dash." -> letters and words without their full stops
    v = re.sub(r"(?<![a-z0-9.])([a-z0-9])\.(?=\s)", r"\1", v)
    v = re.sub(rf"\b({_EMAIL_SYMBOL_WORDS})\.(?=\s)", r"\1", v)
    # "S-T-E-V-E" (letters joined by hyphens) -> "steve"
    v = re.sub(r"(?<!\S)(?:[a-z0-9]-){2,}[a-z0-9](?!\S)", lambda m: m.group(0).replace("-", ""), v)
    v = re.sub(r"\bnumber\s+(?=\d|" + "|".join(_NUMBER_WORDS) + r")", " ", v)
    for pattern, repl in _EMAIL_WORDS:
        v = re.sub(pattern, repl, v)
    # "parker seven" -> "parker7". Only whole number words: "o"/"oh" are letters when spelled.
    v = re.sub(_EMAIL_DIGITS, lambda m: _NUMBER_WORDS[m.group(1)], v)
    return re.sub(r"\s+", "", v).strip(".")


def match_email(record: str, heard: str) -> bool:
    return normalize_email(record) == normalize_email(heard)


def match_dob(record: str, heard: str) -> bool:
    """Same calendar date in any common spoken/written format. Unparseable -> False."""
    try:
        a = dateparser.parse(record, fuzzy=True).date()
        b = dateparser.parse(heard, fuzzy=True).date()
    except (ValueError, OverflowError, TypeError):
        return False
    return a == b


def match_account(record: str, heard: str) -> bool:
    """Account numbers: same letters and digits, ignoring dashes, spaces and case.
    Spoken digit words are understood ("five six three ...")."""
    spoken = clean_id(heard, re.compile(r"^[A-Z0-9]+$")) or heard
    return bool(alnum(record)) and alnum(record) == alnum(spoken)
