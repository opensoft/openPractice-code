"""Evidence and eligibility for registry duplicate retirement."""

from dataclasses import dataclass


EVIDENCE = "Registry Retirement Evidence"


@dataclass(frozen=True)
class RetirementEvidence:
    ehr_state: str
    ehr_target: str | None = None
    future_appointment: bool = False
    uncharged_visit: bool = False
    unbilled_charge: bool = False
    claim_in_flight: bool = False
    open_balance: bool = False
    activity_known: bool = True
    revision: str | None = None
    source_ref: str | None = None


def _known(evidence):
    return evidence is not None and (
        (evidence.ehr_state == "none" and not evidence.ehr_target)
        or (evidence.ehr_state in {"active", "pending"} and bool(evidence.ehr_target))
    )


def ehr_targets_conflict(left, right):
    return bool(_known(left) and _known(right) and left.ehr_target and right.ehr_target
                and left.ehr_target != right.ehr_target)


def retirement_blocker(duplicate, staying, *, duplicate_active, staying_active, same_group, future_appointment):
    if not same_group:
        return "different_identity_groups"
    if not staying_active:
        return "staying_record_inactive"
    if not duplicate_active:
        return "duplicate_record_inactive"
    if not _known(duplicate) or not _known(staying):
        return "dependency_unavailable"
    if ehr_targets_conflict(duplicate, staying):
        return "ehr_identity_conflict"
    if duplicate.ehr_state == "active" or (duplicate.ehr_state == "pending" and staying.ehr_state == "none"):
        return "ehr_link_requires_staying_record"
    if duplicate.ehr_state == "pending":
        return "pending_ehr_link_requires_withdrawal"
    if future_appointment or duplicate.future_appointment:
        return "future_appointment"
    if not duplicate.activity_known:
        return "dependency_unavailable"
    if duplicate.uncharged_visit:
        return "uncharged_visit"
    if duplicate.unbilled_charge:
        return "unbilled_charge"
    return None


def retirement_evidence(practice, patient, now):
    """Read the controlled source only on the isolated registry acceptance site."""
    import frappe

    if frappe.conf.get("registry_bench_acceptance") not in (1, "1"):
        return None
    row = frappe.db.get_value(EVIDENCE, {"practice": practice, "patient": patient}, "*",
                              as_dict=True, for_update=True)
    if not row or row.valid_until <= now:
        return None
    return RetirementEvidence(
        ehr_state=row.ehr_state, ehr_target=row.ehr_target or None, future_appointment=bool(row.future_appointment),
        uncharged_visit=bool(row.uncharged_visit), unbilled_charge=bool(row.unbilled_charge),
        claim_in_flight=bool(row.claim_in_flight), open_balance=bool(row.open_balance),
        activity_known=bool(row.activity_complete), revision=str(row.modified), source_ref=row.source_ref,
    )
