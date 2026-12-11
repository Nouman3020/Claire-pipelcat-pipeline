"""TPV360 HTTP client. Shared and stateless; one CallTPV per Twilio call.

No automatic resend. Timeouts, transport errors, redirects and unclear acks raise
TPVUncertain. Exception text and logs never include response bodies or receipt keys.
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

import httpx
from loguru import logger

from claire.config import Settings
from claire.domain.models import EditTagRequest, SaveAnswer
from claire.tpv.ack import Op, TPVUncertain, check_mutation, parse_validation
from claire.tpv.receipts import ReceiptStore

_AGENT_API = "/api/ai-agent"
_EVENT_TYPES = frozenset({"created", "disconnected"})
_DROPPED = frozenset({"yes", "no"})


def edit_receipt_key(request: EditTagRequest) -> str:
    """One key per meta. The value is hashed so it never appears in Redis."""
    digest = hashlib.sha256(request.value.encode("utf-8")).hexdigest()[:12]
    return f"edit:{request.lead_id}:{request.field_id}:{request.meta_key}:{digest}"


class TPV360Client:
    """Process-wide client. Holds no call id and no per-call payload."""

    def __init__(self, settings: Settings, http: httpx.AsyncClient, receipts: ReceiptStore) -> None:
        self._settings = settings
        self._http = http
        self._receipts = receipts

    def for_call(self, call_sid: str) -> CallTPV:
        if not call_sid.strip():
            raise ValueError("call_sid is required")
        return CallTPV(self, call_sid)

    async def _call_event(
        self,
        call_sid: str,
        event_type: str,
        disposition_id: int | None,
    ) -> None:
        if event_type not in _EVENT_TYPES:
            raise ValueError("event_type must be created or disconnected")
        built = self._event_body(call_sid, event_type, disposition_id)
        key = f"event:{event_type}"
        payload = await self._receipts.stable_payload(call_sid, key, built)

        path = self._settings.tpv360_call_events_path

        async def send() -> None:
            await self._mutated(call_sid, Op.CALL_EVENTS, path, payload)

        await self._receipts.run(call_sid, key, payload, send)

    async def _validate_client(self, call_sid: str, client_id: int) -> bool:
        body = {"clientId": client_id, "language": self._settings.tpv360_language}
        return await self._validate(
            call_sid,
            f"validate:client:{client_id}",
            Op.VALIDATE_CLIENT,
            f"{_AGENT_API}/validate-client",
            body,
            raw=False,
        )

    async def _validate_agent(self, call_sid: str, client_id: int, agent_id: str) -> bool:
        body = {
            "clientId": client_id,
            "agentId": agent_id,
            "language": self._settings.tpv360_language,
        }
        result = await self._validate(
            call_sid,
            f"validate:agent:{agent_id}",
            Op.VALIDATE_AGENT,
            f"{_AGENT_API}/validate-agent",
            body,
            raw=False,
        )
        return result

    async def _validate_lead(
        self,
        call_sid: str,
        client_id: int,
        agent_id: str,
        lead_reference: str,
    ) -> dict[str, Any]:
        body = {
            "clientId": client_id,
            "agentId": agent_id,
            "leadReferenceId": lead_reference,
            "callId": call_sid,
            "language": self._settings.tpv360_language,
        }
        result = await self._validate(
            call_sid,
            f"validate:lead:{lead_reference}",
            Op.VALIDATE_LEAD,
            f"{_AGENT_API}/validate-lead",
            body,
            raw=True,
        )
        return result

    async def _edit_tag(
        self,
        call_sid: str,
        request: EditTagRequest,
        *,
        question_id: int,
        attempt: int,
    ) -> None:
        body = {
            "leadId": request.lead_id,
            "fieldId": request.field_id,
            "metaKey": request.meta_key,
            "value": request.value,
        }
        del question_id, attempt
        key = edit_receipt_key(request)
        await self._mutate(call_sid, key, Op.EDIT_TAG, f"{_AGENT_API}/edit-tag", body)

    async def _save_answer(self, call_sid: str, answer: SaveAnswer) -> None:
        body = {
            "parentLeadId": answer.parent_lead_id,
            "leadId": answer.lead_id,
            "questionId": answer.question_id,
            "question": answer.question,
            "answer": answer.answer,
        }
        key = f"answer:{answer.lead_id}:{answer.question_id}"
        await self._mutate(call_sid, key, Op.SAVE_ANSWERS, f"{_AGENT_API}/save-answers", body)

    async def _verification(
        self,
        call_sid: str,
        reference_id: str,
        call_id: str,
        disposition_id: int,
        call_dropped: str,
    ) -> None:
        if call_dropped not in _DROPPED:
            raise ValueError("call_dropped must be yes or no")
        body = {
            "referenceId": reference_id,
            "language": self._settings.tpv360_language,
            "callType": self._settings.tpv360_call_type,
            "callId": call_id,
            "dispositionId": disposition_id,
            "callDropped": call_dropped,
        }
        await self._mutate(call_sid, "final", Op.VERIFICATION, f"{_AGENT_API}/verification", body)

    async def _validate(
        self,
        call_sid: str,
        key: str,
        op: Op,
        path: str,
        body: dict[str, Any],
        *,
        raw: bool,
    ) -> bool | dict[str, Any]:
        async def send() -> bool | dict[str, Any]:
            return await self._validated(call_sid, op, path, body, raw=raw)

        return await self._receipts.run(call_sid, key, body, send)

    async def _mutate(
        self,
        call_sid: str,
        key: str,
        op: Op,
        path: str,
        body: dict[str, Any],
    ) -> None:
        async def send() -> None:
            await self._mutated(call_sid, op, path, body)

        await self._receipts.run(call_sid, key, body, send)

    def _event_body(
        self,
        call_sid: str,
        event_type: str,
        disposition_id: int | None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "eventType": event_type,
            "callType": self._settings.tpv360_call_type,
            "callId": call_sid,
            "timestamp": int(time.time()),
        }
        if disposition_id is not None:
            body["dispositionId"] = disposition_id
        return body

    async def _validated(
        self,
        call_sid: str,
        op: Op,
        path: str,
        body: dict[str, Any],
        *,
        raw: bool,
    ) -> bool | dict[str, Any]:
        status, payload = await self._request(call_sid, op, path, body)
        try:
            valid = parse_validation(status, payload)
        except TPVUncertain:
            self._log_uncertain(call_sid, op)
            raise TPVUncertain(f"{op.value} not acknowledged (HTTP {status})") from None
        self._log_http(call_sid, op, status)
        if raw:
            return payload
        return valid

    async def _mutated(self, call_sid: str, op: Op, path: str, body: dict[str, Any]) -> None:
        status, payload = await self._request(call_sid, op, path, body)
        try:
            check_mutation(op, status, payload)
        except TPVUncertain:
            self._log_uncertain(call_sid, op)
            raise TPVUncertain(f"{op.value} not acknowledged (HTTP {status})") from None
        self._log_http(call_sid, op, status)

    async def _request(
        self,
        call_sid: str,
        op: Op,
        path: str,
        body: dict[str, Any],
    ) -> tuple[int, Any]:
        try:
            response = await self._http.post(
                self._url(path),
                headers=self._headers(),
                json=body,
                timeout=self._settings.tpv360_timeout_seconds,
                follow_redirects=False,
            )
        except httpx.TimeoutException:
            self._log_uncertain(call_sid, op)
            raise TPVUncertain(f"{op.value} timed out") from None
        except httpx.TransportError:
            self._log_uncertain(call_sid, op)
            raise TPVUncertain(f"{op.value} request failed") from None
        status = response.status_code
        if 300 <= status < 400:
            self._log_uncertain(call_sid, op)
            raise TPVUncertain(f"{op.value} redirect") from None
        try:
            payload = response.json()
        except ValueError:
            self._log_uncertain(call_sid, op)
            raise TPVUncertain(f"{op.value} malformed response") from None
        return status, payload

    def _url(self, path: str) -> str:
        base = self._settings.tpv360_base_url.strip().rstrip("/")
        suffix = path if path.startswith("/") else f"/{path}"
        return f"{base}{suffix}"

    def _headers(self) -> dict[str, str]:
        return {
            "api-key": self._settings.tpv360_api_key.get_secret_value(),
            "secret": self._settings.tpv360_secret.get_secret_value(),
            "Content-Type": "application/json",
        }

    def _log_http(self, call_sid: str, op: Op, status: int) -> None:
        logger.bind(call_sid=call_sid, op=op.value).info("tpv {} http {}", op.value, status)

    def _log_uncertain(self, call_sid: str, op: Op) -> None:
        logger.bind(call_sid=call_sid, op=op.value).info("tpv {} uncertain", op.value)


class CallTPV:
    """TPVPort for one call. A new object does not share another call's id."""

    def __init__(self, client: TPV360Client, call_sid: str) -> None:
        self._client = client
        self.call_sid = call_sid

    async def call_event(self, event_type: str, disposition_id: int | None = None) -> None:
        await self._client._call_event(self.call_sid, event_type, disposition_id)

    async def validate_client(self, client_id: int) -> bool:
        return await self._client._validate_client(self.call_sid, client_id)

    async def validate_agent(self, client_id: int, agent_id: str) -> bool:
        return await self._client._validate_agent(self.call_sid, client_id, agent_id)

    async def validate_lead(
        self,
        client_id: int,
        agent_id: str,
        lead_reference: str,
    ) -> dict[str, Any]:
        return await self._client._validate_lead(self.call_sid, client_id, agent_id, lead_reference)

    async def edit_tag(self, request: EditTagRequest, *, question_id: int, attempt: int) -> None:
        await self._client._edit_tag(
            self.call_sid, request, question_id=question_id, attempt=attempt
        )

    async def save_answer(self, answer: SaveAnswer) -> None:
        await self._client._save_answer(self.call_sid, answer)

    async def verification(
        self,
        reference_id: str,
        call_id: str,
        disposition_id: int,
        call_dropped: str,
    ) -> None:
        await self._client._verification(
            self.call_sid, reference_id, call_id, disposition_id, call_dropped
        )
