"""Spec: address in any order, required street + state + zip (docs/FLOW.md, Address)."""

from claire.matching.address import (
    Address,
    AddressSlots,
    AddressStatus,
    address_from_parts,
    check_address,
    parse_record,
)

RECORD = parse_record("123 Main Street, Apt 4, Springfield, IL 62701")


def test_record_is_parsed_into_parts():
    assert RECORD == Address(
        street="123 Main Street", unit="Apt 4", city="Springfield", state="IL", zip="62701"
    )


def test_full_address_in_one_go_matches_with_spoken_forms():
    heard = Address(street="one two three main st", state="Illinois", zip="six two seven oh one")
    assert check_address(RECORD, heard).status == AddressStatus.MATCH


def test_parts_in_any_order_across_turns():
    slots = AddressSlots()
    slots.merge({"zip": "62701"})
    first = check_address(RECORD, slots.heard)
    assert first.status == AddressStatus.NEED_MORE
    assert first.missing == ["street", "state"]
    slots.merge({"state": "IL"})
    assert check_address(RECORD, slots.heard).missing == ["street"]
    slots.merge({"street": "123 Main"})  # street name without suffix still matches
    assert check_address(RECORD, slots.heard).status == AddressStatus.MATCH


def test_street_needs_house_number_and_name():
    check = check_address(RECORD, Address(street="Main Street", state="IL", zip="62701"))
    assert check.status == AddressStatus.NEED_MORE and check.missing == ["street"]


def test_wrong_house_number_is_a_mismatch():
    check = check_address(RECORD, Address(street="125 Main St", state="IL", zip="62701"))
    assert check.status == AddressStatus.MISMATCH and check.mismatched == ["street"]


def test_wrong_zip_is_a_mismatch():
    check = check_address(RECORD, Address(street="123 Main St", state="IL", zip="62702"))
    assert check.mismatched == ["zip"]


def test_directions_and_suffixes_are_normalised():
    record = parse_record("45 North Oak Avenue, Austin, TX 73301")
    heard = Address(street="45 N Oak Ave", state="texas", zip="73301")
    assert check_address(record, heard).status == AddressStatus.MATCH


def test_optional_part_mismatch_is_reported_but_does_not_block():
    heard = Address(street="123 Main St", state="IL", zip="62701", city="Chicago")
    check = check_address(RECORD, heard)
    assert check.status == AddressStatus.MATCH
    assert check.optional_mismatched == ["city"]


def test_required_parts_are_configurable():
    heard = Address(street="123 Main St", state="IL", zip="62701")
    check = check_address(RECORD, heard, required=("street", "city", "state", "zip"))
    assert check.status == AddressStatus.NEED_MORE and check.missing == ["city"]


def test_clear_drops_mismatched_parts_for_a_re_ask():
    slots = AddressSlots()
    slots.merge({"street": "125 Main St", "state": "IL", "zip": "62701"})
    slots.clear(["street"])
    assert slots.heard.street is None and slots.heard.zip == "62701"


def test_record_street_without_a_house_number_needs_only_the_name():
    """A venue or rural address: the record has no house number, so none is required."""
    record = address_from_parts(
        {
            "service_address_1": "Maryland Renaissance Festival",
            "service_city": "Annapolis",
            "service_state": "Maryland",
            "service_zipcode": "21401",
        }
    )
    heard = Address(street="Maryland Renaissance Festival", state="MD", zip="21401")
    assert check_address(record, heard).status == AddressStatus.MATCH
    wrong = Address(street="Baltimore Harbor Festival", state="MD", zip="21401")
    assert check_address(record, wrong).status == AddressStatus.MISMATCH


def test_record_with_a_house_number_still_requires_it():
    record = address_from_parts(
        {"service_address_1": "123 Main Street", "service_state": "IL", "service_zipcode": "62701"}
    )
    heard = Address(street="Main Street", state="IL", zip="62701")
    check = check_address(record, heard)
    assert check.status == AddressStatus.NEED_MORE and check.missing == ["street"]
