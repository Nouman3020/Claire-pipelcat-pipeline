"""Redaction and one structured line per turn. No PI in the emitted text."""

import json
import logging

import pytest
from loguru import logger

from claire.observability import REDACTED, log_turn, redact, setup_logging


@pytest.fixture
def restore_logging() -> None:
    root = logging.getLogger()
    old_handlers = root.handlers[:]
    old_level = root.level
    yield
    logger.remove()
    root.handlers[:] = old_handlers
    root.setLevel(old_level)


def test_redact_emails_phones_digits_and_streets() -> None:
    text = (
        "Email Ada.Lovelace+tag@Example.co.uk, call (415) 555-2671 or 415.555.0199, "
        "id 4155552671, code 1234, ext 123, live at 123 Main Street and 45 Oak Ave."
    )
    masked = redact(text)
    for secret in (
        "Ada.Lovelace+tag@Example.co.uk",
        "415",
        "555-2671",
        "555.0199",
        "4155552671",
        "1234",
        "123 Main Street",
        "45 Oak Ave",
    ):
        assert secret not in masked
    assert "ext 123" in masked
    assert masked.count(REDACTED) >= 5


def test_redact_leaves_ordinary_words() -> None:
    assert redact("No personal data in this sentence.") == "No personal data in this sentence."


def test_other_logger_email_and_phone_are_redacted(
    restore_logging: None, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_logging(level="DEBUG", stderr_is_tty=False)
    logging.getLogger("pipecat.processors.aggregators.llm_response").debug(
        "transcript ada@example.com reached 415-555-0199"
    )
    line = capsys.readouterr().err
    assert "ada@example.com" not in line
    assert "415-555-0199" not in line
    assert REDACTED in line
    assert "pipecat.processors.aggregators.llm_response" in line
    payload = json.loads(line)
    assert payload["record"]["message"] == f"transcript {REDACTED} reached {REDACTED}"


def test_json_when_level_set_and_not_a_tty(
    restore_logging: None, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_logging(level="INFO", stderr_is_tty=False)
    logger.info("hello")
    line = capsys.readouterr().err.strip()
    assert line.startswith("{")
    assert json.loads(line)["record"]["level"]["name"] == "INFO"


def test_plain_text_on_a_tty(restore_logging: None, capsys: pytest.CaptureFixture[str]) -> None:
    setup_logging(level="INFO", stderr_is_tty=True)
    logger.info("user@example.com")
    text = capsys.readouterr().err
    assert not text.lstrip().startswith("{")
    assert "user@example.com" not in text
    assert REDACTED in text


def test_unset_level_is_not_json(restore_logging: None, capsys: pytest.CaptureFixture[str]) -> None:
    setup_logging(level="", stderr_is_tty=False)
    logger.info("plain")
    assert not capsys.readouterr().err.lstrip().startswith("{")


def test_log_turn_keeps_call_sid_and_redacts_string_metrics(
    restore_logging: None, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_logging(level="INFO", stderr_is_tty=False)
    log_turn(
        "CA4155550199",
        "customer",
        {"llm_ttfb_ms": 1234, "note": "email ada@example.com phone 415-555-0199"},
    )
    lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert len(lines) == 1
    assert "ada@example.com" not in lines[0]
    assert "415-555-0199" not in lines[0]
    extra = json.loads(lines[0])["record"]["extra"]
    assert extra["call_sid"] == "CA4155550199"
    assert extra["stage"] == "customer"
    assert extra["event"] == "turn"
    assert extra["metrics"]["llm_ttfb_ms"] == 1234
    assert "ada@example.com" not in extra["metrics"]["note"]
    assert REDACTED in extra["metrics"]["note"]
