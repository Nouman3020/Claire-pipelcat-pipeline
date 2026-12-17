"""Helpers that turn speech into clean values, and values into speakable text."""

import re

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
_REPEAT_WORDS = {"double": 2, "triple": 3}

# Letters that sound alike on an 8 kHz phone line get a word cue in spell-back.
_LETTER_CUES = {
    "B": "Bravo",
    "D": "Delta",
    "F": "Foxtrot",
    "M": "Mike",
    "N": "November",
    "P": "Papa",
    "S": "Sierra",
    "T": "Tango",
    "V": "Victor",
    "C": "Charlie",
    "E": "Echo",
}

_SYMBOL_WORDS = {" ": "space", "@": "at", ".": "dot", "-": "dash", "_": "underscore", "+": "plus"}

ID_PATTERN = re.compile(r"^[A-Z0-9]{3,20}$")  # set to your real ID formats


def clean_id(raw: str, pattern: re.Pattern = ID_PATTERN) -> str | None:
    """Normalise a spoken ID ("A one two double five") to "A1255".

    Returns None when the result does not match the expected format, so the
    caller is asked again without an API call.
    """
    if not raw:
        return None
    tokens = re.split(r"[\s,.\-/]+", raw.strip().lower())
    out: list[str] = []
    repeat = 1
    for tok in tokens:
        if not tok:
            continue
        if tok in _REPEAT_WORDS:
            repeat = _REPEAT_WORDS[tok]
            continue
        if tok in _DIGIT_WORDS:
            piece = _DIGIT_WORDS[tok]
        elif tok.isalnum():
            piece = tok.upper()
        else:
            continue
        # "double five" -> "55"; "double 5" -> "55"
        out.append(piece[0] * repeat + piece[1:] if repeat > 1 else piece)
        repeat = 1
    value = "".join(out)
    return value if pattern.match(value) else None


def spell_out(value: str) -> str:
    """Speakable spelling: "Sharma" -> "S as in Sierra, H, A, R, M as in Mike, A".

    Emails read their symbols: "a.b@x.io" -> "A, dot, B as in Bravo, at, X, dot, I, O".
    """
    parts = []
    for ch in value.upper():
        if ch in _SYMBOL_WORDS:
            parts.append(_SYMBOL_WORDS[ch])
        elif ch in _LETTER_CUES:
            parts.append(f"{ch} as in {_LETTER_CUES[ch]}")
        elif ch.isalnum():
            parts.append(ch)
    return ", ".join(parts)


# Said as words in an email read-back; any other domain is spelled.
_COMMON_DOMAINS = {
    "gmail.com": "gmail dot com",
    "yahoo.com": "yahoo dot com",
    "hotmail.com": "hotmail dot com",
    "outlook.com": "outlook dot com",
    "icloud.com": "icloud dot com",
    "aol.com": "A O L dot com",
    "live.com": "live dot com",
    "msn.com": "M S N dot com",
    "comcast.net": "comcast dot net",
    "verizon.net": "verizon dot net",
    "att.net": "A T T dot net",
    "me.com": "me dot com",
}


def say_email(value: str) -> str:
    """Email read-back: the name part spelled, a common domain said as words.
    "steve-parker7@gmail.com" -> "S as in Sierra, T, E, V, E, dash, ..., 7, at gmail dot com"."""
    local, at, domain = value.strip().lower().partition("@")
    if not at:
        return spell_out(value)
    common = _COMMON_DOMAINS.get(domain)
    if common:
        return f"{spell_out(local)}, at {common}"
    return f"{spell_out(local)}, at, {spell_out(domain)}"


def say_digits(value: str) -> str:
    """Read an ID back one character at a time: "A1255" -> "A, 1, 2, 5, 5"."""
    return ", ".join(ch for ch in value if ch.isalnum())


class _Keep(dict):
    def __missing__(self, key):  # leave unknown tags as they are
        return "{" + key + "}"


def fill_tags(text: str, values: dict) -> str:
    """Fill {field} tags in a script line with this customer's values."""
    return text.format_map(_Keep(values))


# Digit groups joined by hyphens with 7+ digits in all ("56320650-374-5", "1-217-555-0123").
_GROUPED = re.compile(r"(?<![\w$.,-])\d+(?:-\d+)+(?![\w-]|[.,]\d)")
_LONG_DIGITS = re.compile(r"(?<![\d$])(?<!\d[.,])\d{7,}(?!\d|[.,]\d)")
# A code mixing letters and a long digit run ("W000000002217"): spell every character.
_CODE = re.compile(r"\b(?=[A-Za-z0-9]*[A-Za-z])(?=(?:[A-Za-z]*\d){7})[A-Za-z0-9]+\b")


def _grouped(m: re.Match) -> str:
    groups = m.group(0).split("-")
    if sum(len(g) for g in groups) < 7:
        return m.group(0)
    return ", ".join(" ".join(g) for g in groups)


def for_speech(text: str) -> str:
    """Prepare script text for TTS without changing its words.

    - Long digit runs ("18006758877", account numbers) are read digit by digit, not as one number.
    - Hyphenated digit groups with 7+ digits are read digit by digit, with a pause per group.
    - Codes mixing letters with 7+ digits ("W000000002217") are spelled character by character.
    - Repeated spaces left by empty tags are collapsed.
    """
    text = _CODE.sub(lambda m: " ".join(m.group(0).upper()), text)
    text = _GROUPED.sub(_grouped, text)
    text = _LONG_DIGITS.sub(lambda m: " ".join(m.group(0)), text)
    text = re.sub(r"\s+([.,?!])", r"\1", text)
    return re.sub(r"\s{2,}", " ", text).strip()


_BRAND = re.compile(r"\bTPV[\s-]*360\b", re.IGNORECASE)


def pronounce(text: str) -> str:
    """Words the voice must say a set way. Runs on everything Claire says, just before TTS;
    saved answers keep the original text. "TPV360" / "TPV 360" -> "TPV three sixty"."""
    return _BRAND.sub("TPV three sixty", text)


def alnum(value: str) -> str:
    """Letters and digits only, lower case: "56320650-374-5" -> "563206503745"."""
    return re.sub(r"[^a-z0-9]", "", value.lower())
