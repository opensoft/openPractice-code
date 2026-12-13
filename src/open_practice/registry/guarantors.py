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
def current_assignment_filters(*, for_update=False):
    # An outer locking read does not make its nested successor check a current read.
    lock = " FOR UPDATE" if for_update else ""
    return (
        "assignment.effective_on <= %s",
        "(assignment.effective_through IS NULL OR assignment.effective_through >= %s)",
        f"""NOT EXISTS (
            SELECT 1 FROM `tabRegistry Guarantor Assignment` AS newer
             WHERE newer.practice = assignment.practice AND newer.patient = assignment.patient
               AND newer.effective_on > assignment.effective_on AND newer.effective_on <= %s{lock}
        )""",
    )


CURRENT_ASSIGNMENT_FILTERS = current_assignment_filters()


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


def consistent_account_number(previous, assigned):
    """Preserve an issued number or hold if the history is ambiguous."""
    if len(assigned) > 1 or (assigned and not assigned[0]):
        raise ApiFault(409, "action_held")
    if previous and assigned and previous != assigned[0]:
        raise ApiFault(409, "action_held")
    return previous or (assigned[0] if assigned else None)


def _issued_numbers(practice, party):
    previous = frappe.db.get_value(ACCOUNT, {"practice": practice, "party": party}, "name", for_update=True)
    # Older assignments may predate the separate account record.
    assigned = frappe.get_all(
        ASSIGNMENT, filters={"practice": practice, "guarantor_party": party},
        pluck="account_ref", distinct=True, order_by="account_ref asc", limit_page_length=2,
    )
    return previous, consistent_account_number(previous, assigned)


def reserve_self_number(practice, party):
    """Give implicit self a number without inventing an assignment or a second role."""
    _, issued = _issued_numbers(practice, party)
    return issued or uuid4().hex


def _ensure_contact(account, verified):
    kind, value = frappe.db.get_value(
        ACCOUNT, account, ["contact_kind", "contact_value"], for_update=True,
    )
    if kind and value:
        return
    if kind or value or not verified:
        raise ApiFault(409, "action_held")
    # A former self-only account may first need a contact for a dependent.
    frappe.db.set_value(ACCOUNT, account, {"contact_kind": verified[0], "contact_value": verified[1]})


def _account(practice, party, contact=None, *, require_contact=False):
    previous, issued = _issued_numbers(practice, party)
    reserved = frappe.db.get_value(
        "Registry Patient Role", {"practice": practice, "party": party}, "self_account_ref", for_update=True,
    )
    if reserved and issued and reserved != issued:
        raise ApiFault(409, "action_held")
    if previous:
        if require_contact:
            _ensure_contact(previous, contact)
        return previous
    # A reservation alone is not a verified contact for a dependent.
    if require_contact and contact is None:
        raise ApiFault(409, "action_held")
    kind, value = contact if contact else (None, None)
    return frappe.get_doc({
        "doctype": ACCOUNT, "practice": practice, "party": party,
        "contact_kind": kind, "contact_value": value,
    }).insert(ignore_permissions=True, set_name=issued or reserved or uuid4().hex).name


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


def _new_party_data(practice, request):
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
    return data, contact


def _party_proposal(patient, effective_on, relationship, request):
    if not isinstance(relationship, str) or relationship not in RELATIONSHIPS - {"self"}:
        raise ApiFault(400, "invalid_request")
    party_id = opaque_id(request["party_id"])
    practice = patient["practice_id"]
    if party_id in same_person.protected_members(practice, patient["party_id"]):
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
    history = timeline(patient)
    scope = review_scope(patient, history, today, effective_on, request["party_id"])
    _require_independent(patient["practice_id"], actor, scope)
    row, checked = _party_proposal(patient, effective_on, relationship, request)
    birth = request.get("birth_date")
    identity = (patients.parse_party_name(request["legal_name"]) if birth is None
                else patients.parse_identity(request["legal_name"], birth))
    if row.legal_name_key != identity["match_key"] or (
        row.birth_date and str(row.birth_date) != identity.get("birth_date")
    ):
        raise ApiFault(409, "action_held")
    return checked


def review_scope(patient, history, today, effective_on, incoming=None):
    """Bind a review to the affected relationships at review and effective dates."""
    return {
        "patient": patient["party_id"],
        "current": effective(patient, history, today),
        "on_effective_date": effective(patient, history, effective_on),
        "incoming": opaque_id(incoming) if incoming is not None else None,
    }


def affected_parties(practice, scope):
    parties = {scope["patient"], scope["current"]["party_id"], scope["on_effective_date"]["party_id"]}
    if scope["incoming"] is not None:
        parties.add(scope["incoming"])
    return set().union(*(same_person.protected_members(practice, party) for party in sorted(parties)))


def _require_independent(practice, actor, scope):
    if actor.party_id in affected_parties(practice, scope):
        raise ApiFault(409, "action_held")


def _prepare_change(patient, history, *, tokens, action, effective_on, effective_through=None,
                    fact_id=None, values=None):
    if action not in ("create", "revise") or effective_through is not None:
        raise ApiFault(400, "invalid_request")
    closed_fields(values, {"relationship"}, {"new_guarantor", "existing_guarantor"})
    relationship = values["relationship"]
    if not isinstance(relationship, str) or relationship not in RELATIONSHIPS:
        raise ApiFault(400, "invalid_request")

    history = timeline(patient)
    previous = history[-1] if history else None
    practice = patient["practice_id"]
    if previous:
        if action == "create" or fact_id != previous["version_id"] or effective_on <= previous["effective_on"]:
            raise ApiFault(409, "stale_revision")
    elif action == "revise":
        raise ApiFault(409, "stale_revision")

    choices = values.keys() & {"new_guarantor", "existing_guarantor"}
    if len(choices) != (0 if relationship == "self" else 1):
        raise ApiFault(400, "invalid_request")
    if relationship == "self":
        return patient["party_id"], None, None
    if "existing_guarantor" in values:
        request = values["existing_guarantor"]
        closed_fields(request, {"party_id", "evidence_ref"}, {"contact"})
        _, checked = _party_proposal(patient, effective_on, relationship, request)
        relationship_review.require(EVIDENCE, "guarantor-assignment", patient, tokens, request["evidence_ref"], checked)
        return checked["party_id"], checked["contact"], None
    data, contact = _new_party_data(practice, values["new_guarantor"])
    return None, contact, data


def _change_scope(patient, history, today, command):
    values = command["values"]
    existing = values.get("existing_guarantor") if isinstance(values, dict) else None
    if existing is not None:
        closed_fields(existing, {"party_id", "evidence_ref"}, {"contact"})
    return review_scope(patient, history, today, command["effective_on"], existing["party_id"] if existing else None)


def scope_for_review(patient, today, command):
    scope = _change_scope(patient, timeline(patient), today, command)
    if scope["incoming"] is not None:
        incoming = frappe.db.get_value(
            "Registry Party", {"name": scope["incoming"], "practice": patient["practice_id"], "kind": "person"},
            ("modified", "legal_name_json"), as_dict=True, for_update=True,
        )
        if incoming:
            scope["incoming_revision"] = str(incoming.modified)
            scope["incoming_name"] = json.loads(incoming.legal_name_json)
    return scope


def validate_review(patient, command, *, tokens):
    _prepare_change(patient, timeline(patient), tokens=tokens, **command)


def change(patient, actor, today, *, tokens, reviewed=False, **command):
    history = timeline(patient)
    previous = history[-1] if history else None
    practice = patient["practice_id"]
    scope = _change_scope(patient, history, today, command)
    if not reviewed:
        _require_independent(practice, actor, scope)
    party, contact, data = _prepare_change(patient, history, tokens=tokens, **command)
    if data is not None:
        party = patients.create_person(practice, data).name
    account = _account(practice, party, contact, require_contact=scope["incoming"] is not None)
    frappe.get_doc({
        "doctype": ASSIGNMENT, "practice": practice, "patient": patient["patient_id"],
        "guarantor_party": party, "relationship": command["values"]["relationship"],
        "account_ref": account, "effective_on": command["effective_on"],
    }).insert(ignore_permissions=True, set_name=uuid4().hex)
    rows = timeline(patient)
    return {
        "before": [previous] if previous else [],
        "after": rows[-2:] if previous else rows,
        "result": history_view(rows[-1]),
    }
