"""Spec: TPV360 acknowledgement rules (handover 3.2 / 3.7). Fail closed on anything unclear."""

import pytest

from claire.tpv.ack import Op, TPVUncertain, check_mutation, parse_validation


def test_validation_true_and_false():
    assert parse_validation(200, {"status": "success", "isValid": True}) is True
    assert parse_validation(200, {"status": "success", "isValid": False}) is False
    assert parse_validation(404, {"status": "success", "isValid": False}) is False


@pytest.mark.parametrize(
    "code,body",
    [
        (404, {"status": "success", "isValid": True}),  # inconsistent
        (200, {"status": "failed", "isValid": False}),
        (200, {"status": "success", "isValid": "true"}),  # not a real boolean
        (200, {"status": "success", "isValid": 1}),
        (422, {"status": "success", "isValid": False}),
        (302, {"status": "success", "isValid": True}),  # redirects are not success
        (200, ["not", "an", "object"]),
        (500, {}),
    ],
)
def test_validation_uncertain(code, body):
    with pytest.raises(TPVUncertain):
        parse_validation(code, body)


@pytest.mark.parametrize(
    "op,code,body",
    [
        (Op.CALL_EVENTS, 200, {"success": True}),
        (Op.SAVE_ANSWERS, 200, {"status": "success"}),
        (Op.SAVE_ANSWERS, 201, {"success": True}),
        (Op.SAVE_ANSWERS, 200, {"status": "success", "success": True}),
        (Op.EDIT_TAG, 200, {"status": "success"}),
        (Op.VERIFICATION, 201, {"status": "success"}),
    ],
)
def test_mutation_acknowledged(op, code, body):
    check_mutation(op, code, body)  # no exception


@pytest.mark.parametrize(
    "op,code,body",
    [
        (Op.CALL_EVENTS, 200, {"status": "success"}),  # needs success=true
        (Op.CALL_EVENTS, 500, {"success": True}),
        (Op.SAVE_ANSWERS, 202, {"status": "success"}),  # only 200/201
        (Op.SAVE_ANSWERS, 200, {"status": "success", "success": False}),  # contradictory
        (Op.SAVE_ANSWERS, 200, {"status": "failed", "success": True}),  # contradictory
        (Op.SAVE_ANSWERS, 200, {}),
        (Op.EDIT_TAG, 200, {"success": True}),  # needs status=success
        (Op.VERIFICATION, 200, {"status": "failed"}),
        (Op.VERIFICATION, 200, "ok"),
    ],
)
def test_mutation_not_acknowledged(op, code, body):
    with pytest.raises(TPVUncertain):
        check_mutation(op, code, body)
