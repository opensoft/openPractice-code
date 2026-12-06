"""Dated guarantor assignments under the registry practice lock."""

from datetime import date, timedelta
import json
from uuid import uuid4

import frappe

from . import contacts, patients, relationship_review, same_person
from .transport import ApiFault, closed_fields, opaque_id


ASSIGNMENT = "Registry Guarantor Assignment"
ACCOUNT = "Registry Guarantor Account"
EVIDENCE = "Registry Guarantor Verification"
CAPABILITY = "patient.guarantor.update"
READ_CAPABILITY = "patient.guarantor.read"
RELATIONSHIPS = {"self", "parent", "guardian", "spouse", "partner", "adult_child", "other"}
CURRENT_ASSIGNMENT_FILTERS = (
    "assignment.effective_on <= %s",
    "(assignment.effective_through IS NULL OR assignment.effective_through >= %s)",
    """NOT EXISTS (
        SELECT 1 FROM `tabRegistry Guarantor Assignment` AS newer
         WHERE newer.practice = assignment.practice AND newer.patient = assignment.patient
           AND newer.effective_on > assignment.effective_on AND newer.effective_on <= %s
    )""",
)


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


def _account(practice, party, contact=None, *, require_contact=False):
    previous = frappe.db.get_value(ACCOUNT, {"practice": practice, "party": party}, "name", for_update=True)
    if previous:
        return previous
    # Keep legacy assignments attached to their original account.
    assigned = frappe.get_all(
        ASSIGNMENT, filters={"practice": practice, "guarantor_party": party},
        pluck="account_ref", distinct=True, order_by="account_ref asc", limit_page_length=2,
    )
    if len(assigned) > 1 or (require_contact and not assigned and contact is None):
        raise ApiFault(409, "action_held")
    kind, value = contact if contact else (None, None)
    return frappe.get_doc({
        "doctype": ACCOUNT, "practice": practice, "party": party,
        "contact_kind": kind, "contact_value": value,
    }).insert(ignore_permissions=True, set_name=assigned[0] if assigned else uuid4().hex).name


def _contact(contact):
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
    return contact["kind"], value


def _new_party(practice, request):
    closed_fields(request, {"legal_name", "contact"}, {"birth_date"})
    birth = request.get("birth_date")
    data = (patients.parse_identity(request["legal_name"], birth) if birth is not None
            else {**patients.parse_party_name(request["legal_name"]), "birth_date": None})
    contact = _contact(request["contact"])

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
    return patients.create_person(practice, data).name, contact


def _party_proposal(patient, actor, history, today, effective_on, relationship, request):
    if not isinstance(relationship, str) or relationship not in RELATIONSHIPS - {"self"}:
        raise ApiFault(400, "invalid_request")
    party_id = opaque_id(request["party_id"])
    practice = patient["practice_id"]
    actor_parties = same_person.protected_members(practice, actor.party_id)
    if party_id in same_person.protected_members(practice, patient["party_id"]) or not actor_parties.isdisjoint({
        party_id, patient["party_id"], effective(patient, history, today)["party_id"],
        effective(patient, history, effective_on)["party_id"],
    }):
        raise ApiFault(409, "action_held")
    row = frappe.db.get_value(
        "Registry Party", {"practice": practice, "name": party_id, "kind": "person"},
        ("modified", "legal_name_key", "birth_date"), as_dict=True, for_update=True,
    )
    if row is None:
        raise ApiFault(409, "action_held")
    contact = _contact(request["contact"]) if "contact" in request else None
    return row, {
        "party_id": party_id, "party_revision": str(row.modified), "effective_on": effective_on,
        "relationship": relationship, "contact": contact,
    }


def verification_proposal(patient, actor, today, effective_on, relationship, request):
    closed_fields(request, {"party_id", "legal_name"}, {"birth_date", "contact"})
    row, checked = _party_proposal(patient, actor, timeline(patient), today, effective_on, relationship, request)
    birth = request.get("birth_date")
    identity = (patients.parse_party_name(request["legal_name"]) if birth is None
                else patients.parse_identity(request["legal_name"], birth))
    if row.legal_name_key != identity["match_key"] or (
        row.birth_date and str(row.birth_date) != identity.get("birth_date")
    ):
        raise ApiFault(409, "action_held")
    return checked


def change(patient, actor, today, *, tokens, action, effective_on, effective_through=None, fact_id=None, values=None):
    if action not in ("create", "revise") or effective_through is not None:
        raise ApiFault(400, "invalid_request")
    closed_fields(values, {"relationship"}, {"new_guarantor", "existing_guarantor"})
    relationship = values["relationship"]
    if not isinstance(relationship, str) or relationship not in RELATIONSHIPS:
        raise ApiFault(400, "invalid_request")

    history = timeline(patient)
    previous = history[-1] if history else None
    practice = patient["practice_id"]
    if not same_person.protected_members(practice, actor.party_id).isdisjoint({
        patient["party_id"], effective(patient, history, today)["party_id"],
        effective(patient, history, effective_on)["party_id"],
    }):
        raise ApiFault(409, "action_held")
    if previous:
        if action == "create" or fact_id != previous["version_id"] or effective_on <= previous["effective_on"]:
            raise ApiFault(409, "stale_revision")
    elif action == "revise":
        raise ApiFault(409, "stale_revision")

    choices = values.keys() & {"new_guarantor", "existing_guarantor"}
    if len(choices) != (0 if relationship == "self" else 1):
        raise ApiFault(400, "invalid_request")
    existing = "existing_guarantor" in values
    if relationship == "self":
        party, contact = patient["party_id"], None
    elif existing:
        request = values["existing_guarantor"]
        closed_fields(request, {"party_id", "evidence_ref"}, {"contact"})
        _, checked = _party_proposal(patient, actor, history, today, effective_on, relationship, request)
        relationship_review.require(EVIDENCE, "guarantor-assignment", patient, tokens, request["evidence_ref"], checked)
        party, contact = checked["party_id"], checked["contact"]
    else:
        party, contact = _new_party(practice, values["new_guarantor"])
    account = _account(practice, party, contact, require_contact=existing)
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
