"""Capture a redacted validate-lead response from the TPV360 dev server.

Prints status lines only. Never prints response bodies, secrets, or receipt keys.
"""

from __future__ import annotations

import argparse
import asyncio
import json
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
from claire.tpv.redact import leftover_paths, redact_captured, residual_line  # noqa: E402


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
    redacted = redact_captured(lead)
    paths = leftover_paths(lead, redacted)
    if paths:
        lines.append(residual_line(paths))
        return 1, lines, None
    return 0, lines, redacted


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
