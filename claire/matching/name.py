"""Relaxed name matching: accept names that sound like the record; ask for spelling otherwise.

Rules (docs/FLOW.md, "Name"):
- Compare the FIRST and LAST name of the record. Middle names, titles and word order are ignored.
- Token similarity = 1.0 when equal; otherwise the higher of Jaro-Winkler similarity and 0.90
  when both tokens have the same Metaphone or NYSIIS code (sounds alike).
- Every required token >= threshold (default 0.90) -> MATCH (no spelling asked). 0.90 keeps
  "Parker" from passing for "Barker" (0.89) and "Sharma" for "Sharon" (0.87).
- Caller gave fewer words than required -> INCOMPLETE (ask for full name).
- Otherwise -> SPELL, with `weak` listing the record's tokens to spell.
"""

from __future__ import annotations

import re
import unicodedata
from enum import StrEnum

import jellyfish
from pydantic import BaseModel

HONORIFICS = {"mr", "mrs", "ms", "miss", "dr", "mister", "sir", "madam"}
PHONETIC_SCORE = 0.90
PREFIX_EXTENSION_CAP = 0.80


class NameVerdict(StrEnum):
    MATCH = "match"
    SPELL = "spell"
    INCOMPLETE = "incomplete"


class NameResult(BaseModel):
    verdict: NameVerdict
    score: float  # lowest required-token similarity (0 when incomplete)
    weak: list[str] = []  # record tokens (as written in the record) that need spelling


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch)).lower()


def tokens(name: str) -> list[str]:
    cleaned = re.sub(r"[^a-z\s]", " ", _fold(name).replace("'", ""))
    return [t for t in cleaned.split() if t and t not in HONORIFICS]


def token_similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    score = jellyfish.jaro_winkler_similarity(a, b)
    ma, mb = jellyfish.metaphone(a), jellyfish.metaphone(b)
    na, nb = jellyfish.nysiis(a), jellyfish.nysiis(b)
    if (len(ma) >= 2 and ma == mb) or (len(na) >= 3 and na == nb):
        return max(score, PHONETIC_SCORE)
    short, long_ = sorted((a, b), key=len)
    if long_.startswith(short) and len(long_) - len(short) >= 3:
        # Jaro-Winkler rewards a shared prefix: "priya" vs "priyanka" scores 0.93 but is a
        # different name. A much longer name that only extends the record is not a match.
        score = min(score, PREFIX_EXTENSION_CAP)
    return score


def match_name(expected: str, heard: str, threshold: float = 0.90) -> NameResult:
    exp_original = [t for t in re.split(r"\s+", expected.strip()) if t]
    exp = tokens(expected)
    got = tokens(heard)
    if not exp:
        raise ValueError("expected name is empty")
    required_idx = [0] if len(exp) == 1 else [0, len(exp) - 1]
    if len(got) < len(required_idx):
        return NameResult(verdict=NameVerdict.INCOMPLETE, score=0.0, weak=[])

    unused = list(got)
    sims: list[tuple[int, float]] = []
    for i in required_idx:
        best_j, best = max(
            ((j, token_similarity(exp[i], g)) for j, g in enumerate(unused)), key=lambda p: p[1]
        )
        unused.pop(best_j)
        sims.append((i, best))

    score = min(s for _, s in sims)
    # map folded tokens back to the record's own spelling for the spelling prompt
    original = [t for t in exp_original if tokens(t)]
    weak = [original[i] if i < len(original) else exp[i] for i, s in sims if s < threshold]
    verdict = NameVerdict.MATCH if score >= threshold else NameVerdict.SPELL
    return NameResult(verdict=verdict, score=round(score, 3), weak=weak)


def letters(text: str) -> str:
    return re.sub(r"[^a-z]", "", _fold(text))


def match_spelled(expected: str, spelled: str) -> bool:
    """Spelled letters ("S H A R M A", "s-h-a-r-m-a") equal the record, ignoring case and gaps."""
    return bool(letters(expected)) and letters(expected) == letters(spelled)
