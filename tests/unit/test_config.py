"""Settings parsing. Every Settings() call passes _env_file=None so .env is never read."""

import os
from pathlib import Path

import pytest

from claire.config import (
    ConfigurationError,
    Settings,
    disposition_policy,
    engine_settings,
    get_settings,
    missing_required,
)
from claire.domain.models import IdentityKind
from claire.script.engine import EngineSettings
from claire.script.loader import DispositionPolicy

_SECRET_ENV = {
    "NGROK_AUTHTOKEN": "canary-ngrok-token",
    "TWILIO_AUTH_TOKEN": "canary-twilio-token",
    "TPV360_API_KEY": "canary-tpv-key",
    "TPV360_SECRET": "canary-tpv-secret",
    "DEEPGRAM_API_KEY": "canary-deepgram-key",
    "GOOGLE_API_KEY": "canary-google-key",
    "CARTESIA_API_KEY": "canary-cartesia-key",
}


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    names = {name.upper() for name in Settings.model_fields}
    for key in list(os.environ):
        if key.upper() in names:
            monkeypatch.delenv(key, raising=False)


def _settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    _clear_env(monkeypatch)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None)


def test_defaults_match_env_example(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(monkeypatch)
    assert settings.public_host == ""
    assert settings.tpv360_base_url == "https://newdev.tpv360.com"
    assert settings.tpv360_timeout_seconds == 10
    assert settings.tpv360_call_events_path == "/api/ai-agent/save-call-event"
    assert settings.tpv360_language == "en"
    assert settings.tpv360_call_type == "agent-ai-inbound"
    assert settings.tpv360_disposition_policy_approved is False
    assert settings.tpv360_disposition_policy == {"decline": "", "customerhangup": ""}
    assert settings.google_model == "gemini-3.5-flash-lite"
    assert settings.rep_max_attempts == 3
    assert settings.tpv360_name_confirmation_threshold == 0.90
    assert settings.tpv360_name_cross_check_threshold == 0.80
    assert settings.tpv360_identity_max_attempts == 3
    assert settings.tpv360_identity_max_unclear == 3
    assert settings.address_required_parts == ("street", "state", "zip")
    assert settings.customer_handover_wait_seconds == 30
    assert settings.tpv360_customer_introduction == ""
    assert settings.commit_mode == "finalize"
    assert settings.filler_after_ms == 700
    assert settings.idle_seconds == 8
    assert settings.opening_text.startswith("Hello, this is Claire")
    assert settings.redis_url == "redis://localhost:6379/0"
    assert settings.redis_call_ttl_seconds == 3600
    assert settings.data_dir == Path("./data")
    assert settings.data_retention_days == 30
    assert settings.record_transcripts is False
    assert settings.log_level == "INFO"
    assert settings.log_format == "json"
    assert settings.lead_reference_length is None
    assert settings.debug_log_rep_ids is False
    assert settings.twilio_auth_token.get_secret_value() == ""


def test_env_overrides_json_policy_and_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(
        monkeypatch,
        TPV360_DISPOSITION_POLICY_APPROVED="true",
        TPV360_DISPOSITION_POLICY='{"decline": "Customer declined", "customerhangup": "Hung up"}',
        ADDRESS_REQUIRED_PARTS="Street, State, ZIP",
        TPV360_NAME_CONFIRMATION_THRESHOLD="0.9",
        TPV360_IDENTITY_MAX_UNCLEAR="2",
        TPV360_IDENTITY_MAX_ATTEMPTS="4",
        TPV360_IDENTITY_MAX_TRIES="2",
        TPV360_EDITABLE_IDENTITIES="email, account_number",
        TPV360_CUSTOMER_INTRODUCTION="Please confirm your details.",
        COMMIT_MODE="PROGRESSIVE",
        LOG_LEVEL="debug",
        PUBLIC_HOST="https://claire.example.com/",
        RECORD_TRANSCRIPTS="true",
        DATA_RETENTION_DAYS="14",
    )
    assert settings.tpv360_disposition_policy_approved is True
    assert settings.tpv360_disposition_policy == {
        "decline": "Customer declined",
        "customerhangup": "Hung up",
    }
    assert settings.address_required_parts == ("street", "state", "zip")
    assert settings.commit_mode == "progressive"
    assert settings.record_transcripts is True
    assert settings.data_retention_days == 14
    assert settings.log_level == "DEBUG"
    assert settings.public_host == "claire.example.com"
    policy = disposition_policy(settings)
    assert policy == DispositionPolicy(
        approved=True,
        descriptions={"decline": "Customer declined", "customerhangup": "Hung up"},
    )
    assert engine_settings(settings) == EngineSettings(
        name_threshold=0.9,
        max_unclear=2,
        correction_max_attempts=4,
        identity_max_tries=2,
        editable_kinds=frozenset({IdentityKind.EMAIL, IdentityKind.ACCOUNT_NUMBER}),
        address_required=("street", "state", "zip"),
        introduction="Please confirm your details.",
    )


def test_lead_length_empty_is_unknown_and_id_debug_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unknown = _settings(monkeypatch, LEAD_REFERENCE_LENGTH="", DEBUG_LOG_REP_IDS="false")
    assert unknown.lead_reference_length is None
    assert unknown.debug_log_rep_ids is False
    known = _settings(monkeypatch, LEAD_REFERENCE_LENGTH="13", DEBUG_LOG_REP_IDS="true")
    assert known.lead_reference_length == 13
    assert known.debug_log_rep_ids is True


def test_public_host_strips_scheme_and_trailing_slash(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _settings(monkeypatch, PUBLIC_HOST="http://Host.Example/").public_host == "Host.Example"
    assert _settings(monkeypatch, PUBLIC_HOST="wss://host.example/").public_host == "host.example"
    assert _settings(monkeypatch, PUBLIC_HOST="host.example/").public_host == "host.example"


def test_address_parts_reject_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("ADDRESS_REQUIRED_PARTS", "street,canary-unknown-part")
    with pytest.raises(ConfigurationError) as caught:
        Settings(_env_file=None)
    assert "canary-unknown-part" not in str(caught.value)
    assert "address_required_parts" in str(caught.value)


def test_commit_mode_rejects_unknown_without_echoing_value(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("COMMIT_MODE", "commit-canary-mode")
    with pytest.raises(ConfigurationError) as caught:
        Settings(_env_file=None)
    assert "commit-canary-mode" not in str(caught.value)


def test_invalid_policy_json_does_not_echo_value(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("TPV360_DISPOSITION_POLICY", "policy-canary-not-json")
    with pytest.raises(ConfigurationError) as caught:
        Settings(_env_file=None)
    assert "policy-canary-not-json" not in str(caught.value)


def test_invalid_number_does_not_echo_value(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("FILLER_AFTER_MS", "filler-canary-xyz")
    with pytest.raises(ConfigurationError) as caught:
        Settings(_env_file=None)
    assert "filler-canary-xyz" not in str(caught.value)


def test_formatted_settings_mask_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(monkeypatch, **_SECRET_ENV)
    rendered = f"{settings!s}\n{settings!r}\n{settings.model_dump_json()}"
    for canary in _SECRET_ENV.values():
        assert canary not in rendered
    assert "**********" in settings.model_dump_json()
    assert settings.tpv360_api_key.get_secret_value() == "canary-tpv-key"


def test_missing_required_names_only(monkeypatch: pytest.MonkeyPatch) -> None:
    empty = _settings(monkeypatch, TPV360_BASE_URL="")
    assert missing_required(empty) == [
        "TWILIO_ACCOUNT_SID",
        "TWILIO_AUTH_TOKEN",
        "TPV360_BASE_URL",
        "TPV360_API_KEY",
        "TPV360_SECRET",
        "DEEPGRAM_API_KEY",
        "GOOGLE_API_KEY",
        "CARTESIA_API_KEY",
        "CARTESIA_VOICE_ID",
        "PUBLIC_HOST",
    ]
    # The example default URL is present, so it is not reported as empty.
    assert "TPV360_BASE_URL" not in missing_required(_settings(monkeypatch))
    filled = _settings(
        monkeypatch,
        TWILIO_ACCOUNT_SID="AC-test",
        TWILIO_AUTH_TOKEN="tok-test",
        TPV360_BASE_URL="https://newdev.tpv360.com",
        TPV360_API_KEY="key-test",
        TPV360_SECRET="sec-test",
        DEEPGRAM_API_KEY="dg-test",
        GOOGLE_API_KEY="g-test",
        CARTESIA_API_KEY="c-test",
        CARTESIA_VOICE_ID="voice-test",
        PUBLIC_HOST="https://claire.example/",
    )
    assert missing_required(filled) == []
    assert filled.public_host == "claire.example"


def test_get_settings_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("IDLE_SECONDS", "12")
    created: list[Settings] = []
    real = Settings

    def tracking(**kwargs: object) -> Settings:
        kwargs["_env_file"] = None
        obj = real(**kwargs)  # type: ignore[arg-type]
        created.append(obj)
        return obj

    monkeypatch.setattr("claire.config.Settings", tracking)
    get_settings.cache_clear()
    try:
        assert get_settings() is get_settings()
        assert len(created) == 1
        assert created[0].idle_seconds == 12
        monkeypatch.setenv("IDLE_SECONDS", "3")
        assert get_settings().idle_seconds == 12
        get_settings.cache_clear()
        assert get_settings().idle_seconds == 3
        assert len(created) == 2
    finally:
        get_settings.cache_clear()


def test_editable_identities_default_to_email_and_reject_unknown_names() -> None:
    assert Settings(_env_file=None).tpv360_editable_identities == ("email",)
    assert Settings(_env_file=None, tpv360_editable_identities="").tpv360_editable_identities == ()
    with pytest.raises(ConfigurationError):
        Settings(_env_file=None, tpv360_editable_identities="email, password")
