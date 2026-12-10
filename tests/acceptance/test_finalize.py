"""Spec: finalization order and fail-closed behaviour (handover 6.1, 6.4, 6.5)."""

import asyncio

import pytest

from claire.domain.models import Outcome, SaveAnswer
from claire.script.finalize import FinalStatus, finalize
from claire.script.loader import DispositionPolicy, load_lead
from claire.tpv.ack import TPVUncertain

POLICY = DispositionPolicy(
    approved=True,
    descriptions={"decline": "Customer declined", "customerhangup": "Customer hung up"},
)


class FakePort:
    def __init__(self, fail_on: int | None = None, fail_verification: bool = False):
        self.calls: list[tuple] = []
        self.fail_on = fail_on
        self.fail_verification = fail_verification

    async def save_answer(self, answer: SaveAnswer) -> None:
        if self.fail_on == answer.question_id:
            raise TPVUncertain("boom")
        self.calls.append(("save", answer.question_id))

    async def verification(self, reference_id, call_id, disposition_id, call_dropped) -> None:
        if self.fail_verification:
            raise TPVUncertain("boom")
        self.calls.append(("verify", reference_id, call_id, disposition_id, call_dropped))


def staged(*qids) -> list[SaveAnswer]:
    return [
        SaveAnswer(parent_lead_id=9001, lead_id=5001, question_id=q, question=f"Q{q}", answer="Yes")
        for q in qids
    ]


def run(raw_lead, outcome, port, **kw):
    script = load_lead(raw_lead)
    return asyncio.run(
        finalize(
            script,
            staged(2, 3, 4),
            outcome,
            call_sid="CA123",
            lead_reference="LR-77",
            port=port,
            policy=kw.pop("policy", POLICY),
            **kw,
        )
    )


def test_verified_commits_answers_in_order_then_verifies(raw_lead):
    port = FakePort()
    res = run(raw_lead, Outcome.VERIFIED, port)
    assert res.status == FinalStatus.FINALIZED and res.disposition_id == 279
    assert port.calls == [
        ("save", 2),
        ("save", 3),
        ("save", 4),
        ("verify", "LR-77", "CA123", 279, "no"),
    ]
    assert res.closing == "Thank you, Priya Sharma. Your enrollment is verified. Goodbye."


def test_decline_uses_policy_disposition_and_decline_message(raw_lead):
    port = FakePort()
    res = run(raw_lead, Outcome.DECLINED, port)
    assert port.calls[-1] == ("verify", "LR-77", "CA123", 301, "no")
    assert res.closing.startswith("Thank you for your time.")


def test_customer_hangup_sets_call_dropped_yes_and_no_closing(raw_lead):
    port = FakePort()
    res = run(raw_lead, Outcome.INCOMPLETE, port, hangup=True)
    assert port.calls[-1] == ("verify", "LR-77", "CA123", 310, "yes")
    assert res.closing == ""


def test_incomplete_without_hangup_writes_nothing(raw_lead):
    port = FakePort()
    res = run(raw_lead, Outcome.INCOMPLETE, port)
    assert res.status == FinalStatus.SKIPPED and port.calls == []


def test_unresolved_disposition_writes_nothing(raw_lead):
    port = FakePort()
    res = run(raw_lead, Outcome.DECLINED, port, policy=DispositionPolicy())
    assert res.status == FinalStatus.DISPOSITION_UNRESOLVED and port.calls == []


def test_first_failed_save_stops_everything(raw_lead):
    port = FakePort(fail_on=3)
    res = run(raw_lead, Outcome.VERIFIED, port)
    assert res.status == FinalStatus.COMMIT_FAILED
    assert port.calls == [("save", 2)]
    assert res.saved == ["5001:2"]


def test_already_saved_answers_are_not_resent(raw_lead):
    port = FakePort()
    res = run(raw_lead, Outcome.VERIFIED, port, already_saved={"5001:2"})
    assert port.calls[:2] == [("save", 3), ("save", 4)]
    assert res.saved == ["5001:3", "5001:4"]


def test_verification_failure_is_reported_not_retried(raw_lead):
    port = FakePort(fail_verification=True)
    res = run(raw_lead, Outcome.VERIFIED, port)
    assert res.status == FinalStatus.VERIFICATION_FAILED
    assert [c[0] for c in port.calls] == ["save", "save", "save"]


@pytest.mark.parametrize("outcome", [Outcome.VERIFIED, Outcome.DECLINED])
def test_category_is_reported(raw_lead, outcome):
    res = run(raw_lead, outcome, FakePort())
    assert res.category == ("verified" if outcome == Outcome.VERIFIED else "decline")
