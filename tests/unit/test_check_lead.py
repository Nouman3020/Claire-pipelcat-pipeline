"""The lead check finds stale copies and never prints a value."""

import importlib.util
import json
from pathlib import Path

from claire.script.loader import load_lead

_SCRIPT = Path(__file__).parents[2] / "scripts" / "check_lead.py"
_RAW = json.loads((Path(__file__).parents[1] / "fixtures" / "validate_lead_real.json").read_text())
_VALUES = ("Priya", "Sharma", "Maria", "Lopez", "62701", "Springfield", "gmail")


def _report(raw: dict) -> list[str]:
    spec = importlib.util.spec_from_file_location("check_lead", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.lead_report(load_lead(raw))


def _no_values(lines: list[str]) -> None:
    text = "\n".join(lines)
    assert not any(v.lower() in text.lower() for v in _VALUES), text


def test_a_consistent_lead_reports_all_copies_agree() -> None:
    lines = _report(_RAW)
    assert lines[-1] == "all copies agree"
    assert any("name: checked against [ACCOUNT HOLDER FULL NAME]" in line for line in lines)
    _no_values(lines)


def test_a_full_name_changed_without_its_fields_is_reported() -> None:
    raw = json.loads(json.dumps(_RAW))
    raw["tags"]["15368"]["enrollment_tags"]["[ACCOUNT HOLDER FULL NAME]"]["value"] = "Maria Lopez"
    lines = _report(raw)
    assert any("full name and the first/last name fields" in line for line in lines)
    assert any("[AUTHORIZER'S NAME] differs" in line for line in lines)
    _no_values(lines)


def test_an_address_changed_without_its_fields_is_reported() -> None:
    raw = json.loads(json.dumps(_RAW))
    tag = raw["tags"]["15368"]["enrollment_tags"]["[SERVICE AND BILLING ADDRESS]"]
    tag["value"] = tag["value"].replace("62701", "62702")
    lines = _report(raw)
    assert any("address:" in line and "zip" in line for line in lines)
    _no_values([line for line in lines if "62702" not in line])
