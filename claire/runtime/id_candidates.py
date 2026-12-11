"""Up to three ID candidates. TPV360 is the judge; this module only ranks them."""

from __future__ import annotations

from dataclasses import dataclass, field

from claire.runtime.ids import normalize_spoken_id

# First character only. Agent IDs are the field where 8/A and 0/O are confused.
_SWAPS = {"8": "A", "A": "8", "0": "O", "O": "0", "1": "I", "I": "1", "5": "S", "S": "5"}
_SOURCE_RANK = {"nova": 0, "flux": 1, "alternate": 2}


@dataclass(frozen=True)
class IdCandidate:
    value: str
    confidence: float
    source: str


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
    """Distinct values, highest mean confidence first. At most one letter alternate."""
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
    if kind == "agent" and ranked:
        alternate = _alternate(ranked[0].value)
        if alternate and alternate not in found:
            ranked.append(IdCandidate(alternate, ranked[0].confidence, "alternate"))
    return ranked[:3]


def _beats(confidence: float, source: str, current: IdCandidate) -> bool:
    return (confidence, -_SOURCE_RANK[source]) > (
        current.confidence,
        -_SOURCE_RANK[current.source],
    )


def _alternate(value: str) -> str:
    if not value:
        return ""
    swapped = _SWAPS.get(value[0])
    if swapped is None:
        return ""
    return swapped + value[1:]
