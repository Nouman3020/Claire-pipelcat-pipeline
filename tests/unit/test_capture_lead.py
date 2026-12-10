"""Capture script redacts enrollment values and prints status lines only."""

import importlib.util
import json
from pathlib import Path

import httpx
import pytest
import respx
from fakeredis import FakeAsyncRedis
from pydantic import SecretStr

from claire.config import Settings
from claire.tpv.receipts import ReceiptStore

_SCRIPT = Path(__file__).parents[2] / "scripts" / "capture_lead.py"
_TOKEN = "Priya Sharma"
_EMAIL = "priya@gmail.com"
_PHONE = "+1 217 555 0123"


def _load():
    spec = importlib.util.spec_from_file_location("capture_lead", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


capture_lead = _load()


def _lead() -> dict:
    return {
        "status": "success",
        "isValid": True,
        "parentLeadId": 9001,
        "tags": {
            "5001": {
                "[RATE]": "11.9 cents",
                "enrollment_tags": {
                    "[CUSTOMER_NAME]": {
                        "field_id": 11,
                        "label": "Customer Name",
                        "meta_key": "value",
                        "value": _TOKEN,
                    },
                    "[EMAIL]": {
                        "field_id": 21,
                        "label": "Email",
                        "meta_key": "value",
                        "value": _EMAIL,
                    },
                    "[PHONE]": {
                        "field_id": 22,
                        "label": "Phone",
                        "meta_key": "value",
                        "value": _PHONE,
                    },
                },
            }
        },
        "closingScripts": {"verificationMessage": f"Thank you, {_TOKEN}. Goodbye."},
        "customerName": _TOKEN,
    }


def test_redact_enrollment_values_and_names() -> None:
    redacted = capture_lead.redact_captured(_lead())
    enrollment = redacted["tags"]["5001"]["enrollment_tags"]
    assert _TOKEN not in json.dumps(enrollment)
    assert _EMAIL not in json.dumps(enrollment)
    assert _PHONE not in json.dumps(enrollment)
    assert "11.9 cents" in json.dumps(redacted)
    name = redacted["tags"]["5001"]["enrollment_tags"]["[CUSTOMER_NAME]"]["value"]
    email = redacted["tags"]["5001"]["enrollment_tags"]["[EMAIL]"]["value"]
    phone = redacted["tags"]["5001"]["enrollment_tags"]["[PHONE]"]["value"]
    assert name == "Jordan Nguyen"
    assert name != _TOKEN
    assert email == "jordan.nguyen@example.com"
    assert phone == "+1 312 555 0148"
    assert redacted["tags"]["5001"]["enrollment_tags"]["[CUSTOMER_NAME]"]["field_id"] == 11
    label = redacted["tags"]["5001"]["enrollment_tags"]["[CUSTOMER_NAME]"]["label"]
    assert label == "Customer Name"
    assert redacted["closingScripts"]["verificationMessage"] == f"Thank you, {_TOKEN}. Goodbye."
    assert redacted["customerName"] == _TOKEN


def _settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("TPV360_API_KEY", "capture-key")
    monkeypatch.setenv("TPV360_SECRET", "capture-secret")
    return Settings(
        _env_file=None,
        tpv360_base_url="https://tpv.example",
        tpv360_api_key=SecretStr("capture-key"),
        tpv360_secret=SecretStr("capture-secret"),
        tpv360_timeout_seconds=2,
        redis_call_ttl_seconds=60,
    )


@pytest.mark.asyncio
async def test_capture_status_lines_and_redacted_body(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(monkeypatch)
    redis = FakeAsyncRedis(decode_responses=True)
    receipts = ReceiptStore(redis, ttl_seconds=60, wait_timeout=2, inflight_ttl=5)
    lead = _lead()
    lead["closingScripts"] = {"verificationMessage": "Thank you. Goodbye."}
    del lead["customerName"]
    async with httpx.AsyncClient() as http:
        with respx.mock() as mock:
            client_route = mock.post("https://tpv.example/api/ai-agent/validate-client").mock(
                return_value=httpx.Response(200, json={"status": "success", "isValid": True})
            )
            agent_route = mock.post("https://tpv.example/api/ai-agent/validate-agent").mock(
                return_value=httpx.Response(200, json={"status": "success", "isValid": True})
            )
            lead_route = mock.post("https://tpv.example/api/ai-agent/validate-lead").mock(
                return_value=httpx.Response(200, json=lead)
            )
            code, lines, body = await capture_lead.capture(
                settings=settings,
                http=http,
                receipts=receipts,
                client_id=161,
                agent_id="AG9",
                lead_reference="REF9",
                call_sid="CA_CAPTURE_1",
            )
    assert code == 0
    assert lines == [
        "validate-client: valid",
        "validate-agent: valid",
        "validate-lead: valid",
    ]
    joined = "\n".join(lines)
    assert _TOKEN not in joined
    assert _EMAIL not in joined
    assert "REF9" not in joined
    assert body is not None
    assert "customerName" not in body
    assert body["closingScripts"]["verificationMessage"] == "Thank you. Goodbye."
    assert body["tags"]["5001"]["enrollment_tags"]["[CUSTOMER_NAME]"]["value"] != _TOKEN
    assert _EMAIL not in json.dumps(body["tags"])
    assert client_route.call_count == 1
    assert agent_route.call_count == 1
    assert lead_route.call_count == 1
    sent = json.loads(lead_route.calls[0].request.content)
    assert sent["callId"] == "CA_CAPTURE_1"
    assert sent["clientId"] == 161
    assert sent["leadReferenceId"] == "REF9"
    await redis.aclose()


@pytest.mark.asyncio
async def test_capture_refuses_name_left_in_closing_script(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(monkeypatch)
    redis = FakeAsyncRedis(decode_responses=True)
    receipts = ReceiptStore(redis, ttl_seconds=60, wait_timeout=2, inflight_ttl=5)
    async with httpx.AsyncClient() as http:
        with respx.mock() as mock:
            mock.post("https://tpv.example/api/ai-agent/validate-client").mock(
                return_value=httpx.Response(200, json={"status": "success", "isValid": True})
            )
            mock.post("https://tpv.example/api/ai-agent/validate-agent").mock(
                return_value=httpx.Response(200, json={"status": "success", "isValid": True})
            )
            mock.post("https://tpv.example/api/ai-agent/validate-lead").mock(
                return_value=httpx.Response(200, json=_lead())
            )
            code, lines, body = await capture_lead.capture(
                settings=settings,
                http=http,
                receipts=receipts,
                client_id=161,
                agent_id="AG9",
                lead_reference="REF9",
                call_sid="CA_CAPTURE_LEAK",
            )
    assert code == 1
    assert body is None
    joined = "\n".join(lines)
    assert "$.closingScripts.verificationMessage" in joined
    assert _TOKEN.casefold() not in joined.casefold()
    assert _EMAIL.casefold() not in joined.casefold()
    assert _PHONE not in joined
    await redis.aclose()


def _enrollment_lead(tag: str, label: str, meta_key: str, value: str, question: str) -> dict:
    return {
        "status": "success",
        "isValid": True,
        "questions": [{"question": question}],
        "tags": {
            "5001": {
                tag: value,
                "enrollment_tags": {
                    tag: {
                        "field_id": 1,
                        "label": label,
                        "meta_key": meta_key,
                        "value": value,
                    },
                    "[CUSTOMER_NAME]": {
                        "field_id": 2,
                        "label": "Customer Name",
                        "meta_key": "value",
                        "value": _TOKEN,
                    },
                },
            }
        },
    }


async def _capture_lead(monkeypatch: pytest.MonkeyPatch, lead: dict, call_sid: str):
    settings = _settings(monkeypatch)
    redis = FakeAsyncRedis(decode_responses=True)
    receipts = ReceiptStore(redis, ttl_seconds=60, wait_timeout=2, inflight_ttl=5)
    async with httpx.AsyncClient() as http:
        with respx.mock() as mock:
            mock.post("https://tpv.example/api/ai-agent/validate-client").mock(
                return_value=httpx.Response(200, json={"status": "success", "isValid": True})
            )
            mock.post("https://tpv.example/api/ai-agent/validate-agent").mock(
                return_value=httpx.Response(200, json={"status": "success", "isValid": True})
            )
            mock.post("https://tpv.example/api/ai-agent/validate-lead").mock(
                return_value=httpx.Response(200, json=lead)
            )
            code, lines, body = await capture_lead.capture(
                settings=settings,
                http=http,
                receipts=receipts,
                client_id=161,
                agent_id="AG9",
                lead_reference="REF9",
                call_sid=call_sid,
            )
    await redis.aclose()
    return code, lines, body


@pytest.mark.asyncio
async def test_capture_keeps_relationship_shared_with_question_and_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tag = "[RELATIONSHIP TO ACCOUNT HOLDER]"
    lead = _enrollment_lead(
        tag,
        "Relationship",
        "relationship",
        "Account Holder",
        "Is the Account Holder present?",
    )
    code, lines, body = await _capture_lead(monkeypatch, lead, "CA_CAPTURE_REL")
    assert code == 0
    assert body is not None
    assert "redaction residual" not in "\n".join(lines)
    kept = body["tags"]["5001"]["enrollment_tags"][tag]
    assert kept["value"] == "Account Holder"
    assert tag in body["tags"]["5001"]
    assert body["questions"][0]["question"] == "Is the Account Holder present?"
    assert body["tags"]["5001"]["enrollment_tags"]["[CUSTOMER_NAME]"]["value"] != _TOKEN


@pytest.mark.asyncio
async def test_capture_keeps_language_shared_with_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lead = _enrollment_lead(
        "[LANGUAGE]",
        "Language",
        "language",
        "English",
        "Do you prefer English?",
    )
    code, lines, body = await _capture_lead(monkeypatch, lead, "CA_CAPTURE_LANG")
    assert code == 0
    assert body is not None
    assert "redaction residual" not in "\n".join(lines)
    assert body["tags"]["5001"]["enrollment_tags"]["[LANGUAGE]"]["value"] == "English"
    assert body["questions"][0]["question"] == "Do you prefer English?"
    assert body["tags"]["5001"]["enrollment_tags"]["[CUSTOMER_NAME]"]["value"] != _TOKEN


@pytest.mark.asyncio
async def test_capture_allows_mary_inside_maryland(monkeypatch: pytest.MonkeyPatch) -> None:
    lead = _enrollment_lead(
        "[FIRST_NAME]",
        "First Name",
        "first_name",
        "Mary",
        "Do you live in Maryland?",
    )
    lead["tags"]["5001"]["[FIRST_NAME]"] = "Maryland"
    code, lines, body = await _capture_lead(monkeypatch, lead, "CA_CAPTURE_MARY")
    assert code == 0
    assert body is not None
    assert "redaction residual" not in "\n".join(lines)
    assert body["questions"][0]["question"] == "Do you live in Maryland?"
    assert body["tags"]["5001"]["enrollment_tags"]["[FIRST_NAME]"]["value"] != "Mary"


@pytest.mark.asyncio
async def test_capture_allows_city_name_shared_with_state(monkeypatch: pytest.MonkeyPatch) -> None:
    lead = {
        "status": "success",
        "isValid": True,
        "questions": [{"question": "Please confirm the service address."}],
        "tags": {
            "5001": {
                "enrollment_tags": {
                    "[SERVICE ADDRESS]": {
                        "field_id": 31,
                        "label": "Service Address",
                        "meta_key": "service_address_1",
                        "value": "10 Broadway",
                        "field_details": [
                            {"meta_key": "service_address_1", "meta_value": "10 Broadway"},
                            {"meta_key": "city", "meta_value": "New York"},
                            {"meta_key": "zip", "meta_value": "10001"},
                            {"meta_key": "service_state", "meta_value": "New York"},
                            {"meta_key": "billing_state", "meta_value": "New York"},
                            {"meta_key": "short_state", "meta_value": "NY"},
                            {"meta_key": "country", "meta_value": "United States"},
                        ],
                    }
                }
            }
        },
    }
    code, lines, body = await _capture_lead(monkeypatch, lead, "CA_CAPTURE_NY")
    assert code == 0
    assert body is not None
    assert "redaction residual" not in "\n".join(lines)
    details = body["tags"]["5001"]["enrollment_tags"]["[SERVICE ADDRESS]"]["field_details"]
    assert details[1]["meta_value"] != "New York"
    assert details[3]["meta_value"] == "New York"
    assert details[4]["meta_value"] == "New York"
    assert details[6]["meta_value"] == "United States"


@pytest.mark.asyncio
async def test_capture_blocks_surname_left_in_closing_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lead = _enrollment_lead(
        "[LAST_NAME]",
        "Last Name",
        "last_name",
        "Hartley",
        "Please confirm the last name.",
    )
    del lead["tags"]["5001"]["[LAST_NAME]"]
    lead["closingScripts"] = {"verificationMessage": "Thank you, Hartley."}
    code, lines, body = await _capture_lead(monkeypatch, lead, "CA_CAPTURE_SURNAME")
    assert code == 1
    assert body is None
    joined = "\n".join(lines)
    assert "$.closingScripts.verificationMessage" in joined
    assert "hartley" not in joined.casefold()


@pytest.mark.asyncio
async def test_capture_stops_when_client_is_not_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(monkeypatch)
    redis = FakeAsyncRedis(decode_responses=True)
    receipts = ReceiptStore(redis, ttl_seconds=60, wait_timeout=2, inflight_ttl=5)
    async with httpx.AsyncClient() as http:
        with respx.mock(assert_all_called=False) as mock:
            mock.post("https://tpv.example/api/ai-agent/validate-client").mock(
                return_value=httpx.Response(404, json={"status": "success", "isValid": False})
            )
            agent = mock.post("https://tpv.example/api/ai-agent/validate-agent").mock(
                return_value=httpx.Response(200, json={"status": "success", "isValid": True})
            )
            code, lines, body = await capture_lead.capture(
                settings=settings,
                http=http,
                receipts=receipts,
                client_id=161,
                agent_id="AG9",
                lead_reference="REF9",
                call_sid="CA_CAPTURE_2",
            )
    assert code == 1
    assert lines == ["validate-client: not valid"]
    assert body is None
    assert agent.call_count == 0
    await redis.aclose()


@pytest.mark.asyncio
async def test_capture_uncertain_status_has_no_body(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(monkeypatch)
    redis = FakeAsyncRedis(decode_responses=True)
    receipts = ReceiptStore(redis, ttl_seconds=60, wait_timeout=2, inflight_ttl=5)
    async with httpx.AsyncClient() as http:
        with respx.mock() as mock:
            mock.post("https://tpv.example/api/ai-agent/validate-client").mock(
                return_value=httpx.Response(500, json={"detail": "BODYTOKEN9f3a", "status": "no"})
            )
            code, lines, body = await capture_lead.capture(
                settings=settings,
                http=http,
                receipts=receipts,
                client_id=161,
                agent_id="AG9",
                lead_reference="REF9",
                call_sid="CA_CAPTURE_3",
            )
    assert code == 1
    assert lines == ["validate-client: uncertain"]
    assert body is None
    assert "BODYTOKEN9f3a" not in "\n".join(lines)
    await redis.aclose()
