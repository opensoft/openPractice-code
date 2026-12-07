"""Practice-scoped scheduling for patients registered in the versioned registry."""

from hashlib import sha256
import json

import frappe

from open_practice import frappe_session_desk as desk
from open_practice.desk_billing import BILLING_CASE, prepare_registry_mock_billing, registry_mock_subscribers
from open_practice.session_desk import TransitionConflict
from open_practice.session_desk_staffing import STANDARD_VISIT

from . import audit, lifecycle
from .frappe_context import authorize_request
from .practice_binding import CONNECTED
from .transport import ApiFault, closed_fields, opaque_id


CAPABILITY = "session.schedule"
SCOPE_FIELDS = {"practice_id", "office_id"}
SESSION_FIELDS = ("name", "registry_patient", "location", "day", "slot", "mode", "events")


def _scope(payload, practice):
    office = opaque_id(payload["office_id"])
    if not desk.enabled():
        raise ApiFault(403, "permission_denied")
    return office, authorize_request(
        practice_id=practice, office_id=office, capability=CAPABILITY, for_update=True,
    )


def _location_rows(office):
    return frappe.db.sql(
        """SELECT DISTINCT site.name AS location_id, site.label, site.kind
             FROM `tabRegistry Session Location` AS link
             INNER JOIN `tabOpenPractice Desk Facility` AS site ON site.name = link.facility
            WHERE link.office = %s AND site.archived = 0 AND site.kind IN ('clinic', 'alf')
            UNION ALL
           SELECT link.name AS location_id, setup.office_name AS label, 'clinic' AS kind
             FROM `tabRegistry Session Location` AS link
             INNER JOIN `tabRegistry Office` AS office ON office.name = link.office
             INNER JOIN `tabRegistry Practice` AS practice
                ON practice.name = office.practice AND practice.primary_office = office.name
               AND practice.setup_source = link.setup_source
             INNER JOIN `tabOpenPractice Practice Setup` AS setup ON setup.name = link.setup_source
            WHERE link.office = %s AND setup.connection_status = %s AND setup.office_name <> ''
            ORDER BY label, location_id""",
        (office, office, CONNECTED), as_dict=True,
    )


def _project(row, location_kind=None):
    events = json.loads(row.events)
    stage = events[-1]["stage"]
    return {
        "appointment_id": row.name,
        "patient_id": row.registry_patient,
        "location_id": row.location,
        "location_kind": location_kind,
        "day": str(row.day),
        "time": row.slot,
        "mode": row.mode,
        "stage": stage,
        "ready_for_billing": stage == "wrapped",
    }


def _visit(practice, office, appointment):
    row = frappe.db.get_value(
        desk.APPOINTMENT,
        {"name": appointment, "registry_practice": practice, "registry_office": office},
        SESSION_FIELDS, as_dict=True, for_update=True,
    )
    if not row:
        raise ApiFault(404, "not_found")
    return row


def _allows_activity(practice, office, patient, day):
    if not lifecycle.allows_activity(practice, patient, day, office=office):
        raise ApiFault(409, "patient_inactive")


def list_sessions(payload, practice, request_id):
    closed_fields(payload, SCOPE_FIELDS | {"day"})
    office, actor = _scope(payload, practice)
    try:
        day = desk.session_date(payload["day"])
    except (TypeError, ValueError):
        raise ApiFault(400, "invalid_request") from None
    locations = _location_rows(office)
    kinds = {row.location_id: row.kind for row in locations}
    rows = frappe.get_all(
        desk.APPOINTMENT, filters={"registry_practice": practice, "registry_office": office, "day": day},
        fields=SESSION_FIELDS, order_by="slot asc, name asc",
    )
    audit.record_event(
        actor, action="list_sessions", request_id=request_id,
        subjects=list(dict.fromkeys(subject for row in rows for subject in (row.name, row.registry_patient))),
    )
    sessions = [_project(row, kinds.get(row.location)) for row in rows]
    subscribers = registry_mock_subscribers(practice)
    if subscribers and _can_read_patient(practice, office):
        mapped_patients = {patient for patient in subscribers.values() if isinstance(patient, str)}
        eligible = [row for row in sessions if row["ready_for_billing"] and row["mode"] == "in-person"
                    and row["patient_id"] in mapped_patients]
        if eligible:
            cases = frappe.get_all(
                BILLING_CASE, filters={"source_appointment": ["in", [row["appointment_id"] for row in eligible]]},
                fields=["name", "source_appointment"],
            )
            by_appointment = {case.source_appointment: case.name for case in cases}
            for row in eligible:
                row["can_prepare_mock_billing"] = True
                row["billing_case_id"] = by_appointment.get(row["appointment_id"])
    return {"locations": locations, "sessions": sessions}


def _can_read_patient(practice, office):
    try:
        authorize_request(practice_id=practice, office_id=office, capability="patient.read", for_update=True)
    except frappe.PermissionError:
        return False
    return True


def prepare_mock_billing(payload, practice, request_id):
    closed_fields(payload, SCOPE_FIELDS | {"appointment_id"})
    office, actor = _scope(payload, practice)
    if not registry_mock_subscribers(practice):
        raise ApiFault(403, "permission_denied")
    authorize_request(practice_id=practice, office_id=office, capability="patient.read", for_update=True)
    visit = _visit(practice, office, opaque_id(payload["appointment_id"]))
    _allows_activity(practice, office, visit.registry_patient, visit.day)
    try:
        case, created = prepare_registry_mock_billing(visit.name)
    except ValueError:
        raise ApiFault(409, "action_held") from None
    audit.record_event(
        actor, action="prepare_mock_billing" if created else "read_mock_billing_case", request_id=request_id,
        subjects=[visit.registry_patient, visit.name, case], reason_code="mock_openchart",
    )
    return {"billing_case_id": case}



def book_session(payload, practice, request_id):
    closed_fields(payload, SCOPE_FIELDS | {"patient_id", "location_id", "day", "time", "mode"})
    office, actor = _scope(payload, practice)
    patient = opaque_id(payload["patient_id"])
    location = opaque_id(payload["location_id"])
    site = next((row for row in _location_rows(office) if row.location_id == location), None)
    if site is None:
        raise ApiFault(404, "not_found")
    try:
        _, mode, day, slot = desk.session_slot({**payload, "location": location})
    except ValueError:
        raise ApiFault(400, "invalid_request") from None
    _allows_activity(practice, office, patient, day)
    reference = "visit-" + sha256(json.dumps([practice, office, patient, location, mode, day, slot]).encode()).hexdigest()
    booking = {
        "registry_practice": practice, "registry_office": office, "registry_patient": patient,
        "location": location, "mode": mode, "day": day, "slot": slot,
        "roster": "[]", "visit_type": STANDARD_VISIT,
    }
    try:
        desk.save_session_booking(reference, booking)
    except TransitionConflict:
        raise ApiFault(409, "session_conflict") from None
    row = _visit(practice, office, reference)
    result = _project(row, site.kind)
    audit.record_event(actor, action="book_session", request_id=request_id,
                       subjects=[patient, reference], after=result)
    return result


def advance_session(payload, practice, request_id):
    closed_fields(payload, SCOPE_FIELDS | {"appointment_id", "stage"}, {"chart_complete"})
    office, actor = _scope(payload, practice)
    if "chart_complete" in payload and type(payload["chart_complete"]) is not bool:
        raise ApiFault(400, "invalid_request")
    row = _visit(practice, office, opaque_id(payload["appointment_id"]))
    _allows_activity(practice, office, row.registry_patient, row.day)
    before = _project(row)
    try:
        desk.advance_session_row(row, payload)
    except TransitionConflict:
        raise ApiFault(409, "session_conflict") from None
    except ValueError:
        raise ApiFault(400, "chart_confirmation_required") from None
    after = _project(row)
    audit.record_event(actor, action="advance_session", request_id=request_id,
                       subjects=[row.registry_patient, row.name], before=before, after=after)
    return after
