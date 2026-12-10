"""Twilio webhook auth and TwiML. The signed URL is always the public host, not Host."""

from __future__ import annotations

from enum import StrEnum
from urllib.parse import parse_qs

from fastapi import Request
from twilio.request_validator import (
    SIGNATURE_HEADER,
    SIGNATURE_SETTINGS_HEADER,
    RequestValidator,
    get_signature_algorithm,
)
from twilio.twiml.voice_response import Connect, VoiceResponse

from claire.config import Settings

APOLOGY = "We're unable to take this call right now. Please try again shortly."


class TwilioAuth(StrEnum):
    OK = "ok"
    BAD_SIGNATURE = "bad_signature"
    BAD_ACCOUNT = "bad_account"


def public_url(settings: Settings, path: str) -> str:
    return f"https://{settings.public_host}{path}"


async def read_form(request: Request) -> dict[str, str] | None:
    """Parse an urlencoded body. None if it is not text. Does not log the body."""
    raw = await request.body()
    if not raw:
        return {}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    parsed = parse_qs(text, keep_blank_values=True)
    return {key: values[-1] for key, values in parsed.items()}


def check_request(
    request: Request,
    params: dict[str, str] | None,
    url: str,
    settings: Settings,
) -> TwilioAuth:
    """Validate the Twilio signature, then the account SID. Never logs either secret."""
    if params is None:
        return TwilioAuth.BAD_SIGNATURE
    signature = request.headers.get(SIGNATURE_HEADER, "")
    if not signature:
        return TwilioAuth.BAD_SIGNATURE
    algorithm = get_signature_algorithm(request.headers.get(SIGNATURE_SETTINGS_HEADER))
    token = settings.twilio_auth_token.get_secret_value()
    try:
        valid = RequestValidator(token).validate(url, params, signature, algorithm)
    except Exception:
        return TwilioAuth.BAD_SIGNATURE
    if not valid:
        return TwilioAuth.BAD_SIGNATURE
    if params.get("AccountSid") != settings.twilio_account_sid:
        return TwilioAuth.BAD_ACCOUNT
    return TwilioAuth.OK


def media_twiml(host: str, token: str) -> str:
    response = VoiceResponse()
    connect = Connect()
    stream = connect.stream(url=f"wss://{host}/twilio/media")
    stream.parameter(name="token", value=token)
    response.append(connect)
    return str(response)


def apology_twiml() -> str:
    response = VoiceResponse()
    response.say(APOLOGY)
    response.hangup()
    return str(response)


def hangup_twiml() -> str:
    response = VoiceResponse()
    response.hangup()
    return str(response)
