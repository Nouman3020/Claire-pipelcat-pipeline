"""Logging that never writes PI. Call setup_logging() once at process start."""

from __future__ import annotations

import logging
import re
import sys
from typing import Any

from loguru import logger

REDACTED = "[REDACTED]"

_EMAIL = re.compile(
    r"(?i)(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"
    r"(?![A-Za-z0-9.\-])"
)
# Phones and other formatted numbers (10-digit, +country, parenthesized, local).
_PHONE = re.compile(
    r"(?<!\w)(?:\+\d{1,3}[\s.\-]?)?(?:\(\d{3}\)[\s.\-]?|\d{3}[\s.\-])\d{3}[\s.\-]?\d{4}(?!\w)"
    r"|(?<!\w)\+\d[\d\s().\-]{8,}\d(?!\w)"
)
# A street starts with a number that is not an HTTP version or status, then a word.
_STREET = re.compile(
    r"(?<![\w./])(?<!HTTP/\d\.\d )(?<!HTTP/\d )"
    r"\d{1,6}\s+[A-Za-z][A-Za-z0-9'.-]*(?:\s+[A-Za-z0-9][A-Za-z0-9'.-]*){0,5}\b"
)
_DIGITS = re.compile(r"\d{4,}")


def redact(text: str) -> str:
    """Mask emails, phone numbers, 4+ digit runs, and street-like number-plus-words."""
    masked = _EMAIL.sub(REDACTED, text)
    masked = _PHONE.sub(REDACTED, masked)
    masked = _STREET.sub(REDACTED, masked)
    return _DIGITS.sub(REDACTED, masked)


def _redact_record(record: dict[str, Any]) -> None:
    """Redact the message only. Structured fields such as call_sid are left as bound."""
    record["message"] = redact(str(record["message"]))


class _InterceptHandler(logging.Handler):
    """Forward stdlib logs into loguru so the same patcher redacts them.

    Pipecat itself logs with loguru, so the patcher covers those lines directly.
    """

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        frame = logging.currentframe()
        depth = 2
        while frame is not None and frame.f_code.co_filename == logging.__file__:
            frame = frame.f_back
            depth += 1
        logger.patch(lambda item, name=record.name: item.update(name=name)).opt(
            depth=depth,
            exception=record.exc_info,
        ).log(level, record.getMessage())


def _intercept_stdlib() -> None:
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(_InterceptHandler())
    root.setLevel(logging.NOTSET)


def setup_logging(
    level: str | None = None,
    *,
    log_format: str | None = None,
    stderr_is_tty: bool | None = None,
) -> None:
    """Install the redacting sink. ``json`` is one JSON line; ``pretty`` is one readable line.

    A call with no arguments loads both from settings. A call that passes either
    argument does not read settings, so tests never open ``.env``.
    """
    if level is None and log_format is None:
        from claire.config import get_settings

        settings = get_settings()
        level = settings.log_level
        log_format = settings.log_format
    elif level is None:
        level = "INFO"
    elif log_format is None:
        log_format = "json"
    sink_level = str(level).strip().upper() if level and str(level).strip() else "INFO"
    chosen = str(log_format or "json").strip().lower()
    use_json = chosen != "pretty"
    is_tty = sys.stderr.isatty() if stderr_is_tty is None else stderr_is_tty

    logger.remove()
    logger.configure(patcher=_redact_record)
    sink_kwargs: dict[str, Any] = {
        "level": sink_level,
        "serialize": use_json,
        "colorize": is_tty and not use_json,
        "diagnose": False,
        "backtrace": False,
        "enqueue": False,
    }
    if not use_json:
        sink_kwargs["format"] = _pretty_line
    logger.add(sys.stderr, **sink_kwargs)
    _intercept_stdlib()
    _quiet_libraries()


def _pretty_value(value: object) -> str:
    text = str(value).replace("\n", " ")
    return text.replace("{", "{{").replace("}", "}}")


def _pretty_extra(record: dict[str, Any]) -> str:
    """Bound fields as key=value. call_sid stays out of the line. One dict level is flattened."""
    extra = record.get("extra")
    if not isinstance(extra, dict):
        return ""
    parts: list[str] = []
    for key, value in extra.items():
        if key == "call_sid":
            continue
        if isinstance(value, dict):
            parts.extend(f"{inner}={_pretty_value(item)}" for inner, item in value.items())
        else:
            parts.append(f"{key}={_pretty_value(value)}")
    return " ".join(parts)


def _pretty_line(record: dict[str, Any]) -> str:
    """One readable line. Newlines in the message would split an event across lines."""
    # Loguru format_map's this string. A message like "{'stream_id'}" must not
    # be treated as a format field. Escape only the message, not the time token.
    message = str(record["message"]).replace("\n", " ").replace("{", "{{").replace("}", "}}")
    extra = _pretty_extra(record)
    if extra:
        message = f"{message} {extra}"
    time = record["time"]
    level = record["level"].name
    name = record["name"]
    return f"{time:YYYY-MM-DD HH:mm:ss.SSS} | {level:<8} | {name} | {message}\n"


def _quiet_libraries() -> None:
    """Keep library loggers off request bodies and HTTP status lines.

    google-genai logs request payloads at INFO. httpx logs
    ``HTTP Request: ... "HTTP/1.1 200 OK"`` at INFO (`httpx/_client.py`);
    httpcore logs the same exchange separately.
    """
    for name in ("google_genai", "google.genai", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def _safe_metric(value: object) -> object:
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {str(key): _safe_metric(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_metric(item) for item in value]
    return redact(str(value))


_REP_ID_STAGES = frozenset({"opening", "client_id", "agent_id", "lead_reference"})


def log_rep_id_diagnostics(settings: Any, *, stage: str, **fields: object) -> None:
    """Dev-only ID transcripts. Off unless the flag and DEBUG are both set.

    Bound as structured extra so the message redactor does not hide the digits
    the developer asked to see. Never called for the customer stage.
    """
    if not getattr(settings, "debug_log_rep_ids", False):
        return
    if str(getattr(settings, "log_level", "")).upper() != "DEBUG":
        return
    if stage not in _REP_ID_STAGES:
        return
    call_sid = getattr(settings, "call_sid", "")
    logger.bind(call_sid=call_sid if isinstance(call_sid, str) else "", rep_id=fields).debug(
        "rep_id_diagnostics"
    )


def log_voice(call_sid: str, event: str, **fields: object) -> None:
    """DEBUG voice diagnostic. Callers must not pass words, IDs, or response bodies."""
    safe = _safe_metric(fields)
    pairs = safe.items() if isinstance(safe, dict) else ()
    detail = " ".join(f"{key}={value}" for key, value in pairs)
    logger.bind(call_sid=call_sid, event=event, voice=safe).debug(
        event if not detail else f"{event} {detail}"
    )


def log_turn(call_sid: str, stage: str, metrics: dict[str, Any]) -> None:
    """One structured latency line. call_sid is not passed through redact()."""
    logger.bind(
        call_sid=call_sid,
        stage=stage,
        event="turn",
        metrics=_safe_metric(metrics),
    ).info("turn")
