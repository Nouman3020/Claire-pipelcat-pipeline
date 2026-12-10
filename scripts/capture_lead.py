"""Capture a redacted validate-lead response from the TPV360 dev server.

Prints status lines only. Never prints response bodies, secrets, or receipt keys.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
import random
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from redis.asyncio import Redis

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from claire.config import ConfigurationError, Settings  # noqa: E402
from claire.tpv.ack import TPVUncertain  # noqa: E402
from claire.tpv.client import TPV360Client  # noqa: E402
from claire.tpv.receipts import ReceiptConflict, ReceiptInFlight, ReceiptStore  # noqa: E402

_META_KEYS = frozenset({"label", "meta_key", "metakey", "tag", "field_id", "fieldid"})


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Capture a redacted validate-lead response")
    parser.add_argument("--client", type=int, required=True)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--lead", required=True)
    return parser.parse_args(argv)


def _missing(settings: Settings) -> list[str]:
    missing: list[str] = []
    if not settings.tpv360_base_url.strip():
        missing.append("TPV360_BASE_URL")
    if not settings.tpv360_api_key.get_secret_value().strip():
        missing.append("TPV360_API_KEY")
    if not settings.tpv360_secret.get_secret_value().strip():
        missing.append("TPV360_SECRET")
    if not settings.redis_url.strip():
        missing.append("REDIS_URL")
    return missing


def same_shape(value: str) -> str:
    """Fake of the same length, with letters, digits, and punctuation kept in place."""
    seed = int(hashlib.sha256(value.encode("utf-8")).hexdigest()[:8], 16)
    rng = random.Random(seed)
    chars: list[str] = []
    for char in value:
        if char.isdigit():
            chars.append(str(rng.randrange(10)))
        elif char.isupper():
            chars.append(chr(ord("A") + rng.randrange(26)))
        elif char.islower():
            chars.append(chr(ord("a") + rng.randrange(26)))
        else:
            chars.append(char)
    fake = "".join(chars)
    if fake == value:
        fake = _nudge(value, rng)
    return fake


def _nudge(value: str, rng: random.Random) -> str:
    chars = list(value)
    for index, char in enumerate(chars):
        if char.isdigit():
            chars[index] = str((int(char) + 1 + rng.randrange(9)) % 10)
            return "".join(chars)
        if char.isupper():
            chars[index] = chr(ord("A") + (ord(char) - ord("A") + 1 + rng.randrange(25)) % 26)
            return "".join(chars)
        if char.islower():
            chars[index] = chr(ord("a") + (ord(char) - ord("a") + 1 + rng.randrange(25)) % 26)
            return "".join(chars)
    return value


def _add(replacements: dict[str, str], value: str) -> None:
    for item in (value, value.strip()):
        if item and item not in replacements:
            replacements[item] = same_shape(item)


def _is_name_key(key: str) -> bool:
    lowered = key.lower()
    if "filename" in lowered or "namespace" in lowered:
        return False
    compact = lowered.replace("_", "").replace("-", "")
    return compact == "name" or compact.endswith("name")


def _collect_enrollment(node: Any, replacements: dict[str, str]) -> None:
    if isinstance(node, dict):
        for key, child in node.items():
            if isinstance(child, str) and key.lower().replace("-", "_") not in _META_KEYS:
                _add(replacements, child)
            else:
                _collect_enrollment(child, replacements)
    elif isinstance(node, list):
        for child in node:
            _collect_enrollment(child, replacements)


def _collect(node: Any, replacements: dict[str, str], parent_key: str = "") -> None:
    if isinstance(node, dict):
        if parent_key == "enrollment_tags":
            _collect_enrollment(node, replacements)
        label = node.get("label")
        value = node.get("value")
        if isinstance(label, str) and "name" in label.lower() and isinstance(value, str):
            _add(replacements, value)
        for key, value in node.items():
            if isinstance(value, str) and _is_name_key(key):
                _add(replacements, value)
            else:
                _collect(value, replacements, key)
    elif isinstance(node, list):
        for item in node:
            _collect(item, replacements, parent_key)


def _apply(node: Any, ordered: list[str], replacements: dict[str, str]) -> Any:
    if isinstance(node, str):
        updated = node
        for original in ordered:
            if len(original) < 3 and original != updated:
                continue
            updated = updated.replace(original, replacements[original])
        return updated
    if isinstance(node, dict):
        return {key: _apply(value, ordered, replacements) for key, value in node.items()}
    if isinstance(node, list):
        return [_apply(item, ordered, replacements) for item in node]
    return node


def redact_captured(payload: dict[str, Any]) -> dict[str, Any]:
    """Replace enrollment values and names with same-shape fakes, including copies."""
    replacements: dict[str, str] = {}
    _collect(payload, replacements)
    if not replacements:
        return copy.deepcopy(payload)
    ordered = sorted(replacements, key=len, reverse=True)
    return _apply(copy.deepcopy(payload), ordered, replacements)


def next_capture_path(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    numbers: list[int] = []
    for path in directory.glob("validate_lead_*.json"):
        suffix = path.stem.removeprefix("validate_lead_")
        if suffix.isdigit():
            numbers.append(int(suffix))
    return directory / f"validate_lead_{max(numbers, default=0) + 1}.json"


def capture_dir() -> Path:
    return _ROOT / "tests" / "fixtures" / "captured"


async def capture(
    *,
    settings: Settings,
    http: httpx.AsyncClient,
    receipts: ReceiptStore,
    client_id: int,
    agent_id: str,
    lead_reference: str,
    call_sid: str,
) -> tuple[int, list[str], dict[str, Any] | None]:
    """Call validate-client, -agent, and -lead. Return status lines and a redacted body."""
    call = TPV360Client(settings, http, receipts).for_call(call_sid)
    lines: list[str] = []
    try:
        client_ok = await call.validate_client(client_id)
    except (TPVUncertain, ReceiptConflict, ReceiptInFlight):
        lines.append("validate-client: uncertain")
        return 1, lines, None
    if not client_ok:
        lines.append("validate-client: not valid")
        return 1, lines, None
    lines.append("validate-client: valid")

    try:
        agent_ok = await call.validate_agent(client_id, agent_id)
    except (TPVUncertain, ReceiptConflict, ReceiptInFlight):
        lines.append("validate-agent: uncertain")
        return 1, lines, None
    if not agent_ok:
        lines.append("validate-agent: not valid")
        return 1, lines, None
    lines.append("validate-agent: valid")

    try:
        lead = await call.validate_lead(client_id, agent_id, lead_reference)
    except (TPVUncertain, ReceiptConflict, ReceiptInFlight):
        lines.append("validate-lead: uncertain")
        return 1, lines, None
    if lead.get("isValid") is not True:
        lines.append("validate-lead: not valid")
        return 1, lines, None
    lines.append("validate-lead: valid")
    return 0, lines, redact_captured(lead)


async def _run(settings: Settings, args: argparse.Namespace) -> tuple[int, list[str]]:
    call_sid = f"CA_CAPTURE_{int(time.time())}"
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        receipts = ReceiptStore(
            redis,
            ttl_seconds=settings.redis_call_ttl_seconds,
            wait_timeout=settings.tpv360_timeout_seconds,
        )
        async with httpx.AsyncClient(
            timeout=settings.tpv360_timeout_seconds,
            follow_redirects=False,
        ) as http:
            code, lines, body = await capture(
                settings=settings,
                http=http,
                receipts=receipts,
                client_id=args.client,
                agent_id=args.agent,
                lead_reference=args.lead,
                call_sid=call_sid,
            )
        if body is not None:
            path = next_capture_path(capture_dir())
            path.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
            lines.append(f"wrote {path.relative_to(_ROOT).as_posix()}")
        return code, lines
    finally:
        await redis.aclose()


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    try:
        settings = Settings()
    except ConfigurationError:
        print("configuration error")
        return 2
    missing = _missing(settings)
    if missing:
        print("missing configuration: " + ", ".join(missing))
        return 2
    code, lines = asyncio.run(_run(settings, args))
    for line in lines:
        print(line)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
