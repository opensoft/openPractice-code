"""Dated guarantor assignments under the registry practice lock."""

from datetime import date, timedelta
import json
from uuid import uuid4

import frappe

from . import contacts, patients
from .transport import ApiFault, closed_fields


ASSIGNMENT = "Registry Guarantor Assignment"
ACCOUNT = "Registry Guarantor Account"
CAPABILITY = "patient.guarantor.update"
RELATIONSHIPS = {"self", "parent", "guardian", "spouse", "partner", "adult_child", "other"}


def timeline(patient):
    """Derive end dates from successors without rewriting any assignment."""
    records = frappe.db.get_values(
        ASSIGNMENT, {"practice": patient["practice_id"], "patient": patient["patient_id"]},
        ["name", "guarantor_party", "relationship", "account_ref", "effective_on", "effective_through"],
        as_dict=True, order_by="effective_on asc, name asc", for_update=True,
    )
    result = []
    for index, row in enumerate(records):
        start = str(row.effective_on)
        end = str(row.effective_through) if row.effective_through else None
        if index + 1 < len(records):
            successor = str(records[index + 1].effective_on)
            if successor <= start:
                raise ApiFault(503, "temporarily_unavailable")
            prior_day = (date.fromisoformat(successor) - timedelta(days=1)).isoformat()
            end = min(end, prior_day) if end else prior_day
        result.append({
            "version_id": row.name, "party_id": row.guarantor_party, "relationship": row.relationship,
            "effective_on": start, "effective_through": end, "account_ref": row.account_ref,
        })
    return result


def effective(patient, history, day):
    return next(
        (
            row for row in history
            if row["effective_on"] <= day and (row["effective_through"] is None or day <= row["effective_through"])
        ),
        {"party_id": patient["party_id"], "relationship": "self"},
    )


def history_view(row):
    return {key: value for key, value in row.items() if key != "account_ref"}


def names(practice, party_ids):
    if not party_ids:
        return {}
    rows = frappe.get_all(
        "Registry Party", filters={"practice": practice, "name": ["in", sorted(set(party_ids))]},
        fields=["name", "legal_name_json"],
    )
    return {row.name: json.loads(row.legal_name_json) for row in rows}


def _account(practice, party, contact=None):
    previous = frappe.db.get_value(ACCOUNT, {"practice": practice, "party": party}, "name", for_update=True)
    if previous:
        return previous
    # Keep legacy assignments attached to their original account.
    assigned = frappe.get_all(
        ASSIGNMENT, filters={"practice": practice, "guarantor_party": party},
        pluck="account_ref", distinct=True, order_by="account_ref asc", limit_page_length=2,
    )
    if len(assigned) > 1:
        raise ApiFault(409, "action_held")
    kind, value = contact if contact else (None, None)
    return frappe.get_doc({
        "doctype": ACCOUNT, "practice": practice, "party": party,
        "contact_kind": kind, "contact_value": value,
    }).insert(ignore_permissions=True, set_name=assigned[0] if assigned else uuid4().hex).name


def _new_party(practice, request):
    closed_fields(request, {"legal_name", "contact"}, {"birth_date"})
    birth = request.get("birth_date")
    data = (patients.parse_identity(request["legal_name"], birth) if birth is not None
            else {**patients.parse_party_name(request["legal_name"]), "birth_date": None})
    contact = request["contact"]
    if not isinstance(contact, dict) or contact.get("kind") not in ("email", "phone"):
        raise ApiFault(400, "invalid_request")
    if contact["kind"] == "email":
        closed_fields(contact, {"kind", "address"})
        value = contacts.parse_values("email", {"address": contact["address"]})["address"]
    else:
        closed_fields(contact, {"kind", "number"})
        value = contacts.parse_values("phone", {
            "use": "other", "number": contact["number"], "preferred": False,
        })["number"]

    # A matching or unknown birth date requires a verified existing-party decision.
    birth_filter = "AND (birth_date = %s OR birth_date IS NULL)" if birth is not None else ""
    args = [practice, data["match_key"]]
    if birth is not None:
        args.append(data["birth_date"])
    if frappe.db.sql(
        """SELECT name FROM `tabRegistry Party` WHERE practice = %s AND kind = 'person'
             AND legal_name_key = %s """ + birth_filter + " LIMIT 1 FOR UPDATE",
        args,
    ):
        raise ApiFault(409, "action_held")
    return patients.create_person(practice, data).name, (contact["kind"], value)


def change(patient, actor, today, *, action, effective_on, effective_through=None, fact_id=None, values=None):
    if action not in ("create", "revise") or effective_through is not None:
        raise ApiFault(400, "invalid_request")
    closed_fields(values, {"relationship"}, {"new_guarantor"})
    relationship = values["relationship"]
    if not isinstance(relationship, str) or relationship not in RELATIONSHIPS:
        raise ApiFault(400, "invalid_request")

    history = timeline(patient)
    previous = history[-1] if history else None
    if actor.party_id in {
        patient["party_id"], effective(patient, history, today)["party_id"],
        effective(patient, history, effective_on)["party_id"],
    }:
        raise ApiFault(409, "action_held")
    if previous:
        if action == "create" or fact_id != previous["version_id"] or effective_on <= previous["effective_on"]:
            raise ApiFault(409, "stale_revision")
    elif action == "revise":
        raise ApiFault(409, "stale_revision")

    practice = patient["practice_id"]
    if relationship == "self":
        if "new_guarantor" in values:
            raise ApiFault(400, "invalid_request")
        party, contact = patient["party_id"], None
    else:
        if "new_guarantor" not in values:
            raise ApiFault(400, "invalid_request")
        party, contact = _new_party(practice, values["new_guarantor"])
    account = _account(practice, party, contact)
    frappe.get_doc({
        "doctype": ASSIGNMENT, "practice": practice, "patient": patient["patient_id"],
        "guarantor_party": party, "relationship": relationship,
        "account_ref": account, "effective_on": effective_on,
    }).insert(ignore_permissions=True, set_name=uuid4().hex)
    rows = timeline(patient)
    return {
        "before": [previous] if previous else [],
        "after": rows[-2:] if previous else rows,
        "result": history_view(rows[-1]),
    }
