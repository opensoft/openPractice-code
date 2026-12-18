"""One current administrative projection for the initial link and later publications."""

from . import contacts, privacy
from .ehr_link import _snapshot
from open_practice.ehr_contract import EhrRefusal


def _address(value):
    return {
        **{key: value[key] for key in ("use", "lines", "city", "country", "preferred", "postal_code") if key in value},
        **({"state": value["region"]} if "region" in value else {}),
    }


def _telecom(kind, value):
    if kind == "email":
        return {"system": "email", "value": value["address"]}
    return {"system": "phone", "value": value["number"], "preferred": value["preferred"], "use": value["use"]}


def _period(row):
    period = {"start": row["effective_on"]}
    if row["effective_through"]:
        period["end"] = row["effective_through"]
    return period


def _confidential(patient, day):
    own, inherited, _ = privacy._delivery_policies(patient["practice_id"], patient["party_id"], "patient", day)
    restrictions = set(inherited)
    alternatives = {}
    for item in own:
        if not privacy._applies_to_role(item, "patient", day):
            continue
        restrictions.update(item["restrictions"])
        for kind, value in item.get("alternate_channels", {}).items():
            if kind in alternatives and alternatives[kind] != value:
                # An ambiguous destination must never fall back to ordinary delivery.
                raise EhrRefusal()
            alternatives[kind] = value
    result = {"restrictions": sorted(restrictions)}
    if "postal_address" in alternatives:
        result["alternate_address"] = _address(alternatives.pop("postal_address"))
    if alternatives:
        result["alternate_telecom"] = [_telecom(kind, alternatives[kind]) for kind in sorted(alternatives)]
    return result


def registry_snapshot(patient, day):
    """Use the locked patient contact projection. No history, other parties or reason text."""
    view = contacts.project(patient, as_of=day)
    body = _snapshot(patient)
    body["telecom"] = [
        {**_telecom(kind, row["values"]), "period": _period(row)}
        for kind in ("phone", "email") for row in view[contacts.PROJECTIONS[kind]]
    ]
    body["address"] = [
        {**_address(row["values"]), "period": _period(row)} for row in view["postal_addresses"]
    ]
    body["confidential_communication"] = _confidential(patient, day)
    return body
