"""Dated phone, email and postal address versions for a patient role."""

from datetime import date
import json
import re
import unicodedata
from uuid import uuid4

from .dated_versions import (
    is_current as _current, new_version as _version, previous_version as _previous, windows as _windows,
)
from .transport import ApiFault, closed_fields, opaque_id


PROJECTIONS = {"phone": "phones", "email": "emails", "postal_address": "postal_addresses"}
PHONE_USES = {"home", "work", "mobile", "other"}
POSTAL_USES = {"home", "mailing", "work", "other"}
DOCTYPE = "Registry Contact Version"


def _day(value):
    try:
        if not isinstance(value, str):
            raise ValueError
        parsed = date.fromisoformat(value)
        if parsed.year < 1000 or parsed.isoformat() != value:
            raise ValueError
    except ValueError:
        raise ApiFault(400, "invalid_request") from None
    return value


def _text(value, *, limit=140):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > limit
        or any(unicodedata.category(char) in {"Cc", "Cs"} for char in value)
    ):
        raise ApiFault(400, "invalid_request")
    return value.strip()


def _preferred(value):
    if type(value) is not bool:
        raise ApiFault(400, "invalid_request")
    return value


def _use(value, permitted):
    if not isinstance(value, str) or value not in permitted:
        raise ApiFault(400, "invalid_request")
    return value


def parse_values(kind, values):
    if kind == "phone":
        closed_fields(values, {"use", "number", "preferred"})
        number = _text(values["number"], limit=32)
        if (
            not re.fullmatch(r"\+?[0-9(). -]+", number)
            or not 7 <= sum(char.isdigit() for char in number) <= 15
        ):
            raise ApiFault(400, "invalid_request")
        return {
            "use": _use(values["use"], PHONE_USES), "number": number,
            "preferred": _preferred(values["preferred"]),
        }

    if kind == "email":
        closed_fields(values, {"address"})
        address = _text(values["address"], limit=254)
        if not re.fullmatch(r"[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+", address):
            raise ApiFault(400, "invalid_request")
        return {"address": address}

    closed_fields(
        values, {"use", "lines", "city", "country", "preferred"}, {"region", "postal_code"}
    )
    lines = values["lines"]
    country = values["country"]
    if (
        not isinstance(lines, list)
        or not 1 <= len(lines) <= 4
        or not isinstance(country, str)
        or not re.fullmatch(r"[A-Z]{2}", country)
    ):
        raise ApiFault(400, "invalid_request")
    return {
        "use": _use(values["use"], POSTAL_USES),
        "lines": [_text(line) for line in lines],
        "city": _text(values["city"]),
        "country": country,
        "preferred": _preferred(values["preferred"]),
        **{key: _text(values[key]) for key in ("region", "postal_code") if key in values},
    }


def _load(patient):
    import frappe

    rows = frappe.db.sql(
        """
        SELECT name AS version_id, fact_id, fact_kind, sequence, effective_on,
               effective_through, active, values_json
          FROM `tabRegistry Contact Version`
         WHERE practice = %s AND patient = %s
         ORDER BY fact_id, effective_on, sequence FOR UPDATE
        """,
        (patient["practice_id"], patient["patient_id"]),
        as_dict=True,
    )
    return [
        {
            "fact_id": row.fact_id,
            "version_id": row.version_id,
            "fact_kind": row.fact_kind,
            "sequence": row.sequence,
            "effective_on": str(row.effective_on),
            "effective_through": str(row.effective_through) if row.effective_through else None,
            "active": bool(row.active),
            "values": json.loads(row.values_json),
        }
        for row in rows
    ]


def _append(patient, row):
    import frappe

    frappe.get_doc({
        "doctype": DOCTYPE,
        "practice": patient["practice_id"],
        "patient": patient["patient_id"],
        **{key: value for key, value in row.items() if key not in {"version_id", "values"}},
        "values_json": json.dumps(row["values"], ensure_ascii=False, separators=(",", ":")),
    }).insert(ignore_permissions=True, set_name=row["version_id"])


def project(patient, *, as_of, include_history=False):
    """Return only this patient role's current contacts and requested history."""
    as_of = _day(as_of)
    windows = _windows(_load(patient))
    result = {key: [] for key in PROJECTIONS.values()}
    for window in windows:
        if _current(window, as_of):
            result[PROJECTIONS[window["fact_kind"]]].append(window)
    if include_history:
        result["history"] = windows
    return result


def _overlaps(left, right):
    return (
        (left["effective_through"] is None or right["effective_on"] <= left["effective_through"])
        and (right["effective_through"] is None or left["effective_on"] <= right["effective_through"])
    )


def _demotions(rows, windows, primary):
    before, versions = [], []
    for item in windows:
        if (
            item["fact_id"] == primary["fact_id"]
            or item["fact_kind"] != primary["fact_kind"]
            or item.get("superseded")
            or not item["active"]
            or not item["values"].get("preferred")
            or item["values"]["use"] != primary["values"]["use"]
            or not _overlaps(item, primary)
        ):
            continue
        if item["effective_on"] > primary["effective_on"]:
            raise ApiFault(409, "action_held")
        before.append(item)
        versions.append(_version(
            rows, item["fact_kind"], item["fact_id"], primary["effective_on"],
            item["effective_through"], active=True, values={**item["values"], "preferred": False},
        ))
    return before, versions


def change(patient, *, fact_kind, action, effective_on, effective_through=None, fact_id=None, values=None):
    """Append contact and preference changes inside the caller's locked transaction."""
    if (
        not isinstance(fact_kind, str)
        or fact_kind not in PROJECTIONS
        or action not in ("create", "revise", "deactivate", "reactivate")
    ):
        raise ApiFault(400, "invalid_request")
    start = _day(effective_on)
    end = _day(effective_through) if effective_through is not None else None
    if (end is not None and end < start) or (action == "deactivate" and end is not None):
        raise ApiFault(400, "invalid_request")

    rows = _load(patient)
    windows = _windows(rows)
    before = []
    if action == "create":
        if fact_id is not None:
            raise ApiFault(400, "invalid_request")
        fact_id = uuid4().hex
    else:
        previous = _previous(windows, fact_kind, opaque_id(fact_id), start)
        active = _current(previous, start)
        if active == (action == "reactivate"):
            raise ApiFault(409, "action_held")
        before.append(previous)

    if action in ("create", "revise"):
        typed_values = parse_values(fact_kind, values)
    else:
        if values is not None:
            raise ApiFault(400, "invalid_request")
        typed_values = previous["values"]

    primary = _version(rows, fact_kind, fact_id, start, end, active=action != "deactivate", values=typed_values)
    versions = [primary]
    projected = _windows([*rows, primary])
    successor = next(item for item in projected if item["version_id"] == primary["version_id"])
    if successor["active"] and typed_values.get("preferred"):
        changed_before, demoted = _demotions(rows, windows, successor)
        before.extend(changed_before)
        versions.extend(demoted)

    after_ids = {version["version_id"] for version in versions}
    after = [item for item in _windows([*rows, *versions]) if item["version_id"] in after_ids]
    for version in versions:
        _append(patient, version)
    return {"before": before, "after": after, "result": successor}
