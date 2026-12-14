"""Start reviewable mock openChart billing cases from synthetic appointments."""

import json

import frappe

from open_practice import manual_charge, signed_visits
from open_practice.documentation import documentation_hold
from open_practice.mock_openchart import (
    DESK_ENCOUNTER_PREFIX, REGISTRY_FLU_PREFIX, desk_encounter_reference, registry_flu_encounter_reference,
)
from open_practice.registry import charge_reconciliation, lifecycle
from open_practice.registry.context import RegistryAccessDenied
from open_practice.registry.frappe_context import resolve_staff_actor
from open_practice.registry.transport import ApiFault, opaque_id
from open_practice.site import load_site_roster, registry_binding_fingerprint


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
    return 'ehr_exchange' not in frappe.conf and rehearsal_enabled() and "OpenPractice Test Biller" in frappe.get_roles()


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


def _historical_case_read(doc, visit, user, ptype):
    """Permit a direct read of a released case without reusing today's subscriber mapping."""
    return (
        ptype == "read" and doc.docstatus == 1 and doc.claim_batch
        and frappe.conf.get("open_practice_practicelab") == 1
        and frappe.conf.get("open_practice_novitas_test") == 1
        and {"OpenPractice Test Biller", "OpenPractice Billing Evidence"}.issubset(frappe.get_roles(user))
        and visit.registry_patient
        and doc.registry_binding_sha256 == registry_binding_fingerprint(visit.registry_practice, visit.registry_patient)
    )


def unique_subscribers(subscribers):
    """Keep only unambiguous patient-to-subscriber mappings on the synthetic site."""
    links = {}
    for ref, patient in subscribers.items():
        try:
            opaque_id(patient)
        except ApiFault:
            continue
        try:
            links[patient] = opaque_id(ref) if patient not in links else None
        except ApiFault:
            links[patient] = None
    return {patient: ref for patient, ref in links.items() if ref is not None}


def _unbooked_case_access(doc, user):
    # A submitted case can carry a registry binding without an appointment.
    # Resolve only the exact original patient. Removed mappings are never
    # standalone cases. Historical batch reconstruction has its own scope.
    config = frappe.conf.get("open_practice_novitas_registry")
    practice = config.get("practice_id") if isinstance(config, dict) else None
    if not practice:
        return False
    subscribers = registry_mock_subscribers(practice, user)
    patient = subscribers.get(doc.subscriber_ref)
    if (not doc.subscriber_ref or not isinstance(patient, str)
            or unique_subscribers(subscribers).get(patient) != doc.subscriber_ref
            or doc.registry_binding_sha256 != registry_binding_fingerprint(practice, patient)):
        return False
    office = frappe.db.get_value("Registry Patient Role", {"name": patient, "practice": practice}, "office")
    return None if office and _can_read_billing_office(user, practice, office) else False


def registry_case_has_permission(doc, user=None, ptype=None):
    user = user or frappe.session.user
    binding = doc.registry_binding_sha256
    manual_session = getattr(doc, "charge_source", None) == "Manual" and doc.source_appointment
    if not binding and not manual_session and not (doc.chart_encounter_ref or "").startswith(REGISTRY_FLU_PREFIX):
        return None
    if not doc.source_appointment:
        return _unbooked_case_access(doc, user) if binding else False
    visit = frappe.db.get_value(
        DESK_APPOINTMENT, doc.source_appointment,
        ("registry_practice", "registry_office", "registry_patient"), as_dict=True,
    )
    if (not visit or not visit.registry_practice or not visit.registry_office or not visit.registry_patient
            or not _can_read_billing_office(user, visit.registry_practice, visit.registry_office)):
        return False
    if binding and binding != registry_binding_fingerprint(visit.registry_practice, visit.registry_patient):
        return False
    current = unique_subscribers(registry_mock_subscribers(visit.registry_practice, user))
    if not doc.subscriber_ref or current.get(visit.registry_patient) != doc.subscriber_ref:
        return None if _historical_case_read(doc, visit, user, ptype) else False
    return None


def registry_case_permission_query(user=None):
    """Apply the same current binding and office checks before pagination.

    A released historical case whose mapping has changed is direct-read only.
    """
    user = user or frappe.session.user
    table = "`tabOpenPractice Billing Case`"
    binding = f"COALESCE({table}.registry_binding_sha256, '')"
    # A literal LIKE wildcard collides with Frappe 16 list parameter binding.
    legacy = (
        f"({binding} = '' AND "
        f"SUBSTR(COALESCE({table}.chart_encounter_ref, ''), 1, {len(REGISTRY_FLU_PREFIX)}) != '{REGISTRY_FLU_PREFIX}' "
        f"AND (COALESCE({table}.charge_source, '') != 'Manual' OR COALESCE({table}.source_appointment, '') = ''))"
    )
    config = frappe.conf.get("open_practice_novitas_registry")
    practice = config.get("practice_id") if isinstance(config, dict) else None
    links = unique_subscribers(registry_mock_subscribers(practice, user)) if practice else {}
    if not links:
        return legacy
    offices = [
        frappe.db.escape(office)
        for office in frappe.get_all("Registry Office", filters={"practice": practice, "active": 1}, pluck="name")
        if _can_read_billing_office(user, practice, office)
    ]
    if not offices:
        return legacy
    pairs = [[ref, patient, registry_binding_fingerprint(practice, patient)] for patient, ref in links.items()]
    roster = frappe.db.escape(json.dumps(pairs, separators=(",", ":")))
    scope = frappe.db.escape(practice)
    allowed = ", ".join(offices)
    # Keep JSON_TABLE independent of the outer query. MariaDB 10.6 can
    # drop allowed rows when it correlates a JSON_TABLE over several cases.
    return f"""({legacy} OR {table}.name IN (
        SELECT c.name FROM {table} AS c
        JOIN JSON_TABLE({roster}, '$[*]' COLUMNS (
            subscriber VARCHAR(140) PATH '$[0]', patient VARCHAR(140) PATH '$[1]', digest CHAR(64) PATH '$[2]'
        )) AS mapping ON BINARY mapping.subscriber = c.subscriber_ref
        LEFT JOIN `tabOpenPractice Desk Appointment` AS visit
          ON visit.name = c.source_appointment
        LEFT JOIN `tabRegistry Patient Role` AS role_row
          ON role_row.name = BINARY mapping.patient
        WHERE (BINARY mapping.digest = c.registry_binding_sha256
               OR (COALESCE(c.registry_binding_sha256, '') = '' AND visit.name IS NOT NULL))
          AND (
              (BINARY visit.registry_practice = {scope} AND BINARY visit.registry_patient = mapping.patient
               AND BINARY visit.registry_office IN ({allowed}))
              OR (COALESCE(c.source_appointment, '') = '' AND BINARY role_row.practice = {scope}
                  AND BINARY role_row.office IN ({allowed}))
          )
    ))"""


def _registry_visit(source):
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
    ref = unique_subscribers(subscribers).get(visit.registry_patient)
    if not ref:
        raise ValueError("The session patient needs exactly one configured synthetic subscriber link.")
    return visit, ref


def _registry_mock_encounter(source):
    visit, subscriber = _registry_visit(source)
    return registry_flu_encounter_reference(source, visit.day, visit.slot, subscriber), subscriber


def validate_manual_source(case):
    if not case.source_appointment:
        if frappe.conf.get("open_practice_novitas_registry") is not None:
            raise ValueError("Start a linked manual charge from its wrapped registry session.")
        if (case.chart_encounter_ref or "").startswith((REGISTRY_FLU_PREFIX, DESK_ENCOUNTER_PREFIX)):
            raise ValueError("This encounter requires its original appointment.")
        return
    visit, subscriber = _registry_visit(case.source_appointment)
    if "ehr_exchange" in frappe.conf:
        expected = signed_visits.mapped_encounter(
            case.source_appointment, subscriber, visit.day,
            (visit.registry_practice, visit.registry_office, visit.registry_patient),
        )
    elif manual_charge.unlinked(frappe.conf):
        expected = case.source_appointment
    else:
        expected = registry_flu_encounter_reference(case.source_appointment, visit.day, visit.slot, subscriber)
    if (case.manual_visit_ref != expected or case.subscriber_ref != subscriber
            or str(case.service_date) != str(visit.day)):
        raise ValueError("The manual charge must match the wrapped visit.")


def registry_billing_path(source, day, slot, subscriber, case=None):
    reason, encounter, hold = _current_registry_path(source, day, slot, subscriber)
    if case and not hold:
        manual = getattr(case, "charge_source", None) == "Manual"
        if manual != bool(reason) or (manual and (
            case.manual_visit_ref != (encounter or source) or case.subscriber_ref != subscriber
            or str(case.service_date) != str(day)
        )):
            raise ValueError("The existing draft requires review before billing.")
    return reason, encounter, hold


def _current_registry_path(source, day, slot, subscriber):
    """Return the permitted route or the existing hold. A transport failure never enables entry."""
    if "ehr_exchange" in frappe.conf:
        ref, supported = signed_visits.capability(source, None, subscriber, day)
        return None if supported else manual_charge.UNSUPPORTED, ref, None
    if manual_charge.unlinked(frappe.conf):
        return manual_charge.UNLINKED, None, None
    encounter = registry_flu_encounter_reference(source, day, slot, subscriber)
    hold = _hold(source, encounter)
    if (hold and hold["status"] == "unsupported" and frappe.conf.get(manual_charge.MODE) == "linked"):
        reason = manual_charge.eligibility({
            "charge_source": "Manual", "subscriber_ref": subscriber, "service_date": day,
            "manual_visit_ref": encounter, "chart_encounter_ref": encounter,
        }, frappe.conf)
        return reason, encounter, None
    return None, encounter, hold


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


def prepare_registry_mock_billing(source, *, actor, request_id):
    """Use a scoped, locked booking and leave coverage and POS for biller review."""
    signed = "ehr_exchange" in frappe.conf
    if signed and not signed_visits.enabled(frappe.conf):
        raise ValueError(signed_visits.HELD)
    visit, subscriber = _registry_visit(source)
    if case := frappe.db.get_value(BILLING_CASE, {"source_appointment": source},
                                   ("name", "chart_encounter_ref", "subscriber_ref", "charge_source",
                                    "manual_visit_ref", "service_date", "docstatus"),
                                   as_dict=True, for_update=True):
        is_manual = getattr(case, "charge_source", None) == "Manual"
        if case.subscriber_ref != subscriber:
            raise ValueError("The billing subscriber changed.")
        if signed:
            if str(case.service_date) != str(visit.day) or not case.chart_encounter_ref:
                raise ValueError(signed_visits.HELD)
            signed_visits.mapped_encounter(
                source, subscriber, visit.day, (visit.registry_practice, visit.registry_office, visit.registry_patient),
                encounter=case.chart_encounter_ref,
            )
        elif not is_manual and case.chart_encounter_ref != registry_flu_encounter_reference(
                source, visit.day, visit.slot, subscriber):
            raise ValueError("The existing case no longer matches the synthetic billing handoff.")
        # Preflight may have opened a snapshot before a concurrent prepare committed.
        # Use a current read for the permission check as well as the lookup above.
        frappe.get_doc(BILLING_CASE, case.name, for_update=True).check_permission("read")
        if (is_manual or signed) and case.docstatus == 0:
            _, _, hold = registry_billing_path(source, visit.day, visit.slot, subscriber, case)
            if hold:
                raise ValueError("Verify signed clinical documentation before preparing charges.")
        if case.docstatus == 0 and charge_reconciliation.billing_held(
            visit.registry_practice, visit.registry_patient, visit.day, case.chart_encounter_ref or source,
            actor=actor, request_id=request_id,
        ):
            return charge_reconciliation.BillingHold()
        return case.name, False, is_manual
    reason, encounter, hold = registry_billing_path(source, visit.day, visit.slot, subscriber)
    if hold:
        raise ValueError("Verify signed clinical documentation before preparing charges.")
    load_site_roster().get_subscriber(subscriber)
    if charge_reconciliation.billing_held(
        visit.registry_practice, visit.registry_patient, visit.day, encounter or source, actor=actor, request_id=request_id,
    ):
        return charge_reconciliation.BillingHold()
    if reason:
        case = frappe.get_doc(
            doctype=BILLING_CASE, source_appointment=source, chart_encounter_ref=encounter,
            charge_source="Manual", manual_visit_ref=encounter or source, subscriber_ref=subscriber,
            service_date=visit.day, charges=[],
        )
    elif signed:
        # Read the signed diagnosis on insert. No procedure or charge is inferred from an appointment.
        case = frappe.get_doc(
            doctype=BILLING_CASE, source_appointment=source, chart_encounter_ref=encounter,
            charge_source="Chart", subscriber_ref=subscriber, service_date=visit.day, charges=[],
        )
    else:
        case = frappe.get_doc(
            doctype=BILLING_CASE, source_appointment=source, chart_encounter_ref=encounter,
            subscriber_ref=subscriber,
            charges=[{"procedure_code": "G0008", "charge": "25.00", "units": 1, "diagnosis_pointers": "1"}],
        )
    case.flags.registry_handoff = REGISTRY_HANDOFF_CREATION
    try:
        case.insert()
    except frappe.ValidationError:
        # Restore the registry API's ordinary held response. Its outer handler rolls back the transaction.
        frappe.clear_messages()
        raise ValueError("Review the visit before preparing charges.") from None
    return case.name, True, bool(reason)


def validate_mock_source(source, encounter_ref):
    if "ehr_exchange" in frappe.conf:
        if source:
            visit, subscriber = _registry_visit(source)
            if not encounter_ref:
                raise ValueError(signed_visits.HELD)
            signed_visits.mapped_encounter(
                source, subscriber, visit.day, (visit.registry_practice, visit.registry_office, visit.registry_patient),
                encounter=encounter_ref,
            )
            return subscriber, str(visit.day)
        if signed_visits.requires_session(encounter_ref):
            raise ValueError("Start this signed visit from its wrapped registry session.")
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
