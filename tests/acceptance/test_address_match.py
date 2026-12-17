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


# ----------------------------------------------- how people actually say the street

VENUE = address_from_parts(
    {
        "service_address_1": "Lakeview Harvest Fair",
        "service_city": "Fairtown",
        "service_state": "Ohio",
        "service_zipcode": "43001",
    }
)


def _street(record: Address, street: str, state: str, zip_: str) -> AddressStatus:
    return check_address(record, Address(street=street, state=state, zip=zip_)).status


def test_lead_in_words_before_the_street_are_ignored():
    for said in ("it's 123 Main Street", "My address is 123 Main St.", "um, it is 123 Main St"):
        assert _street(RECORD, said, "IL", "62701") == AddressStatus.MATCH, said


def test_a_named_place_is_found_inside_a_longer_answer():
    """Record street with no house number (a venue): the name inside a longer answer is a match."""
    for said in (
        "the Lakeview Harvest Fair grounds",
        "Lakeview Harvest Fair, Fairtown, Ohio",
        "it's at the Lakeview Harvest Fare",  # one word misheard on the line
    ):
        assert _street(VENUE, said, "OH", "43001") == AddressStatus.MATCH, said


def test_a_different_named_place_is_still_a_mismatch():
    for said in ("Riverside Spring Fair", "Lakeview Mall", "the harvest fair"):
        assert _street(VENUE, said, "OH", "43001") == AddressStatus.MISMATCH, said


# "Partly right": something the caller said fits the record, so Claire asks once for the
# full address instead of counting a wrong try.


def test_a_correct_part_makes_the_answer_partly_right():
    assert check_address(RECORD, Address(zip="62701")).partly
    assert check_address(RECORD, Address(state="Illinois")).partly
    assert check_address(RECORD, Address(city="Springfield")).partly


def test_the_street_name_without_its_number_is_partly_right():
    check = check_address(RECORD, Address(street="Main Street"))
    assert check.missing == ["street", "state", "zip"]
    assert check.partly


def test_a_close_street_with_the_wrong_number_is_partly_right():
    check = check_address(RECORD, Address(street="125 Main St"))
    assert check.mismatched == ["street"]
    assert check.partly


def test_the_right_house_number_on_a_different_street_is_partly_right():
    assert check_address(RECORD, Address(street="123 Oak Avenue")).partly


def test_nothing_that_fits_is_not_partly_right():
    heard = Address(street="45 N Oak Ave", city="Dallas", state="TX", zip="75001")
    check = check_address(RECORD, heard)
    assert check.status == AddressStatus.MISMATCH
    assert not check.partly
    assert not check_address(RECORD, Address()).partly
