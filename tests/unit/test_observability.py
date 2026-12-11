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


def test_redact_leaves_http_status_line() -> None:
    line = 'HTTP Request: GET https://example.test "HTTP/1.1 200 OK"'
    assert redact(line) == line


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


def test_pretty_is_one_readable_line(
    restore_logging: None, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_logging(level="INFO", log_format="pretty", stderr_is_tty=True)
    logger.info("user@example.com\nsecond")
    text = capsys.readouterr().err
    assert not text.lstrip().startswith("{")
    assert "user@example.com" not in text
    assert REDACTED in text
    assert text.count("\n") == 1


def test_json_is_the_default_format(
    restore_logging: None, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_logging(level="INFO", stderr_is_tty=True)
    logger.info("plain")
    assert capsys.readouterr().err.lstrip().startswith("{")


def test_google_genai_logger_is_warning(restore_logging: None) -> None:
    setup_logging(level="DEBUG", log_format="json", stderr_is_tty=False)
    assert logging.getLogger("google_genai").level == logging.WARNING
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


def test_pretty_prints_bound_extra_fields_except_call_sid(
    restore_logging: None, capsys: pytest.CaptureFixture[str]
) -> None:
    from claire.observability import log_rep_id_diagnostics, log_turn

    class _Settings:
        debug_log_rep_ids = True
        log_level = "DEBUG"
        call_sid = "CA1"

    setup_logging(level="DEBUG", log_format="pretty", stderr_is_tty=False)
    log_turn(
        "CA1",
        "rep",
        {"stt_to_decision_ms": 12, "llm_ms": 0, "tpv_ms": 40, "to_first_audio_ms": 90},
    )
    log_rep_id_diagnostics(
        _Settings(),
        stage="lead_reference",
        nova_transcript="one",
        candidates=["101"],
        accepted="101",
        user_stopped_to_tpv_ms=20,
        brace="{'x'}",
    )
    text = capsys.readouterr().err
    assert "Traceback" not in text
    assert "stt_to_decision_ms=12" in text
    assert "llm_ms=0" in text
    assert "tpv_ms=40" in text
    assert "to_first_audio_ms=90" in text
    assert "nova_transcript=one" in text
    assert "candidates=['101']" in text
    assert "accepted=101" in text
    assert "user_stopped_to_tpv_ms=20" in text
    assert "call_sid=" not in text
    assert "CA1" not in text


def test_pretty_braces_and_simulated_turn_log_no_exception(
    restore_logging: None, capsys: pytest.CaptureFixture[str]
) -> None:
    from claire.observability import log_voice

    setup_logging(level="DEBUG", log_format="pretty", stderr_is_tty=True)
    logger.debug("Twilio start {'stream_id'}")
    log_voice("CA1", "user_started")
    log_voice("CA1", "transcript", chars=27)
    log_voice("CA1", "user_turn_completed")
    log_voice("CA1", "llm_run", node="lead_reference")
    log_voice("CA1", "tool", name="submit_lead_reference")
    text = capsys.readouterr().err
    assert "Traceback" not in text
    assert "End of logging error" not in text
    assert "stream_id" in text
    assert "llm_run" in text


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
