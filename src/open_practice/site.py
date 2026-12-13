from hashlib import sha256
import json
from pathlib import Path

import frappe

from open_practice.test_subscriber_roster import load_approved_synthetic_roster


def require_test_site():
    if frappe.conf.get("open_practice_novitas_test") != 1:
        frappe.throw("OpenPractice claims are enabled only on a configured Novitas test site.")


def load_site_roster():
    require_test_site()
    mode = frappe.conf.get("open_practice_novitas_roster_mode", "rehearsal")
    if mode == "rehearsal":
        return None
    if mode != "approved-synthetic":
        raise ValueError("The Novitas test roster mode must be rehearsal or approved-synthetic.")
    path = Path(frappe.get_site_path("private", "openpractice-novitas-synthetic-roster.csv"))
    approval = frappe.conf.get("open_practice_novitas_roster_approval")
    if not isinstance(approval, dict) or approval.keys() != {"reference", "sha256"}:
        raise ValueError("Configure the Novitas roster approval reference and approved CSV SHA-256.")
    roster = load_approved_synthetic_roster(path, approval["reference"])
    if roster.sha256 != approval["sha256"]:
        raise ValueError("The Novitas roster CSV does not match the recorded payer approval digest.")
    return roster


def registry_binding_fingerprint(practice, patient):
    return sha256(json.dumps([practice, patient], separators=(",", ":")).encode("utf-8")).hexdigest()


def lock_billing_practice():
    """Take the same practice-before-case lock order as Prepare mock billing."""
    config = frappe.conf.get("open_practice_novitas_registry")
    if config is None:
        return
    practice = config.get("practice_id") if isinstance(config, dict) else None
    if not isinstance(practice, str) or not practice or frappe.db.get_value(
        "Registry Practice", {"name": practice, "active": 1}, "name", for_update=True,
    ) != practice:
        frappe.throw("The linked billing practice is unavailable.", frappe.PermissionError)


def _registry_link(subscriber_ref, service_dates):
    config = frappe.conf.get("open_practice_novitas_registry")
    payer = frappe.conf.get("open_practice_novitas_payer_party")
    if config is None:
        if payer is not None:
            raise ValueError("The Novitas payer requires a scoped registry binding.")
        return None

    from open_practice.registry import lifecycle
    from open_practice.registry.context import RegistryAccessDenied
    from open_practice.registry.frappe_context import resolve_staff_actor
    from open_practice.registry.transport import ApiFault, opaque_id

    require_test_site()
    if (frappe.conf.get("open_practice_novitas_roster_mode") != "approved-synthetic"
            or not isinstance(config, dict) or set(config) != {"practice_id", "subscribers"}
            or not isinstance(config["subscribers"], dict)):
        raise ValueError("Configure the Novitas registry binding for the approved synthetic roster.")
    try:
        if payer is not None:
            payer = opaque_id(payer)
        practice = opaque_id(config["practice_id"])
        patient = opaque_id(config["subscribers"].get(subscriber_ref))
    except ApiFault:
        raise ValueError("The selected subscriber needs an explicit synthetic registry binding.") from None

    if "ehr_exchange" in frappe.conf:
        from open_practice.desk_billing import registry_mock_subscribers, unique_subscribers

        # Match the exact list and document permission rule before contacting the peer.
        if unique_subscribers(registry_mock_subscribers(practice)).get(patient) != subscriber_ref:
            raise ValueError("The exchange needs a unique authorized registry subscriber.")

    if not frappe.db.get_value("Registry Practice", {"name": practice, "active": 1}, "name", for_update=True):
        frappe.throw("The linked billing subscriber is unavailable in your registry scope.", frappe.PermissionError)
    role = frappe.db.get_value(
        "Registry Patient Role", {"name": patient, "practice": practice},
        ("party", "office", "administrative_sex"), as_dict=True, for_update=True,
    )
    if not role:
        frappe.throw("The linked billing subscriber is unavailable in your registry scope.", frappe.PermissionError)
    try:
        resolve_staff_actor(frappe.session.user, practice_id=practice, office_id=role.office,
                            capability="patient.read", for_update=True)
    except RegistryAccessDenied:
        frappe.throw("The linked billing subscriber is unavailable in your registry scope.", frappe.PermissionError)
    if any(not lifecycle.allows_activity(practice, patient, day, office=role.office) for day in service_dates):
        raise ValueError("The registry patient is inactive for the date of service.")
    return practice, patient, role, payer


def registry_draft_binding(subscriber, service_date):
    """Bind a linked draft before saving it, without requiring coverage approval."""
    link = _registry_link(subscriber, (service_date,))
    return registry_binding_fingerprint(*link[:2]) if link else None


def matches_registry_link(case):
    """Recheck the approved patient link without reading today's demographics or coverage."""
    link = _registry_link(case.subscriber_ref, (case.service_date,))
    if not link:
        return not case.registry_binding_sha256
    practice, patient, _, _ = link
    return registry_binding_fingerprint(practice, patient) == case.registry_binding_sha256


def load_site_registry_identity(subscriber_ref, *, cases, roster):
    """Resolve an explicitly linked synthetic roster entry under the biller's registry grant."""
    service_dates = {case["service_date"] for case in cases}
    link = _registry_link(subscriber_ref, service_dates)
    if not link:
        return None

    from open_practice.registry import charge_reconciliation, coverage

    practice, patient, role, payer = link
    for case in cases:
        encounter = case.get("chart_encounter_ref") or case.get("manual_visit_ref")
        if not encounter or charge_reconciliation.billing_held(practice, patient, case["service_date"], encounter):
            raise ValueError("A charge requires reconciliation before billing.")
    party = frappe.db.get_value(
        "Registry Party", {"name": role.party, "practice": practice, "kind": "person"},
        ("legal_name_key", "birth_date"), as_dict=True, for_update=True,
    )
    if not party:
        raise ValueError("The registry binding has no eligible patient identity.")
    versions = coverage.claim_versions(
        {"practice_id": practice, "patient_id": patient, "party_id": role.party}, service_dates,
        payer=payer, member=roster.get_subscriber(subscriber_ref)["member_id"],
    )
    return {
        **({"coverage_versions": versions} if versions else {}),
        "binding_sha256": registry_binding_fingerprint(practice, patient),
        "practice_id": practice,
        "office_id": role.office,
        "legal_name_key": party.legal_name_key,
        "birth_date": str(party.birth_date),
        "administrative_sex": role.administrative_sex,
    }
