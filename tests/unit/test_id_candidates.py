"""Candidate order, digit-run and letter swaps, and lead-reference chunk joining."""

from __future__ import annotations

from claire.runtime.id_candidates import (
    LeadBuffer,
    build_candidates,
    lead_needs_hold,
    ordered_attempts,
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


def test_recognizers_do_not_get_a_blind_first_character_alternate() -> None:
    ranked = build_candidates(
        kind="agent",
        nova_text="A1309",
        nova_confidence=0.95,
        flux_text="A1309",
        flux_confidence=0.4,
    )

    assert [item.value for item in ranked] == ["A1309"]


def test_client_and_lead_do_not_get_a_letter_alternate() -> None:
    ranked = build_candidates(
        kind="client",
        nova_text="101",
        nova_confidence=0.9,
        flux_text="101",
        flux_confidence=0.2,
    )

    assert [item.value for item in ranked] == ["101"]


def test_a_short_zero_run_tries_plus_one_before_minus_one() -> None:
    attempts = ordered_attempts("lead", ["101000000222"])

    assert [(item.value, item.variant) for item in attempts] == [
        ("101000000222", "none"),
        ("1010000000222", "run_plus"),
        ("10100000222", "run_minus"),
    ]


def test_a_value_that_is_also_a_base_keeps_the_base_label() -> None:
    attempts = ordered_attempts("lead", ["101000000222", "1010000000222"])

    by_value = {item.value: item.variant for item in attempts}
    assert by_value["1010000000222"] == "none"
    assert by_value["101000000222"] == "none"


def test_low_confidence_eight_swaps_to_a_before_other_letters() -> None:
    attempts = ordered_attempts(
        "agent",
        ["81309"],
        flux="81309",
        nova="81309",
        flux_confidence=[0.46, 0.95, 0.95, 0.95, 0.95],
    )

    assert [item.value for item in attempts][:2] == ["81309", "A1309"]
    assert attempts[1].variant == "letter_swap"


def test_low_confidence_d_swaps_to_b_first() -> None:
    attempts = ordered_attempts(
        "agent",
        ["DT248"],
        flux="DT248",
        nova="DT248",
        flux_confidence=[0.4, 0.95, 0.99, 0.99, 0.99],
    )

    assert [item.value for item in attempts][1] == "BT248"
    assert attempts[1].variant == "letter_swap"


def test_a_clearly_heard_id_gets_no_letter_swaps() -> None:
    attempts = ordered_attempts(
        "agent",
        ["A1309"],
        flux="A1309",
        nova="A1309",
        flux_confidence=[0.95, 0.95, 0.95, 0.95, 0.95],
        nova_confidence=[0.91, 0.99, 0.99, 0.99, 0.99],
    )

    assert [(item.value, item.variant) for item in attempts] == [("A1309", "none")]


def test_a_confident_digit_run_still_gets_run_variants() -> None:
    attempts = ordered_attempts(
        "lead",
        ["101000000222"],
        flux="101000000222",
        nova="101000000222",
        flux_confidence=[0.95] * 12,
    )

    assert [item.variant for item in attempts] == ["none", "run_plus", "run_minus"]


def test_disagreement_opens_one_swap_and_the_list_stops_at_three() -> None:
    attempts = ordered_attempts("agent", ["AB2", "AB1"], flux="AB2", nova="AB1")

    assert [item.value for item in attempts] == ["AB2", "AB1", "ABU"]
    assert len(attempts) == 3


def test_a_rejected_value_is_not_listed_again() -> None:
    attempts = ordered_attempts("agent", ["81309", "A1309"], rejected={"81309", "A1309"})

    assert attempts == []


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
