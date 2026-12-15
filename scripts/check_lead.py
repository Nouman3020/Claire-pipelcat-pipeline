"""Before a test call: is this lead usable, and do its copies of each customer detail agree?

A lead edited in the TPV backend can keep stale copies (the full name changed, the first/last
fields not). Claire verifies the full name as shown and the address parts; this lists where the
copies differ so the lead can be fixed before calling. Prints tag names and agree/differ only:
never a value, so it is safe on any lead.

    uv run python scripts/check_lead.py --client 161 --agent A1309 --lead 1010000000228
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

import httpx
from redis.asyncio import Redis

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from claire.config import ConfigurationError, Settings  # noqa: E402
from claire.domain.models import IdentityKind, LeadScript  # noqa: E402
from claire.matching.address import PARTS, _words, address_from_parts, norm_state  # noqa: E402
from claire.matching.identity import normalize_email, phone_digits  # noqa: E402
from claire.matching.name import tokens  # noqa: E402
from claire.script.loader import ScriptPreflightError, _identity_of, load_lead  # noqa: E402
from claire.speech import alnum  # noqa: E402
from claire.tpv.ack import TPVUncertain  # noqa: E402
from claire.tpv.client import TPV360Client  # noqa: E402
from claire.tpv.receipts import ReceiptConflict, ReceiptInFlight, ReceiptStore  # noqa: E402

_SAME = {
    IdentityKind.EMAIL: normalize_email,
    IdentityKind.PHONE: lambda v: phone_digits(v)[-10:],
    IdentityKind.ACCOUNT_NUMBER: lambda v: alnum(v).upper(),
    IdentityKind.NAME: lambda v: " ".join(tokens(v)),
    IdentityKind.DOB: lambda v: alnum(v),
}


def lead_report(script: LeadScript) -> list[str]:
    """One line per identity check, then a WARNING line for every copy that disagrees."""
    lines = [f"questions: {len(script.questions)}"]
    warnings: list[str] = []
    for q in script.questions:
        if q.identity is None or not q.identity_tag:
            continue
        kind = q.identity
        tags = script.enrollment.get(q.lead_id, {})
        used = tags.get(q.identity_tag)
        editable = " (editable)" if q.is_editable else ""
        if used is None or not (used.value.strip() or used.parts):
            warnings.append(f"WARNING {q.key} {kind.value}: no value in {q.identity_tag}")
            continue
        lines.append(f"{q.key} {kind.value}: checked against {q.identity_tag}{editable}")
        if kind is IdentityKind.NAME:
            warnings += _name_warnings(q.key, q.identity_tag, used.value, used.parts, tags)
        elif kind is IdentityKind.ADDRESS:
            warnings += _address_warnings(q.key, q.identity_tag, used.value, used.parts)
        # Another top-level tag of the same kind with a different value.
        same = _SAME.get(kind)
        for tag, item in tags.items():
            if tag == q.identity_tag or "->" in tag or not item.value.strip():
                continue
            if _identity_of(f"{tag} {item.label}") != kind or same is None:
                continue
            if kind is IdentityKind.NAME and not {"first_name", "last_name"} & set(item.parts):
                continue  # "[NAME KEY]" and the like are not a person's name
            if same(item.value) != same(used.value):
                warnings.append(
                    f"WARNING {q.key} {kind.value}: {tag} differs from {q.identity_tag}"
                )
    return lines + (warnings or ["all copies agree"])


def _name_warnings(key: str, tag: str, value: str, parts: dict[str, str], tags) -> list[str]:
    out: list[str] = []
    shown = tokens(value)
    first, last = tokens(parts.get("first_name", "")), tokens(parts.get("last_name", ""))
    if shown and (first or last) and (first + last) != [shown[0], shown[-1]][: len(shown)]:
        out.append(
            f"WARNING {key} name: the full name and the first/last name fields of {tag} differ"
            " (Claire uses the full name)"
        )
    shown_words = set(shown)
    for sub, item in tags.items():
        if sub.startswith(tag.rstrip("]") + " ->") and not set(tokens(item.value)) <= shown_words:
            out.append(f"WARNING {key} name: {sub} differs from the full name")
    return out


def _address_warnings(key: str, tag: str, value: str, parts: dict[str, str]) -> list[str]:
    """Each address field (street, city, county, state, ZIP) must appear in the address as
    shown. The state may be shown as its name or its code."""
    if not value.strip() or not parts:
        return []
    shown = set(_words(value))
    fields = address_from_parts(parts)
    differ = []
    for part in PARTS:
        field = getattr(fields, part)
        if not field:
            continue
        words = set(_words(field))
        if part == "state":
            code = norm_state(field)
            words = {code.lower()} if code and code.lower() in shown else words
        if not words <= shown:
            differ.append(part)
    if not differ:
        return []
    return [
        f"WARNING {key} address: {tag} shows a different {', '.join(differ)} than its fields"
        " (Claire uses the fields)"
    ]


async def _run(settings: Settings, args: argparse.Namespace) -> tuple[int, list[str]]:
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        receipts = ReceiptStore(
            redis,
            ttl_seconds=settings.redis_call_ttl_seconds,
            wait_timeout=settings.tpv360_timeout_seconds,
        )
        async with httpx.AsyncClient(
            timeout=settings.tpv360_timeout_seconds, follow_redirects=False
        ) as http:
            call = TPV360Client(settings, http, receipts).for_call(f"CA_CHECK_{int(time.time())}")
            try:
                body = await call.validate_lead(args.client, args.agent, args.lead)
            except (TPVUncertain, ReceiptConflict, ReceiptInFlight):
                return 1, ["validate-lead: uncertain, try again"]
        if body.get("isValid") is not True:
            return 1, ["validate-lead: not valid (used up, or wrong client/agent)"]
        try:
            script = load_lead(body)
        except ScriptPreflightError as exc:
            return 1, ["validate-lead: valid", f"script problem: {exc}"]
        return 0, ["validate-lead: valid", *lead_report(script)]
    finally:
        await redis.aclose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a lead before a test call")
    parser.add_argument("--client", type=int, required=True)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--lead", required=True)
    args = parser.parse_args(argv)
    try:
        settings = Settings()
    except ConfigurationError:
        print("configuration error")
        return 2
    code, lines = asyncio.run(_run(settings, args))
    for line in lines:
        print(line)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
