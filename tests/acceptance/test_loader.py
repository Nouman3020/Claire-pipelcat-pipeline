"""Spec: validate-lead -> LeadScript: preflight, rendering, conditions, dispositions.

Handover sections 4 and 6.5.

Shapes are checked against a real newdev response (tests/fixtures/validate_lead_real.json, see
test_engine_real.py). question_conditions is still ASSUMED (not seen yet): when a captured script
has conditions, update the loader AND the synthetic fixture together, then keep these behaviours.
"""

import copy

import pytest

from claire.domain.models import IdentityKind, QuestionType
from claire.script.loader import (
    DispositionPolicy,
    ScriptPreflightError,
    apply_edits,
    edit_meta_key,
    eligible,
    load_lead,
    render,
    select_disposition,
    spoken_template,
)


def test_loads_questions_in_order_with_composite_keys(raw_lead):
    s = load_lead(raw_lead)
    assert [q.key for q in s.questions] == [f"5001:{i}" for i in range(1, 9)]
    assert s.parent_lead_id == 9001
    assert s.questions[0].qtype == QuestionType.STATEMENT


def test_identity_questions_are_detected(raw_lead):
    s = load_lead(raw_lead)
    name_q, addr_q = s.questions[1], s.questions[2]
    assert (name_q.identity, name_q.identity_tag) == (IdentityKind.NAME, "[CUSTOMER_NAME]")
    assert (addr_q.identity, addr_q.identity_tag) == (IdentityKind.ADDRESS, "[SERVICE_ADDRESS]")
    assert s.questions[3].identity is None  # yes/no confirmations are not identity captures


def test_flags_and_editable_fields(raw_lead):
    q = load_lead(raw_lead).questions[3]
    assert q.is_editable and q.continue_on_negative
    assert [(f.field_id, f.label, f.metas) for f in q.editable_fields] == [
        (21, "Email", {"value": "priya@gmail.com"})
    ]


def test_render_fills_tags_including_spaced_tag_names(raw_lead):
    s = load_lead(raw_lead)
    assert render(s, s.questions[4].text, 5001) == (
        "Do you authorize the switch to the 12 month plan at 11.9 cents per kilowatt hour?"
    )
    assert render(s, s.verification_message) == (
        "Thank you, Priya Sharma. Your enrollment is verified. Goodbye."
    )


def test_apply_edits_changes_later_renders_and_field_copies(raw_lead):
    s = load_lead(raw_lead)
    apply_edits(s, 5001, 21, {"value": "p@x.com"})
    assert render(s, s.questions[6].text, 5001) == "Can we send your bills to p@x.com?"
    assert s.questions[3].editable_fields[0].metas == {"value": "p@x.com"}


def test_apply_edits_updates_composite_parts(raw_lead):
    s = load_lead(raw_lead)
    apply_edits(s, 5001, 12, {"service_zipcode": "62704"})
    assert s.enrollment[5001]["[SERVICE_ADDRESS]"].parts["service_zipcode"] == "62704"


def test_edit_meta_key_maps_generic_value_to_label():
    assert edit_meta_key("value", "Email") == "email"
    assert edit_meta_key("value", "Account Number") == "account_number"
    assert edit_meta_key("service_zipcode", "Service and Billing address") == "service_zipcode"


def test_agent_only_hint_is_never_spoken(raw_lead):
    s = load_lead(raw_lead)
    q = s.questions[1]
    assert q.text.endswith("([CUSTOMER_NAME])")
    assert q.spoken == "Can you please state your full name?"
    assert spoken_template("State your address. ( [A] [B] )") == "State your address."
    assert spoken_template("Pick (1) option") == "Pick (1) option"  # only tag-only brackets


def test_null_tag_renders_empty_and_spacing_is_tidied(raw_lead):
    raw_lead["tags"]["5001"]["[RATE]"] = None
    s = load_lead(raw_lead)
    assert render(s, s.questions[4].text, 5001) == (
        "Do you authorize the switch to the 12 month plan at per kilowatt hour?"
    )


def test_conditions_and_eligibility(raw_lead):
    q7 = load_lead(raw_lead).questions[6]
    assert [(c.question_key, c.expected) for c in q7.conditions] == [("5001:6", "positive")]
    assert eligible(q7, {"5001:6": "positive"})
    assert not eligible(q7, {"5001:6": "negative"})
    assert not eligible(q7, {})
    q7.condition_operator = "OR"
    q7.conditions.append(q7.conditions[0].model_copy(update={"question_key": "5001:5"}))
    assert eligible(q7, {"5001:5": "positive"})


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.update(isValid=False),
        lambda r: r.update(questions=[]),
        lambda r: r.pop("parentLeadId"),
        lambda r: r["questions"][4].update(question="Rate is [UNKNOWN_TAG]?"),
        lambda r: r["questions"][4].update(question_type="multiple_choice"),
        lambda r: r["questions"][4].update(positive_ans=""),
        lambda r: r["questions"][2].update(questionId=2),  # duplicate key
        lambda r: r["questions"][3].update(editable_field_details=[]),  # editable without fields
        lambda r: r["questions"][6]["question_conditions"][0].update(
            questionId=8
        ),  # later question
        lambda r: r["closingScripts"].update(declineMessage="Bye [NOPE]"),
    ],
)
def test_preflight_rejects_unsafe_scripts(raw_lead, mutate):
    raw = copy.deepcopy(raw_lead)
    mutate(raw)
    with pytest.raises(ScriptPreflightError):
        load_lead(raw)


def test_verified_disposition_comes_from_the_response(raw_lead):
    s = load_lead(raw_lead)
    assert select_disposition(s, "verified", DispositionPolicy()) == 279


def test_decline_and_hangup_need_an_approved_policy(raw_lead):
    s = load_lead(raw_lead)
    assert select_disposition(s, "decline", DispositionPolicy()) is None
    assert select_disposition(s, "customerhangup", DispositionPolicy()) is None
    policy = DispositionPolicy(
        approved=True,
        descriptions={"decline": "customer declined", "customerhangup": "Customer hung up"},
    )
    assert select_disposition(s, "decline", policy) == 301
    assert select_disposition(s, "customerhangup", policy) == 310


def test_agent_decline_is_never_used_for_a_customer_decline(raw_lead):
    s = load_lead(raw_lead)
    policy = DispositionPolicy(approved=True, descriptions={"decline": "Lead declined by Agent"})
    assert select_disposition(s, "decline", policy) is None


def test_unapproved_policy_is_ignored(raw_lead):
    s = load_lead(raw_lead)
    policy = DispositionPolicy(approved=False, descriptions={"decline": "Customer declined"})
    assert select_disposition(s, "decline", policy) is None
