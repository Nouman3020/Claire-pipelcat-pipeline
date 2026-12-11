"""Up to three ID attempts. TPV360 is the judge; this module only ranks them.

Confusion sets are ordered so the first swap is stable. A character may move
only within a set it belongs to, so ``8`` may become ``A`` (first) or ``H``.
``D`` becomes ``B`` first. Sets: {B,C,D,E,G,P,T,V,Z}, {M,N}, {F,S,X},
{A,J,K,8}, {I,Y,1}, {O,0}, {U,Q,2}, {H,8}.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from claire.runtime.ids import normalize_spoken_id

# Documented order. The first other member is the first swap tried.
CONFUSION_SETS: tuple[tuple[str, ...], ...] = (
    ("B", "C", "D", "E", "G", "P", "T", "V", "Z"),
    ("M", "N"),
    ("F", "S", "X"),
    ("A", "J", "K", "8"),
    ("I", "Y", "1"),
    ("O", "0"),
    ("U", "Q", "2"),
    ("H", "8"),
)
_SOURCE_RANK = {"nova": 0, "flux": 1}
_LOW_CONFIDENCE = 0.6
_RUN_MIN = 3


@dataclass(frozen=True)
class IdCandidate:
    value: str
    confidence: float
    source: str


@dataclass(frozen=True)
class IdAttempt:
    """One TPV check. ``variant`` is none, run_plus, run_minus, or letter_swap."""

    value: str
    variant: str


@dataclass(frozen=True)
class HoldDecision:
    action: str
    value: str


@dataclass
class LeadBuffer:
    """Lead Reference pieces, in the order the caller said them."""

    parts: list[str] = field(default_factory=list)
    kept: bool = False
    last_at: float | None = None

    def add(
        self,
        piece: str,
        now: float,
        *,
        expected: int | None,
        minimum: int,
        hold_s: float = 1.5,
    ) -> HoldDecision:
        if (
            self.parts
            and self.last_at is not None
            and not self.kept
            and now - self.last_at > hold_s
        ):
            self.parts = []
        if piece:
            self.parts.append(piece)
        self.last_at = now
        joined = "".join(self.parts)
        if lead_needs_hold(joined, minimum=minimum, expected=expected):
            return HoldDecision("hold", joined)
        self.parts = []
        self.kept = False
        self.last_at = None
        return HoldDecision("ready", joined)


def lead_needs_hold(value: str, *, minimum: int, expected: int | None) -> bool:
    """Hold only while a lead is short of its known length, or below the minimum."""
    if expected is not None and len(value) < expected:
        return True
    return len(value) < minimum


def retry_candidates(
    new_values: list[str],
    previous: str | None,
    *,
    limit: int = 3,
) -> list[str]:
    """New values first, then previous+new. Never more than `limit`."""
    ordered: list[str] = []
    for value in new_values:
        if value and value not in ordered:
            ordered.append(value)
    if previous:
        for value in list(ordered):
            combined = previous + value
            if combined not in ordered:
                ordered.append(combined)
    return ordered[:limit]


def continuation_piece(previous: str, candidate: str) -> str:
    """Drop a re-hear of digits already joined. A later chunk must not replace them."""
    if not previous or not candidate:
        return candidate
    if candidate.startswith(previous):
        return candidate[len(previous) :]
    if candidate in previous:
        return ""
    return candidate


def build_candidates(
    *,
    kind: str,
    nova_text: str,
    nova_confidence: float,
    flux_text: str,
    flux_confidence: float,
    nova_late: bool = False,
) -> list[IdCandidate]:
    """Distinct recognizer values, highest mean confidence first. No swaps here."""
    found: dict[str, IdCandidate] = {}
    incoming = []
    if not nova_late:
        incoming.append(("nova", nova_text, nova_confidence))
    incoming.append(("flux", flux_text, flux_confidence))
    for source, text, confidence in incoming:
        value = normalize_spoken_id(text, kind)
        if not value:
            continue
        current = found.get(value)
        if current is None or _beats(confidence, source, current):
            found[value] = IdCandidate(value, confidence, source)
    ranked = sorted(
        found.values(),
        key=lambda item: (-item.confidence, _SOURCE_RANK[item.source]),
    )
    return ranked[:3]


def ordered_attempts(
    kind: str,
    bases: list[str],
    *,
    flux: str = "",
    nova: str = "",
    flux_confidence: list[float] | None = None,
    nova_confidence: list[float] | None = None,
    rejected: set[str] | None = None,
    keep: Callable[[str], bool] | None = None,
    limit: int = 3,
) -> list[IdAttempt]:
    """Bases, then run +1/-1, then letter swaps. At most ``limit``, never a rejected value.

    A confident short digit run still gets run variants. Letter swaps are skipped
    when every aligned score is at least 0.9 and the two recognizers agree.
    A single mean, with no per-character scores, does not open every character.
    A value that is also a base is labeled ``none``, even when a run or letter
    variant of another base produces the same string.
    """
    blocked = rejected or set()
    allowed = keep or (lambda _value: True)
    flux_scores = flux_confidence or []
    nova_scores = nova_confidence or []
    chosen: list[IdAttempt] = []
    seen: set[str] = set()
    base_values = {value for value in bases if value}

    def add(value: str, variant: str) -> None:
        if not value or value in blocked or not allowed(value):
            return
        if value in base_values:
            variant = "none"
        if value in seen:
            if variant == "none":
                for index, item in enumerate(chosen):
                    if item.value == value and item.variant != "none":
                        chosen[index] = IdAttempt(value, "none")
            return
        if len(chosen) >= limit:
            return
        seen.add(value)
        chosen.append(IdAttempt(value, variant))

    distinct = [value for value in bases if value]
    for value in distinct:
        add(value, "none")
    for value in distinct:
        add(_run_variant(value, 1), "run_plus")
        add(_run_variant(value, -1), "run_minus")
    if len(chosen) < limit:
        for _score, _pos, _base, _target, swapped in _letter_swaps(
            kind,
            distinct,
            flux,
            nova,
            flux_scores,
            nova_scores,
        ):
            add(swapped, "letter_swap")
            if len(chosen) >= limit:
                break
    return chosen


def _beats(confidence: float, source: str, current: IdCandidate) -> bool:
    return (confidence, -_SOURCE_RANK[source]) > (
        current.confidence,
        -_SOURCE_RANK[current.source],
    )


def _run_variant(value: str, delta: int) -> str:
    found = _longest_run(value)
    if found is None:
        return ""
    start, length = found
    new_length = length + delta
    if new_length < 1:
        return ""
    digit = value[start]
    return value[:start] + digit * new_length + value[start + length :]


def _longest_run(value: str) -> tuple[int, int] | None:
    """Start and length of the longest digit run of at least 3. Rightmost wins a tie."""
    best: tuple[int, int] | None = None
    index = 0
    while index < len(value):
        if not value[index].isdigit():
            index += 1
            continue
        end = index + 1
        while end < len(value) and value[end] == value[index]:
            end += 1
        length = end - index
        if length >= _RUN_MIN and (best is None or length >= best[1]):
            best = (index, length)
        index = end
    return best


def _letter_swaps(
    kind: str,
    bases: list[str],
    flux: str,
    nova: str,
    flux_scores: list[float],
    nova_scores: list[float],
) -> list[tuple[float, int, int, int, str]]:
    ranked: list[tuple[float, int, int, int, str]] = []
    for base_index, value in enumerate(bases):
        if not _may_swap(kind, value):
            continue
        scores = _scores_for(value, flux, nova, flux_scores, nova_scores)
        other = _other_recognizer(value, flux, nova)
        for position, char in enumerate(value):
            score = scores[position] if position < len(scores) else None
            disagree = bool(other) and position < len(other) and other[position] != char
            low = score is not None and score < _LOW_CONFIDENCE
            if not low and not disagree:
                continue
            rank_score = score if score is not None else 1.0
            for target_index, target in enumerate(_swap_targets(char)):
                swapped = value[:position] + target + value[position + 1 :]
                ranked.append((rank_score, position, base_index, target_index, swapped))
    ranked.sort()
    return ranked


def _may_swap(kind: str, value: str) -> bool:
    if kind == "agent":
        return True
    return kind == "lead" and any(char.isalpha() for char in value)


def _scores_for(
    value: str,
    flux: str,
    nova: str,
    flux_scores: list[float],
    nova_scores: list[float],
) -> list[float]:
    chosen: list[list[float]] = []
    if value == flux and len(flux_scores) == len(value):
        chosen.append(flux_scores)
    if value == nova and len(nova_scores) == len(value):
        chosen.append(nova_scores)
    if not chosen:
        return []
    if len(chosen) == 1:
        return chosen[0]
    return [min(pair) for pair in zip(*chosen, strict=True)]


def _other_recognizer(value: str, flux: str, nova: str) -> str:
    if value == flux and nova and nova != flux:
        return nova
    if value == nova and flux and flux != nova:
        return flux
    return ""


def _swap_targets(char: str) -> list[str]:
    targets: list[str] = []
    for group in CONFUSION_SETS:
        if char not in group:
            continue
        for other in group:
            if other != char and other not in targets:
                targets.append(other)
    return targets
