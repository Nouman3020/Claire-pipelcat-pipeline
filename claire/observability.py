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
_STREET = re.compile(
    r"\b\d{1,6}\s+[A-Za-z0-9][A-Za-z0-9'.-]*(?:\s+[A-Za-z0-9][A-Za-z0-9'.-]*){0,5}\b"
)
_DIGITS = re.compile(r"\d{4,}")

_TEXT_FORMAT = "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name} | {message}"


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


def setup_logging(level: str | None = None, *, stderr_is_tty: bool | None = None) -> None:
    """Install the redacting patcher. JSON lines when LOG_LEVEL is set and stderr is not a TTY."""
    if level is None:
        from claire.config import get_settings

        level = get_settings().log_level
    configured = bool(level and str(level).strip())
    sink_level = str(level).strip().upper() if configured else "INFO"
    is_tty = sys.stderr.isatty() if stderr_is_tty is None else stderr_is_tty
    use_json = configured and not is_tty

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
        sink_kwargs["format"] = _TEXT_FORMAT
    logger.add(sys.stderr, **sink_kwargs)
    _intercept_stdlib()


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


def log_turn(call_sid: str, stage: str, metrics: dict[str, Any]) -> None:
    """One structured latency line. call_sid is not passed through redact()."""
    logger.bind(
        call_sid=call_sid,
        stage=stage,
        event="turn",
        metrics=_safe_metric(metrics),
    ).info("turn")
