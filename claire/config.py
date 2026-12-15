"""Typed process settings. Secrets stay SecretStr and never appear in errors or logs."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, SecretStr, ValidationError
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from claire.domain.models import IdentityKind
from claire.script.engine import EngineSettings
from claire.script.loader import DispositionPolicy

_EMPTY_SECRET = SecretStr("")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_LOG_LEVELS = frozenset({"TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"})
_ADDRESS_PARTS = frozenset({"street", "unit", "city", "county", "state", "zip"})
_OPENING_TEXT = (
    "Hello, this is Claire, an independent verification agent. "
    "This call is recorded for quality and verification purposes."
)

# Env names, in the order missing_required() reports them.
_REQUIRED: tuple[tuple[str, str], ...] = (
    ("twilio_account_sid", "TWILIO_ACCOUNT_SID"),
    ("twilio_auth_token", "TWILIO_AUTH_TOKEN"),
    ("tpv360_base_url", "TPV360_BASE_URL"),
    ("tpv360_api_key", "TPV360_API_KEY"),
    ("tpv360_secret", "TPV360_SECRET"),
    ("deepgram_api_key", "DEEPGRAM_API_KEY"),
    ("google_api_key", "GOOGLE_API_KEY"),
    ("cartesia_api_key", "CARTESIA_API_KEY"),
    ("cartesia_voice_id", "CARTESIA_VOICE_ID"),
    ("public_host", "PUBLIC_HOST"),
)


class ConfigurationError(Exception):
    """Settings failed to load. The message names fields only, never raw values."""


def _safe_error(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        loc = ".".join(str(item) for item in err.get("loc", ())) or "settings"
        parts.append(f"{loc}: {err.get('type', 'invalid')}")
    return "invalid configuration (" + "; ".join(parts) + ")"


def _public_host(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("PUBLIC_HOST must be a string")
    return _SCHEME.sub("", value.strip()).rstrip("/")


def _address_parts(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        parts = [part.strip().lower() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        parts = [str(part).strip().lower() for part in value]
    else:
        raise ValueError("ADDRESS_REQUIRED_PARTS must be a comma-separated list")
    parts = [part for part in parts if part]
    if not parts or any(part not in _ADDRESS_PARTS for part in parts):
        raise ValueError(
            "ADDRESS_REQUIRED_PARTS must list only street, unit, city, county, state, zip"
        )
    return tuple(parts)


_IDENTITY_NAMES = ("name", "address", "phone", "email", "dob", "account_number")


def _editable_identities(value: object) -> tuple[str, ...]:
    """Comma list of identity fields Claire may offer to update. Empty: none."""
    if isinstance(value, str):
        parts = [part.strip().lower() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        parts = [str(part).strip().lower() for part in value]
    else:
        raise ValueError("TPV360_EDITABLE_IDENTITIES must be a comma-separated list")
    parts = [part for part in parts if part]
    if any(part not in _IDENTITY_NAMES for part in parts):
        raise ValueError(
            "TPV360_EDITABLE_IDENTITIES must list only name, address, phone, email, dob, "
            "account_number"
        )
    return tuple(parts)


def _disposition_policy(value: object) -> dict[str, str]:
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            raise ValueError("TPV360_DISPOSITION_POLICY must be a JSON object") from None
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("TPV360_DISPOSITION_POLICY must be a JSON object")
    parsed: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            raise ValueError("TPV360_DISPOSITION_POLICY values must be strings")
        parsed[key] = item
    return parsed


def _commit_mode(value: object) -> object:
    if isinstance(value, str):
        return value.strip().lower()
    return value


def _log_level(value: object) -> str:
    if isinstance(value, str) and value.strip().upper() in _LOG_LEVELS:
        return value.strip().upper()
    raise ValueError("LOG_LEVEL must be a loguru level name")


def _optional_length(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        value = cleaned
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("LEAD_REFERENCE_LENGTH must be empty or a positive integer")
    number = int(value)
    if number < 1:
        raise ValueError("LEAD_REFERENCE_LENGTH must be empty or a positive integer")
    return number


def _log_format(value: object) -> str:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in {"json", "pretty"}:
            return cleaned
    raise ValueError("LOG_FORMAT must be json or pretty")


class Settings(BaseSettings):
    """Every key in `.env.example`. Construct with `_env_file=None` in tests."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        str_strip_whitespace=True,
    )

    public_host: Annotated[str, BeforeValidator(_public_host)] = ""
    ngrok_domain: str = ""
    ngrok_authtoken: SecretStr = _EMPTY_SECRET

    twilio_account_sid: str = ""
    twilio_auth_token: SecretStr = _EMPTY_SECRET

    tpv360_base_url: str = "https://newdev.tpv360.com"
    tpv360_api_key: SecretStr = _EMPTY_SECRET
    tpv360_secret: SecretStr = _EMPTY_SECRET
    tpv360_timeout_seconds: float = Field(default=10, gt=0)
    tpv360_call_events_path: str = "/api/ai-agent/save-call-event"
    tpv360_language: str = "en"
    tpv360_call_type: str = "agent-ai-inbound"
    tpv360_disposition_policy_approved: bool = False
    tpv360_disposition_policy: Annotated[
        dict[str, str], NoDecode, BeforeValidator(_disposition_policy)
    ] = Field(default_factory=lambda: {"decline": "", "customerhangup": ""})

    deepgram_api_key: SecretStr = _EMPTY_SECRET
    google_api_key: SecretStr = _EMPTY_SECRET
    google_model: str = "gemini-3.5-flash-lite"
    cartesia_api_key: SecretStr = _EMPTY_SECRET
    cartesia_voice_id: str = ""

    rep_max_attempts: int = Field(default=3, ge=1)
    tpv360_name_confirmation_threshold: float = Field(default=0.90, ge=0, le=1)
    # The second recognizer (no keyterm hints) must hear the name at least this close.
    tpv360_name_cross_check_threshold: float = Field(default=0.80, ge=0, le=1)
    tpv360_identity_max_attempts: int = Field(default=3, ge=1)  # read-back corrections
    tpv360_identity_max_tries: int = Field(default=3, ge=1)  # wrong answers before declining
    # Identity fields Claire may offer to update when the script marks them editable.
    tpv360_editable_identities: Annotated[
        tuple[str, ...], NoDecode, BeforeValidator(_editable_identities)
    ] = ("email",)
    tpv360_identity_max_unclear: int = Field(default=3, ge=1)
    address_required_parts: Annotated[
        tuple[str, ...], NoDecode, BeforeValidator(_address_parts)
    ] = ("street", "state", "zip")
    customer_handover_wait_seconds: int = Field(default=30, ge=0)
    tpv360_customer_introduction: str = ""
    commit_mode: Annotated[Literal["finalize", "progressive"], BeforeValidator(_commit_mode)] = (
        "finalize"
    )
    filler_after_ms: int = Field(default=700, ge=0)
    idle_seconds: float = Field(default=8, gt=0)
    opening_text: str = _OPENING_TEXT

    redis_url: str = "redis://localhost:6379/0"
    redis_call_ttl_seconds: int = Field(default=3600, ge=1)
    data_dir: Path = Path("./data")
    data_retention_days: int = Field(default=30, ge=1)
    record_transcripts: bool = False
    log_level: Annotated[str, BeforeValidator(_log_level)] = "INFO"
    log_format: Annotated[Literal["json", "pretty"], BeforeValidator(_log_format)] = "json"
    # Empty means the Lead Reference length is unknown. Never guess it.
    lead_reference_length: Annotated[int | None, BeforeValidator(_optional_length)] = None
    debug_log_rep_ids: bool = False

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise ConfigurationError(_safe_error(exc)) from None


def missing_required(settings: Settings) -> list[str]:
    """Env names of required keys that are empty. Never returns values."""
    missing: list[str] = []
    for attr, name in _REQUIRED:
        value = getattr(settings, attr)
        if isinstance(value, SecretStr):
            value = value.get_secret_value()
        if not str(value).strip():
            missing.append(name)
    return missing


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def engine_settings(settings: Settings | None = None) -> EngineSettings:
    selected = settings if settings is not None else get_settings()
    return EngineSettings(
        name_threshold=selected.tpv360_name_confirmation_threshold,
        name_cross_check=selected.tpv360_name_cross_check_threshold,
        max_unclear=selected.tpv360_identity_max_unclear,
        correction_max_attempts=selected.tpv360_identity_max_attempts,
        identity_max_tries=selected.tpv360_identity_max_tries,
        editable_kinds=frozenset(
            IdentityKind(kind) for kind in selected.tpv360_editable_identities
        ),
        address_required=selected.address_required_parts,
        introduction=selected.tpv360_customer_introduction,
    )


def disposition_policy(settings: Settings | None = None) -> DispositionPolicy:
    selected = settings if settings is not None else get_settings()
    return DispositionPolicy(
        approved=selected.tpv360_disposition_policy_approved,
        descriptions=dict(selected.tpv360_disposition_policy),
    )
