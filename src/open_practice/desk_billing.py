"""Start reviewable mock openChart billing cases from synthetic appointments."""

import frappe

from open_practice.documentation import documentation_hold
from open_practice.mock_openchart import (
    DESK_ENCOUNTER_PREFIX, REGISTRY_FLU_PREFIX, desk_encounter_reference, registry_flu_encounter_reference,
)
from open_practice.registry import lifecycle
from open_practice.registry.context import RegistryAccessDenied
from open_practice.registry.frappe_context import resolve_staff_actor
from open_practice.site import load_site_roster


BILLING_CASE = "OpenPractice Billing Case"
REGISTRY_HANDOFF_CREATION = object()
DESK_APPOINTMENT = "OpenPractice Desk Appointment"
APPOINTMENT_FIELDS = ("patient", "location", "mode", "day", "slot", "stage")


def rehearsal_enabled():
    return (
        frappe.conf.get("open_practice_practicelab") == 1
        and frappe.conf.get("open_practice_novitas_test") == 1
        and frappe.conf.get("open_practice_novitas_roster_mode", "rehearsal") == "rehearsal"
    )


def can_start_mock_billing():
    return rehearsal_enabled() and "OpenPractice Test Biller" in frappe.get_roles()


def registry_mock_subscribers(practice, user=None):
    config = frappe.conf.get("open_practice_novitas_registry")
    if (frappe.conf.get("open_practice_practicelab") != 1
            or frappe.conf.get("open_practice_novitas_test") != 1
            or frappe.conf.get("open_practice_novitas_roster_mode") != "approved-synthetic"
            or "OpenPractice Test Biller" not in frappe.get_roles(user)
            or not isinstance(config, dict) or config.get("practice_id") != practice
            or not isinstance(config.get("subscribers"), dict)):
        return {}
    return config["subscribers"]


def _can_read_billing_office(user, practice, office):
    try:
        resolve_staff_actor(user, practice_id=practice, office_id=office, capability="patient.read")
    except RegistryAccessDenied:
        return False
    return True


def registry_case_has_permission(doc, user=None, permission_type=None):
    if not (doc.chart_encounter_ref or "").startswith(REGISTRY_FLU_PREFIX):
        return None
    if not doc.source_appointment:
        return False
    user = user or frappe.session.user
    visit = frappe.db.get_value(
        DESK_APPOINTMENT, doc.source_appointment, ("registry_practice", "registry_office"), as_dict=True,
    )
    if (not visit or not registry_mock_subscribers(visit.registry_practice, user)
            or not _can_read_billing_office(user, visit.registry_practice, visit.registry_office)):
        return False
    return None


def registry_case_permission_query(user=None):
    user = user or frappe.session.user
    table = "`tabOpenPractice Billing Case`"
    legacy = f"COALESCE({table}.chart_encounter_ref, '') NOT LIKE '{REGISTRY_FLU_PREFIX}%'"
    config = frappe.conf.get("open_practice_novitas_registry")
    practice = config.get("practice_id") if isinstance(config, dict) else None
    if not practice or not registry_mock_subscribers(practice, user):
        return legacy
    offices = [
        frappe.db.escape(office)
        for office in frappe.get_all("Registry Office", filters={"practice": practice, "active": 1}, pluck="name")
        if _can_read_billing_office(user, practice, office)
    ]
    if not offices:
        return legacy
    return (
        f"({legacy} OR EXISTS (SELECT 1 FROM `tabOpenPractice Desk Appointment` AS visit "
        f"WHERE visit.name = {table}.source_appointment AND visit.registry_practice = {frappe.db.escape(practice)} "
        f"AND visit.registry_office IN ({', '.join(offices)})))"
    )


def _registry_mock_encounter(source):
    visit = frappe.db.get_value(
        DESK_APPOINTMENT, source,
        ("registry_practice", "registry_office", "registry_patient", "location", "mode", "day", "slot", "stage"),
        as_dict=True,
    )
    if (not visit or not visit.registry_practice or not visit.registry_office
            or not visit.registry_patient or visit.stage != "wrapped" or visit.mode != "in-person"):
        raise ValueError("Prepare a flu test claim from a wrapped in-person registry session.")
    if not _can_read_billing_office(frappe.session.user, visit.registry_practice, visit.registry_office):
        frappe.throw("The linked billing subscriber is unavailable in your registry scope.", frappe.PermissionError)
    if not lifecycle.allows_activity(visit.registry_practice, visit.registry_patient, visit.day,
                                     office=visit.registry_office):
        raise ValueError("The patient is inactive for the session date.")
    subscribers = registry_mock_subscribers(visit.registry_practice)
    refs = [ref for ref, patient in subscribers.items() if patient == visit.registry_patient]
    if len(refs) != 1:
        raise ValueError("The session patient needs exactly one configured synthetic subscriber link.")
    encounter = registry_flu_encounter_reference(source, visit.day, visit.slot, refs[0])
    return encounter, refs[0]


def _hold(source, encounter):
    deadlines = frappe.conf.get("open_practice_test_filing_deadlines")
    deadline = deadlines.get(source) if isinstance(deadlines, dict) else None
    return documentation_hold(encounter, deadline)


def documentation_ready(row, source, encounter):
    """Keep wrap-up intact while withholding billing actions for an unsigned visit."""
    hold = _hold(source, encounter)
    if hold:
        row.update(ready_for_billing=False, documentation_hold=hold)
        return False
    return True


def _require_documentation(source, encounter):
    # The chart may have changed since the user opened the desk.
    if _hold(source, encounter):
        raise ValueError("Verify signed clinical documentation before preparing charges.")


def prepare_registry_mock_billing(source):
    """Use a scoped, locked booking and leave coverage and POS for biller review."""
    encounter, subscriber = _registry_mock_encounter(source)
    if case := frappe.db.get_value(BILLING_CASE, {"source_appointment": source},
                                   ("name", "chart_encounter_ref", "subscriber_ref"), as_dict=True, for_update=True):
        if (case.chart_encounter_ref, case.subscriber_ref) != (encounter, subscriber):
            raise ValueError("The existing case no longer matches the synthetic billing handoff.")
        frappe.get_doc(BILLING_CASE, case.name).check_permission("read")
        return case.name, False
    _require_documentation(source, encounter)
    load_site_roster().get_subscriber(subscriber)
    case = frappe.get_doc(
        doctype=BILLING_CASE, source_appointment=source, chart_encounter_ref=encounter,
        charges=[{"procedure_code": "G0008", "charge": "25.00", "units": 1, "diagnosis_pointers": "1"}],
    )
    case.flags.registry_handoff = REGISTRY_HANDOFF_CREATION
    case.insert()
    return case.name, True


def validate_mock_source(source, encounter_ref):
    if (encounter_ref or "").startswith(REGISTRY_FLU_PREFIX):
        if not source or _registry_mock_encounter(source)[0] != encounter_ref:
            raise ValueError("The mock encounter does not match this registry appointment.")
        return
    if not source and not (encounter_ref or "").startswith(DESK_ENCOUNTER_PREFIX):
        return
    if not source or not rehearsal_enabled():
        raise ValueError("A mock Desk encounter requires its original PracticeLab appointment on a rehearsal site.")
    appointment = frappe.db.get_value(DESK_APPOINTMENT,
        {"name": source, "registry_practice": ["is", "not set"]}, APPOINTMENT_FIELDS, as_dict=True,
    )
    if not appointment or desk_encounter_reference(appointment) != encounter_ref:
        raise ValueError("The mock encounter does not match this appointment.")


def start_mock_billing(reference):
    if not can_start_mock_billing():
        frappe.throw("Mock billing requires a PracticeLab rehearsal biller.", frappe.PermissionError)
    appointment = frappe.db.get_value(DESK_APPOINTMENT,
        {"name": reference, "registry_practice": ["is", "not set"]},
        APPOINTMENT_FIELDS, as_dict=True, for_update=True,
    )
    if not appointment:
        raise KeyError("Appointment not found.")
    encounter_ref = desk_encounter_reference(appointment)
    if case_name := frappe.db.get_value(BILLING_CASE, {"source_appointment": reference}, "name"):
        frappe.get_doc(BILLING_CASE, case_name).check_permission("read")
        return case_name

    _require_documentation(reference, encounter_ref)
    # These charges are part of the mock office-visit rehearsal. A biller must
    # review the case and verify synthetic coverage before submitting it.
    return frappe.get_doc(
        doctype=BILLING_CASE,
        chart_encounter_ref=encounter_ref,
        source_appointment=reference,
        place_of_service="11",
        charges=[{"procedure_code": "99213", "charge": "149.90", "units": 1, "diagnosis_pointers": "1,2"}],
    ).insert().name
