"""Candidate order, the letter alternate, and lead-reference chunk joining."""

from __future__ import annotations

from claire.runtime.id_candidates import (
    LeadBuffer,
    build_candidates,
    lead_needs_hold,
)


def test_candidates_are_ordered_by_confidence_and_stop_is_the_callers_job() -> None:
    ranked = build_candidates(
        kind="agent",
        nova_text="A1309",
        nova_confidence=0.2,
        flux_text="81309",
        flux_confidence=0.9,
    )

    assert [item.value for item in ranked] == ["81309", "A1309"]
    assert ranked[0].source == "nova" or ranked[0].confidence == 0.9


def test_agent_alternate_is_added_once_after_the_recognizers() -> None:
    ranked = build_candidates(
        kind="agent",
        nova_text="A1309",
        nova_confidence=0.95,
        flux_text="A1309",
        flux_confidence=0.4,
    )

    assert [item.value for item in ranked] == ["A1309", "81309"]
    assert ranked[1].source == "alternate"


def test_client_and_lead_do_not_get_a_letter_alternate() -> None:
    ranked = build_candidates(
        kind="client",
        nova_text="101",
        nova_confidence=0.9,
        flux_text="101",
        flux_confidence=0.2,
    )

    assert [item.value for item in ranked] == ["101"]


def test_a_late_nova_final_is_not_a_candidate() -> None:
    ranked = build_candidates(
        kind="lead",
        nova_text="1010000000222",
        nova_confidence=0.99,
        flux_text="1010000000223",
        flux_confidence=0.4,
        nova_late=True,
    )

    assert [item.value for item in ranked] == ["1010000000223"]


def test_retry_candidates_try_the_new_value_before_the_concatenation() -> None:
    from claire.runtime.id_candidates import retry_candidates

    ranked = retry_candidates(["2222", "3333"], "101")

    assert ranked == ["2222", "3333", "1012222"]


def test_lead_hold_only_when_shorter_than_expected_or_minimum() -> None:
    assert lead_needs_hold("101", minimum=3, expected=13) is True
    assert lead_needs_hold("101", minimum=3, expected=None) is False
    assert lead_needs_hold("10", minimum=3, expected=None) is True
    assert lead_needs_hold("1010000000222", minimum=3, expected=13) is False


def test_a_full_rehear_does_not_replace_the_joined_chunks() -> None:
    from claire.runtime.id_candidates import continuation_piece

    assert continuation_piece("1010000000", "1010000000222") == "222"
    assert continuation_piece("101", "0000000") == "0000000"


def test_chunks_join_in_order_until_the_expected_length() -> None:
    buffer = LeadBuffer()

    first = buffer.add("101", now=0.0, expected=13, minimum=3)
    second = buffer.add("0000000", now=0.4, expected=13, minimum=3)
    third = buffer.add("222", now=0.8, expected=13, minimum=3)

    assert first.action == "hold"
    assert second.action == "hold"
    assert third.action == "ready"
    assert third.value == "1010000000222"
    assert buffer.parts == []
