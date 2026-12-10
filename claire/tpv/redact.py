"""Replace captured enrollment values with one realistic fake persona.

Only enrollment_tags `value` / `field_details[].meta_value` and
`editable_field_details[].field_meta_details[].meta_value` are rewritten.
The same real value always becomes the same fake. Keys, labels, questions,
answers, other tags, and address_type are left untouched.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import date
from typing import Any

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE = re.compile(r"^[+\d\s().\-]+$")
_ZIP = re.compile(r"^\d{5}(?:-\d{4})?$")
_STATE = re.compile(r"^[A-Za-z]{2}$")

_PEOPLE = (
    {
        "first": "Jordan",
        "middle": "Lee",
        "last": "Nguyen",
        "email": "jordan.nguyen@example.com",
        "phone": "3125550148",
        "dob": date(1986, 4, 17),
    },
    {
        "first": "Alex",
        "middle": "Quinn",
        "last": "Patel",
        "email": "alex.patel@example.com",
        "phone": "4155550198",
        "dob": date(1991, 11, 2),
    },
)
_PLACES = (
    {
        "line1": "1842 Maple Avenue",
        "line2": "Apt 4",
        "city": "Springfield",
        "county": "Sangamon",
        "state": "Illinois",
        "code": "IL",
        "zip": "62704",
        "zip4": "62704-1208",
        "country_short": "USA",
        "country_long": "United States",
        "lat": "39.781721",
        "lng": "-89.650148",
        "full": "1842 Maple Avenue, Springfield, IL 62704",
    },
    {
        "line1": "908 Cedar Street",
        "line2": "Unit 2",
        "city": "Madison",
        "county": "Dane",
        "state": "Wisconsin",
        "code": "WI",
        "zip": "53703",
        "zip4": "53703-1001",
        "country_short": "USA",
        "country_long": "United States",
        "lat": "43.073051",
        "lng": "-89.401230",
        "full": "908 Cedar Street, Madison, WI 53703",
    },
)
_WORDS = ("Primary", "Standard", "Active", "North", "Sample")
_YES = {"yes": "No", "no": "Yes", "y": "N", "n": "Y"}
_LANG = {"english": "Spanish", "spanish": "English", "en": "es", "es": "en"}
_REL = {"self": "Spouse", "spouse": "Self", "owner": "Spouse"}


def redact_captured(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a copy with enrollment values replaced. Does not mutate `payload`."""
    cloned = copy.deepcopy(payload)
    fields = _targets(cloned)
    planner = _Planner()
    planner.seed([(str(container[key]), hint) for container, key, hint in fields])
    for container, key, hint in fields:
        original = container[key]
        if not isinstance(original, str) or original == "":
            continue
        container[key] = planner.fake(original, hint)
    return cloned


def leftover_paths(original: dict[str, Any], redacted: dict[str, Any]) -> list[str]:
    """Paths in `redacted` that still contain a replaced value of 3+ characters."""
    needles = _replaced_needles(original, redacted)
    if not needles:
        return []
    found: list[str] = []
    _scan(redacted, "$", needles, found)
    return found


def residual_line(paths: list[str]) -> str:
    """Status line naming paths only. Never includes a replaced value."""
    return "redaction residual at " + ", ".join(paths)


def _replaced_needles(original: dict[str, Any], redacted: dict[str, Any]) -> list[str]:
    needles: list[str] = []
    seen: set[str] = set()
    pairs = zip(_targets(original), _targets(redacted), strict=True)
    for (src, key, _), (dst, dst_key, _) in pairs:
        before = src[key]
        after = dst[dst_key]
        if not isinstance(before, str) or not isinstance(after, str) or before == after:
            continue
        for candidate in (before, before.strip()):
            if len(candidate) < 3:
                continue
            folded = candidate.casefold()
            if folded in seen:
                continue
            seen.add(folded)
            needles.append(candidate)
    return needles


def _scan(node: Any, path: str, needles: list[str], found: list[str]) -> None:
    if isinstance(node, dict):
        for key, child in node.items():
            key_text = key if isinstance(key, str) else str(key)
            child_path = _join(path, key_text, needles)
            if _hit(key_text, needles):
                _add(found, child_path)
            _scan(child, child_path, needles, found)
        return
    if isinstance(node, list):
        for index, child in enumerate(node):
            _scan(child, f"{path}[{index}]", needles, found)
        return
    if isinstance(node, str):
        text = node
    elif node is None or isinstance(node, bool):
        return
    else:
        text = json.dumps(node)
    if _hit(text, needles):
        _add(found, path)


def _join(parent: str, key: str, needles: list[str]) -> str:
    shown = "<redacted>" if _hit(key, needles) else key
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", shown):
        return f"{parent}.{shown}"
    escaped = shown.replace("\\", "\\\\").replace('"', '\\"')
    return f'{parent}["{escaped}"]'


def _hit(text: str, needles: list[str]) -> bool:
    folded = text.casefold()
    return any(needle.casefold() in folded for needle in needles)


def _add(found: list[str], path: str) -> None:
    if path not in found:
        found.append(path)


def _targets(payload: dict[str, Any]) -> list[tuple[dict[str, Any], str, str]]:
    found: list[tuple[dict[str, Any], str, str]] = []
    tags = payload.get("tags")
    if isinstance(tags, dict):
        for lead_tags in tags.values():
            if not isinstance(lead_tags, dict):
                continue
            enrollment = lead_tags.get("enrollment_tags")
            if not isinstance(enrollment, dict):
                continue
            for tag, obj in enrollment.items():
                if not isinstance(obj, dict):
                    continue
                hint = " ".join(
                    str(part) for part in (tag, obj.get("label", ""), obj.get("meta_key", ""))
                )
                if isinstance(obj.get("value"), str):
                    found.append((obj, "value", hint))
                for detail in obj.get("field_details") or []:
                    if (
                        isinstance(detail, dict)
                        and isinstance(detail.get("meta_value"), str)
                        and not _is_address_type(detail.get("meta_key"))
                    ):
                        detail_hint = f"{hint} {detail.get('meta_key', '')}"
                        found.append((detail, "meta_value", detail_hint))
    for question in payload.get("questions") or []:
        if not isinstance(question, dict):
            continue
        for editable in question.get("editable_field_details") or []:
            if not isinstance(editable, dict):
                continue
            label = str(editable.get("field_label") or "")
            for detail in editable.get("field_meta_details") or []:
                if (
                    isinstance(detail, dict)
                    and isinstance(detail.get("meta_value"), str)
                    and not _is_address_type(detail.get("meta_key"))
                ):
                    hint = f"{label} {detail.get('meta_key', '')}"
                    found.append((detail, "meta_value", hint))
    return found


class _Planner:
    def __init__(self) -> None:
        self._map: dict[str, str] = {}
        self._digit_n = 0
        self._text_n = 0

    def seed(self, fields: list[tuple[str, str]]) -> None:
        grouped: dict[int, dict[str, str]] = {}
        emails: dict[int, list[str]] = {}
        for value, hint in fields:
            if not value:
                continue
            kind = _kind(value, hint)
            if kind in {"first", "middle", "last", "full"}:
                slot = _person_slot(hint)
                grouped.setdefault(slot, {}).setdefault(kind, value)
            elif kind == "email":
                emails.setdefault(_person_slot(hint), [])
                if value not in emails[_person_slot(hint)]:
                    emails[_person_slot(hint)].append(value)
        for slot, parts in grouped.items():
            person = _PEOPLE[slot % len(_PEOPLE)]
            if "first" in parts:
                self._put(parts["first"], person["first"], tuple(item["first"] for item in _PEOPLE))
            if "middle" in parts:
                middles = tuple(item["middle"] for item in _PEOPLE)
                self._put(parts["middle"], person["middle"], middles)
            if "last" in parts:
                self._put(parts["last"], person["last"], tuple(item["last"] for item in _PEOPLE))
            first, middle, last = parts.get("first"), parts.get("middle"), parts.get("last")
            if first and last:
                fake_first = self._map[first]
                fake_last = self._map[last]
                self._put(f"{first} {last}", f"{fake_first} {fake_last}", (person["first"],))
            if first and middle and last:
                composed = f"{first} {middle} {last}"
                fake = f"{self._map[first]} {self._map[middle]} {self._map[last]}"
                self._put(composed, fake, (person["first"],))
            if "full" in parts and parts["full"] not in self._map:
                full = (
                    f"{person['first']} {person['middle']} {person['last']}"
                    if middle
                    else f"{person['first']} {person['last']}"
                )
                names = tuple(f"{item['first']} {item['last']}" for item in _PEOPLE)
                self._put(parts["full"], full, names)
        for slot, values in emails.items():
            for offset, value in enumerate(values):
                person = _PEOPLE[(slot + offset) % len(_PEOPLE)]
                self._put(value, person["email"], tuple(item["email"] for item in _PEOPLE))

    def fake(self, value: str, hint: str) -> str:
        cached = self._map.get(value)
        if cached is not None:
            return cached
        kind = _kind(value, hint)
        generated = self._generate(kind, value, hint)
        self._put(value, generated, (generated,))
        return self._map[value]

    def _generate(self, kind: str, value: str, hint: str) -> str:
        person = _PEOPLE[_person_slot(hint) % len(_PEOPLE)]
        place = _PLACES[_address_slot(hint) % len(_PLACES)]
        if kind == "email":
            return person["email"]
        if kind == "phone":
            return _overlay_digits(value, _phone_digits(value, person["phone"]))
        if kind == "date":
            rendered = _format_date(value, person["dob"])
            if rendered == value:
                other = _PEOPLE[(_person_slot(hint) + 1) % len(_PEOPLE)]["dob"]
                rendered = _format_date(value, other)
            return rendered
        if kind == "zip":
            return place["zip4"] if "-" in value else place["zip"]
        if kind == "state_code":
            return _match_case(value, place["code"])
        if kind == "state":
            return place["state"]
        if kind == "lat":
            return _decimals(value, place["lat"])
        if kind == "lng":
            return _decimals(value, place["lng"])
        if kind == "digits":
            return self._digits(value)
        if kind == "first":
            return person["first"]
        if kind == "middle":
            return person["middle"]
        if kind == "last":
            return person["last"]
        if kind == "full":
            return f"{person['first']} {person['last']}"
        if kind == "line1":
            return place["line1"]
        if kind == "line2":
            return place["line2"]
        if kind == "city":
            return place["city"]
        if kind == "county":
            return place["county"]
        if kind == "country":
            return place["country_short"] if len(value.strip()) <= 3 else place["country_long"]
        if kind == "full_address":
            return place["full"]
        if kind == "language":
            return _cased(value, _LANG.get(value.strip().lower(), "Spanish"))
        if kind == "relationship":
            return _cased(value, _REL.get(value.strip().lower(), "Spouse"))
        if kind == "yesno":
            return _cased(value, _YES.get(value.strip().lower(), "Yes"))
        word = _WORDS[self._text_n % len(_WORDS)]
        self._text_n += 1
        if word == value:
            word = _WORDS[(self._text_n) % len(_WORDS)]
        return f"{word} Record" if " " in value.strip() else word

    def _digits(self, value: str) -> str:
        self._digit_n += 1
        base = f"{1002847390 + self._digit_n}"
        text = (base * ((len(value) // len(base)) + 1))[: len(value)]
        if text == value:
            return "9" * len(value)
        return text

    def _put(self, real: str, fake: str, alternates: tuple[str, ...]) -> None:
        if fake == real:
            for alternate in alternates:
                if alternate != real:
                    fake = alternate
                    break
        self._map[real] = fake


def _is_address_type(meta_key: object) -> bool:
    return str(meta_key or "").lower().replace("-", "_") == "address_type"


def _hint_tokens(hint: str) -> list[str]:
    return [
        re.sub(r"[^a-z0-9]+", "", part.lower())
        for part in re.split(r"[\s_>\-]+", hint)
        if re.sub(r"[^a-z0-9]+", "", part.lower())
    ]


def _kind(value: str, hint: str) -> str:
    tokens = _hint_tokens(hint)
    blob = "".join(tokens)
    last = tokens[-1] if tokens else ""
    if _EMAIL.fullmatch(value) or "email" in tokens:
        return "email"
    if _is_phone(value) or "phone" in tokens:
        return "phone"
    if _is_date(value) or "dob" in tokens or "dateofbirth" in tokens or "birthdate" in tokens:
        return "date"
    if _ZIP.fullmatch(value) or "zip" in tokens or "zipcode" in tokens:
        return "zip"
    if "firstname" in tokens or last == "firstname":
        return "first"
    if "middlename" in tokens or "middle" in tokens:
        return "middle"
    if "lastname" in tokens or last == "lastname":
        return "last"
    named = "name" in tokens or "fullname" in tokens or "customername" in tokens
    if named and "username" not in tokens:
        return "full"
    if blob.endswith("address2") or blob.endswith("line2") or "line2" in tokens:
        return "line2"
    if blob.endswith("address1") or blob.endswith("line1") or "line1" in tokens:
        return "line1"
    if last in {"lat", "latitude"} or "latitude" in tokens:
        return "lat"
    if last in {"lng", "long", "longitude"} or "longitude" in tokens:
        return "lng"
    if _is_coord(value):
        return "lng" if value.strip().startswith("-") else "lat"
    if "city" in tokens:
        return "city"
    if "county" in tokens:
        return "county"
    if "country" in tokens:
        return "country"
    if "state" in tokens or last == "shortstate":
        return "state_code" if len(value.strip()) == 2 or last == "shortstate" else "state"
    if "language" in tokens:
        return "language"
    if "relationship" in tokens:
        return "relationship"
    if "address" in tokens:
        return "full_address"
    if value.isdigit():
        return "digits"
    if value.strip().lower() in _YES:
        return "yesno"
    return "text"


def _person_slot(hint: str) -> int:
    return 1 if "authorizer" in hint.lower() else 0


def _address_slot(hint: str) -> int:
    tail = hint.lower().split("->")[-1]
    compact = re.sub(r"[^a-z0-9]+", "", tail)
    if compact.startswith("billing"):
        return 1
    return 0


def _is_phone(value: str) -> bool:
    digits = re.sub(r"\D", "", value)
    return 10 <= len(digits) <= 15 and _PHONE.fullmatch(value) is not None


def _is_date(value: str) -> bool:
    return _date_format(value) is not None


def _is_coord(value: str) -> bool:
    return re.fullmatch(r"-?\d+\.\d{4,}", value.strip()) is not None


def _date_format(value: str) -> str | None:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return "%Y-%m-%d"
    if re.fullmatch(r"\d{2}/\d{2}/\d{4}", value):
        return "%m/%d/%Y"
    if re.fullmatch(r"\d{2}-\d{2}-\d{4}", value):
        return "%m-%d-%Y"
    if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", value):
        return "%m/%d/%Y"
    return None


def _format_date(value: str, day: date) -> str:
    fmt = _date_format(value)
    if fmt is None:
        return day.isoformat()
    rendered = day.strftime(fmt)
    if _parse_date(rendered, fmt) != day:
        return day.isoformat()
    return rendered


def _parse_date(value: str, fmt: str) -> date | None:
    try:
        if fmt == "%Y-%m-%d":
            year, month, day_n = (int(part) for part in value.split("-"))
        elif fmt == "%m/%d/%Y":
            month, day_n, year = (int(part) for part in value.split("/"))
        elif fmt == "%m-%d-%Y":
            month, day_n, year = (int(part) for part in value.split("-"))
        else:
            return None
        return date(year, month, day_n)
    except ValueError:
        return None


def _phone_digits(value: str, base: str) -> str:
    count = len(re.sub(r"\D", "", value))
    if count == 11:
        return "1" + base
    if count <= 10:
        return base[:count]
    return (base * 3)[:count]


def _overlay_digits(template: str, digits: str) -> str:
    index = 0
    chars: list[str] = []
    for char in template:
        if char.isdigit():
            chars.append(digits[index] if index < len(digits) else "0")
            index += 1
        else:
            chars.append(char)
    return "".join(chars)


def _decimals(value: str, raw: str) -> str:
    if "." not in value:
        return raw.split(".", 1)[0]
    places = len(value.split(".", 1)[1])
    return f"{float(raw):.{places}f}"


def _match_case(sample: str, fake: str) -> str:
    if sample.isupper():
        return fake.upper()
    if sample.islower():
        return fake.lower()
    return fake


def _cased(sample: str, fake: str) -> str:
    stripped = sample.strip()
    if stripped.isupper():
        return fake.upper()
    if stripped.islower():
        return fake.lower()
    if stripped.istitle():
        return fake.title()
    return fake
