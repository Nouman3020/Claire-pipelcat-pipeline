"""TPV360 response acknowledgement rules (handover section 3.2 and 3.7). Pure functions.

Everything that is not a clear success raises TPVUncertain. Callers must NOT resend an
uncertain mutation automatically (handover 3.2): the call fails closed.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class TPVUncertain(Exception):
    """Timeout, redirect, non-2xx, malformed JSON, or an ack that is not clearly a success."""


class Op(StrEnum):
    CALL_EVENTS = "call-events"
    VALIDATE_CLIENT = "validate-client"
    VALIDATE_AGENT = "validate-agent"
    VALIDATE_LEAD = "validate-lead"
    SAVE_ANSWERS = "save-answers"
    EDIT_TAG = "edit-tag"
    VERIFICATION = "verification"


VALIDATIONS = {Op.VALIDATE_CLIENT, Op.VALIDATE_AGENT, Op.VALIDATE_LEAD}


def parse_validation(status_code: int, body: Any) -> bool:
    """Return isValid for validate-client / -agent / -lead, or raise TPVUncertain.

    Accepted: HTTP 200 with {"status": "success", "isValid": <bool>};
              HTTP 404 with {"status": "success", "isValid": false} (a clean negative lookup).
    Rejected: any other status code, status != "success", isValid not a real JSON boolean,
              404 with isValid true.
    """
    if status_code not in (200, 404):
        raise TPVUncertain(f"validation HTTP {status_code}")
    if not isinstance(body, dict):
        raise TPVUncertain("validation body is not a JSON object")
    if body.get("status") != "success":
        raise TPVUncertain(f"validation status={body.get('status')!r}")
    valid = body.get("isValid")
    if not isinstance(valid, bool):
        raise TPVUncertain("isValid is not a boolean")
    if status_code == 404 and valid:
        raise TPVUncertain("inconsistent: HTTP 404 with isValid=true")
    return valid


def check_mutation(op: Op, status_code: int, body: Any) -> None:
    """Raise TPVUncertain unless the mutation is clearly acknowledged.

    call-events:  HTTP 2xx and success is True
    save-answers: HTTP 200/201 and (status == "success" or success is True), not contradictory
    edit-tag, verification: HTTP 2xx and status == "success"
    """
    if not isinstance(body, dict):
        raise TPVUncertain(f"{op} body is not a JSON object")
    ok_2xx = 200 <= status_code < 300
    if op == Op.CALL_EVENTS:
        if ok_2xx and body.get("success") is True:
            return
    elif op == Op.SAVE_ANSWERS:
        if status_code in (200, 201):
            status, success = body.get("status"), body.get("success")
            says_yes = status == "success" or success is True
            contradicts = (status is not None and status != "success") or success is False
            if says_yes and not contradicts:
                return
    elif op in (Op.EDIT_TAG, Op.VERIFICATION):
        if ok_2xx and body.get("status") == "success":
            return
    else:
        raise ValueError(f"{op} is a validation; use parse_validation")
    raise TPVUncertain(f"{op} not acknowledged (HTTP {status_code})")
