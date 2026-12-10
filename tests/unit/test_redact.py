"""Field-scoped capture redaction keeps one fake persona and leaves everything else."""

import json
import re
from datetime import date

from claire.tpv.redact import leftover_paths, redact_captured, residual_line

_NAME = "Priya Sharma"
_EMAIL = "priya.sharma@gmail.com"
_PHONE = "+1 217 555 0123"
_DOB = "03/22/1990"
_STREET = "410 Service Road"
_QUESTION = "Do you want service at this address? Answer No if you do not."


def _payload() -> dict:
    return {
        "status": "success",
        "questions": [
            {
                "question": _QUESTION,
                "positive_answer": "No",
                "negative_answer": "Yes",
                "meta_key": "service_address_1",
                "label": "service",
                "editable_field_details": [
                    {
                        "field_id": 7,
                        "field_label": "Service Address Line 1",
                        "address_type": "service",
                        "field_meta_details": [
                            {"meta_key": "service_address_1", "meta_value": _STREET},
                            {"meta_key": "address_type", "meta_value": "service"},
                        ],
                    },
                    {
                        "field_id": 8,
                        "field_label": "Customer Email",
                        "field_meta_details": [
                            {"meta_key": "value", "meta_value": _EMAIL},
                        ],
                    },
                ],
            }
        ],
        "tags": {
            "5001": {
                "[RATE]": "11.9 cents",
                "[SERVICE]": "service",
                "customerName": _NAME,
                "enrollment_tags": {
                    "[CUSTOMER_NAME]": {
                        "field_id": 11,
                        "label": "Customer Name",
                        "meta_key": "value",
                        "address_type": "service",
                        "value": _NAME,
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
                    "[DOB]": {
                        "field_id": 23,
                        "label": "Date of Birth",
                        "meta_key": "dob",
                        "value": _DOB,
                    },
                    "[SERVICE ADDRESS]": {
                        "field_id": 31,
                        "label": "Service Address",
                        "meta_key": "service_address_1",
                        "address_type": "service",
                        "value": _STREET,
                        "field_details": [
                            {"meta_key": "service_address_1", "meta_value": _STREET},
                            {"meta_key": "city", "meta_value": "Decatur"},
                            {"meta_key": "short_state", "meta_value": "IL"},
                            {"meta_key": "zip", "meta_value": "62521"},
                        ],
                    },
                    "[BILLING ADDRESS]": {
                        "field_id": 32,
                        "label": "Billing Address",
                        "meta_key": "service_address_1",
                        "address_type": "billing",
                        "value": "88 Oak Lane",
                    },
                    "[BUDGET]": {
                        "field_id": 41,
                        "label": "Budget Billing",
                        "meta_key": "value",
                        "value": "No",
                    },
                    "[AUTHORIZER]": {
                        "field_id": 51,
                        "label": "Authorizer Name",
                        "meta_key": "value",
                        "value": "Sam Rivera",
                    },
                },
            }
        },
        "closingScripts": {"verificationMessage": f"Thank you, {_NAME}. service No."},
    }


def test_redact_replaces_only_enrollment_and_editable_values() -> None:
    original = _payload()
    redacted = redact_captured(original)

    assert original["questions"][0]["question"] == _QUESTION
    enrollment = redacted["tags"]["5001"]["enrollment_tags"]
    assert enrollment["[CUSTOMER_NAME]"]["value"] == "Jordan Nguyen"
    assert enrollment["[EMAIL]"]["value"] == "jordan.nguyen@example.com"
    assert enrollment["[PHONE]"]["value"] == "+1 312 555 0148"
    assert enrollment["[DOB]"]["value"] == "04/17/1986"
    assert enrollment["[SERVICE ADDRESS]"]["value"] == "1842 Maple Avenue"
    assert enrollment["[SERVICE ADDRESS]"]["field_details"][0]["meta_value"] == "1842 Maple Avenue"
    assert enrollment["[SERVICE ADDRESS]"]["field_details"][1]["meta_value"] == "Springfield"
    assert enrollment["[SERVICE ADDRESS]"]["field_details"][2]["meta_value"] == "IL"
    assert enrollment["[SERVICE ADDRESS]"]["field_details"][3]["meta_value"] == "62704"
    assert enrollment["[BILLING ADDRESS]"]["value"] == "908 Cedar Street"
    assert enrollment["[BUDGET]"]["value"] == "Yes"
    assert enrollment["[AUTHORIZER]"]["value"] == "Alex Patel"

    editable = redacted["questions"][0]["editable_field_details"]
    assert editable[0]["field_meta_details"][0]["meta_value"] == "1842 Maple Avenue"
    assert editable[1]["field_meta_details"][0]["meta_value"] == "jordan.nguyen@example.com"

    assert original["questions"] == _payload()["questions"]
    assert original["tags"]["5001"]["enrollment_tags"]["[CUSTOMER_NAME]"]["value"] == _NAME


def test_same_real_value_maps_to_the_same_fake() -> None:
    redacted = redact_captured(_payload())
    enrollment = redacted["tags"]["5001"]["enrollment_tags"]["[SERVICE ADDRESS]"]
    editable = redacted["questions"][0]["editable_field_details"][0]["field_meta_details"][0]
    street = enrollment["field_details"][0]["meta_value"]
    assert enrollment["value"] == street == editable["meta_value"]
    assert (
        redacted["tags"]["5001"]["enrollment_tags"]["[EMAIL]"]["value"]
        == (
            redacted["questions"][0]["editable_field_details"][1]["field_meta_details"][0][
                "meta_value"
            ]
        )
    )


def test_fakes_are_valid_and_keep_the_original_format() -> None:
    redacted = redact_captured(_payload())
    enrollment = redacted["tags"]["5001"]["enrollment_tags"]
    email = enrollment["[EMAIL]"]["value"]
    phone = enrollment["[PHONE]"]["value"]
    dob = enrollment["[DOB]"]["value"]
    assert re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
    assert email.endswith("@example.com")
    assert re.fullmatch(r"\+1 \d{3} \d{3} \d{4}", phone)
    month, day_n, year = (int(part) for part in dob.split("/"))
    assert date(year, month, day_n)
    assert re.fullmatch(r"\d{2}/\d{2}/\d{4}", dob)


def test_redact_does_not_touch_keys_labels_questions_or_other_tags() -> None:
    redacted = redact_captured(_payload())
    question = redacted["questions"][0]
    assert question["question"] == _QUESTION
    assert question["positive_answer"] == "No"
    assert question["negative_answer"] == "Yes"
    assert question["meta_key"] == "service_address_1"
    assert question["label"] == "service"
    editable = question["editable_field_details"][0]
    assert editable["field_label"] == "Service Address Line 1"
    assert editable["address_type"] == "service"
    assert editable["field_meta_details"][0]["meta_key"] == "service_address_1"
    assert editable["field_meta_details"][1]["meta_value"] == "service"

    tags = redacted["tags"]["5001"]
    assert tags["[RATE]"] == "11.9 cents"
    assert tags["[SERVICE]"] == "service"
    assert tags["customerName"] == _NAME
    service = tags["enrollment_tags"]["[SERVICE ADDRESS]"]
    assert service["label"] == "Service Address"
    assert service["meta_key"] == "service_address_1"
    assert service["address_type"] == "service"
    assert service["field_details"][0]["meta_key"] == "service_address_1"
    assert redacted["closingScripts"]["verificationMessage"] == f"Thank you, {_NAME}. service No."
    dumped = json.dumps(redacted)
    assert "vlhytyu" not in dumped
    assert "Wd" not in dumped


def test_name_left_in_closing_script_names_the_path_only() -> None:
    payload = _payload()
    payload["closingScripts"] = {"verificationMessage": f"Thank you, {_NAME.upper()}. Goodbye."}
    payload["questions"][0]["question"] = f"Confirm {_NAME} for service."
    payload["tags"]["5001"]["[RATE]"] = _NAME
    redacted = redact_captured(payload)
    paths = leftover_paths(payload, redacted)
    message = residual_line(paths)
    assert "$.closingScripts.verificationMessage" in paths
    assert "$.questions[0].question" in paths
    assert '$.tags["5001"]["[RATE]"]' in paths
    assert _NAME.casefold() not in message.casefold()
    assert _EMAIL.casefold() not in message.casefold()
    assert _STREET.casefold() not in message.casefold()
