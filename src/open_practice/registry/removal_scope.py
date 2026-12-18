"""Compute exact patient-owned deletions and independently held party data."""

import frappe

from . import audit, coverage, guarantors, lifecycle, owner_links, privacy, receipts, reviews
from .dependencies import EVIDENCE


ROLE_RECORDS = (
    "Registry Contact Version", coverage.VERSION, coverage.EVENT, guarantors.ASSIGNMENT,
    "Registry Guarantor Verification", "Registry Subscriber Verification", privacy.HOLD,
    lifecycle.EVENT, EVIDENCE,
)


def _rows(doctype, filters):
    return [name for (name,) in frappe.db.get_values(doctype, filters, "name", order_by="name asc", for_update=True)]


def _party_roles(practice, party, patient_id):
    if _rows(guarantors.ASSIGNMENT, {
        "practice": practice, "guarantor_party": party, "patient": ["!=", patient_id],
    }):
        yield "guarantor"
    if _rows("Registry Roster Binding", {"practice": practice, "party_id": party, "actor_kind": "human"}):
        yield "staff"
    if _rows(owner_links.OWNER_LINK, {"practice": practice, "owner_party": party}):
        yield "owner"
    if frappe.db.sql(
        """SELECT name FROM `tabRegistry Coverage Version`
           WHERE practice = %s AND patient != %s
             AND JSON_UNQUOTE(JSON_EXTRACT(values_json, '$.subscriber_party_id')) = %s
           LIMIT 1 FOR UPDATE""",
        (practice, patient_id, party),
    ):
        yield "subscriber"


def prepare(patient, review, route):
    practice, patient_id, party = (patient[field] for field in ("practice_id", "patient_id", "party_id"))
    subject = {"practice": practice, "patient": patient_id}
    party_filter = {"practice": practice, "party": party}
    if frappe.db.get_value("Registry Party", {"practice": practice, "name": party}, "kind", for_update=True) != "person":
        raise audit.AuditUnavailable("The subject's party ownership could not be established.")
    pending = frappe.db.get_values(reviews.REVIEW, {**subject, "state": "pending"}, "purpose", for_update=True)
    if _rows(lifecycle.WORK, {**subject, "state": "open"}) or any(
        purpose != "hard_delete" for (purpose,) in pending
    ) or _rows("Registry Boundary Intent", subject) or any(
        _rows(doctype, {"practice": practice, field: patient_id})
        for doctype, fields in (
            ("Registry Gateway Handoff", ("duplicate_patient", "staying_patient")),
            ("Registry Charge Reconciliation", ("patient_a", "patient_b")),
            ("Registry Duplicate Work", ("duplicate_patient", "staying_patient")),
        )
        for field in fields
    ):
        raise audit.AuditUnavailable("Related registry work or an integration reference still requires review.")

    rows = [[doctype, name] for doctype in (*ROLE_RECORDS, lifecycle.WORK) for name in _rows(doctype, subject)]
    rows.extend([receipts.TYPE, name] for name in _rows(receipts.TYPE, {"patient_id": patient_id}))
    for review_id in _rows(reviews.REVIEW, subject):
        if _rows(reviews.NOTICE, {"practice": practice, "review": review_id}):
            continue
        if review_id == review.name and route.mode == "one_person":
            continue
        rows.append([reviews.REVIEW, review_id])
    rows.append([lifecycle.PATIENT, patient_id])

    roles = set(_party_roles(practice, party, patient_id))
    accounts = _rows(guarantors.ACCOUNT, party_filter)
    if accounts and not _rows(guarantors.ASSIGNMENT, {**subject, "guarantor_party": party}):
        roles.add("guarantor")
    if "guarantor" not in roles:
        rows.extend([guarantors.ACCOUNT, name] for name in accounts)
    removed_party = None if roles else party
    instructions = _rows(privacy.VERSION, party_filter)
    shared_categories = ["shared_identity"] + (["party_communication_instructions"] if instructions else [])
    retained = [
        {"category": category, "reason": "retained_party_roles", "roles": sorted(roles)}
        for category in shared_categories
    ] if roles else []
    if "guarantor" in roles and accounts:
        retained.append({"category": "guarantor_account_and_contact", "reason": "independent_guarantor_role"})
    audit_values = sorted(audit.patient_removal_values(practice, patient_id, removed_party=removed_party))
    removed = ["patient_role"]
    kinds = {doctype for doctype, _ in rows}
    for category, category_types in (
        ("patient_contacts", {"Registry Contact Version"}),
        ("patient_coverage", {coverage.VERSION, coverage.EVENT}),
        ("patient_guarantor_assignment", {guarantors.ASSIGNMENT}),
    ):
        if not kinds.isdisjoint(category_types):
            removed.append(category)
    if audit_values:
        removed.append("patient_audit_values")
    if removed_party:
        rows.extend([privacy.VERSION, name] for name in instructions)
        rows.extend(["Registry Identity Verification", name] for name in _rows("Registry Identity Verification", party_filter))
        rows.append(["Registry Party", party])
        removed.append("unshared_identity")
        if instructions:
            removed.append("unshared_communication_instructions")
    return {
        "removed_rows": rows, "removed_party": removed_party,
        "audit_values": audit_values,
        "removal_scope": {"removed": removed, "retained": retained},
    }


def apply(plan):
    for doctype, name in plan["removed_rows"]:
        frappe.db.delete(doctype, {"name": name})
