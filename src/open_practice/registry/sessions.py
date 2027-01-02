"""Practice-scoped scheduling for patients registered in the versioned registry."""

from collections import Counter
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from hashlib import sha256
import json
from unicodedata import normalize

import frappe

from open_practice import frappe_session_desk as desk, signed_visits
from open_practice.desk_billing import (
    BILLING_CASE, prepare_registry_mock_billing, registry_billing_path, registry_mock_subscribers, unique_subscribers,
)
from open_practice.documentation import filing_clock
from open_practice.session_desk import CONTRACT_STATUSES, TransitionConflict, _location_text, local_booking_minute
from open_practice.session_desk_staffing import AdjacentRosters, STANDARD_VISIT, staffing_date, staffing_report, visit_type
from open_practice.site import registry_binding_fingerprint

from . import audit, charge_reconciliation, lifecycle, receipts, session_coverage
from .frappe_context import authorize_request
from .patients import parse_party_name
from .practice_binding import CONNECTED, SESSION_LOCATION
from .tokens import RegistryTokens
from .transport import ApiFault, closed_fields, opaque_id


CAPABILITY = "session.schedule"
SCOPE_FIELDS = {"practice_id", "office_id"}
SESSION_FIELDS = ("name", "registry_patient", "registry_provider", "location", "day", "slot", "mode", "events", "visit_type")
ALF_FIELDS = ("name", "alf_label", "alf_address", "alf_contract_status", "alf_revision")


def _scope(payload, practice):
    office = opaque_id(payload["office_id"])
    if not desk.enabled():
        raise ApiFault(403, "permission_denied")
    return office, authorize_request(
        practice_id=practice, office_id=office, capability=CAPABILITY, for_update=True,
    )


def _clinicians(practice, *, selected=None, include_raw=False):
    """Only explicit human clinicians. Scheduling access alone confers no eligibility."""
    # Recheck eligibility with a locking read on booking, even if earlier
    # practice or patient reads established a transaction snapshot.
    selector = "" if selected is None else " AND r.name = %(selected)s FOR UPDATE"
    records = frappe.db.sql(
        """SELECT r.name AS provider_id, p.legal_name_json
             FROM `tabRegistry Roster Binding` AS r
             JOIN `tabRegistry Party` AS p ON p.name = r.party_id AND p.practice = r.practice
             JOIN `tabUser` AS u ON u.name = r.user
        LEFT JOIN `tabRegistry Roster Binding` AS other
               ON other.practice = r.practice AND other.user = r.user AND other.active = 1 AND other.name <> r.name
            WHERE r.practice = %(practice)s AND r.active = 1 AND r.is_clinician = 1
              AND r.actor_kind = 'human' AND p.kind = 'person' AND u.enabled = 1
              AND u.name NOT IN ('Administrator', 'Guest') AND other.name IS NULL
              AND BINARY r.practice = BINARY %(practice)s AND BINARY p.practice = BINARY r.practice
              AND BINARY p.name = BINARY r.party_id""" + selector,
        {"practice": practice, "selected": selected}, as_dict=True,
    )
    choices = []
    for row in records:
        if selected is not None and row.provider_id != selected:
            continue
        try:
            opaque_id(row.provider_id)
            name = parse_party_name(json.loads(row.legal_name_json))["legal_name"]
        except (ApiFault, TypeError, ValueError, RecursionError):
            # A malformed entry is ineligible. Other visits remain readable.
            continue
        label = name.get("single") or " ".join([*name["given"], name["family"], name.get("suffix", "")]).strip()
        choices.append({"provider_id": row.provider_id, "label": label})
    counts = Counter(_location_key(item["label"]) for item in choices)
    for item in choices:
        if include_raw:
            # Portal display must not copy the internal roster ID suffix.
            item["raw_label"] = item["label"]
        if counts[_location_key(item["label"])] > 1:
            suffix = f" ({item['provider_id']})"
            item["label"] += suffix
            while _location_key(item["label"]) in counts:
                item["label"] += suffix
    return sorted(choices, key=lambda item: (item["label"].casefold(), item["provider_id"]))


def _location_key(value):
    return normalize("NFC", " ".join(value.casefold().split()))


def _lock_setup_clinic(office, source, label):
    # Setup saves take the setup lock before practice. Booking already owns
    # practice, so never wait on a concurrent save in the opposite order.
    try:
        rows = frappe.db.sql(
            """SELECT setup.office_name
                 FROM `tabRegistry Office` AS office
                 JOIN `tabRegistry Practice` AS practice
                   ON practice.name = office.practice AND practice.primary_office = office.name
                 JOIN `tabOpenPractice Practice Setup` AS setup ON setup.name = practice.setup_source
                WHERE office.name = %s AND setup.name = %s AND setup.connection_status = %s
                  AND setup.office_name <> ''
                FOR UPDATE NOWAIT""",
            (office, source, CONNECTED),
        )
    except frappe.QueryTimeoutError:
        return False
    return bool(rows and rows[0][0] == label)


def _lock_booking_site(office, site):
    # Desk archive and rename take a facility lock, independent of the practice.
    # The list can be an older snapshot. Compare the raw label before disambiguation.
    link = frappe.db.get_value(SESSION_LOCATION, {"office": office, "facility": site.location_id},
                               "name", for_update=True)
    if not link:
        # Setup clinics and registered ALFs use the link itself as the location.
        source = frappe.db.get_value(SESSION_LOCATION, {"office": office, "name": site.location_id},
                                     ("setup_source", "alf_key", "alf_label"), as_dict=True, for_update=True)
        if not source:
            return False
        if source.alf_key:
            return not source.setup_source and site.kind == "alf" and source.alf_label == site.label
        return bool(source.setup_source and site.kind == "clinic"
                    and _lock_setup_clinic(office, source.setup_source, site.label))
    current = frappe.db.get_value(desk.FACILITY, site.location_id, ("archived", "kind", "label"),
                                  as_dict=True, for_update=True)
    return bool(current and not current.archived and current.kind == site.kind and current.label == site.label)


def _location_rows(office, *, selected=None):
    rows = frappe.db.sql(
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
            UNION ALL
           SELECT link.name AS location_id, link.alf_label AS label, 'alf' AS kind
             FROM `tabRegistry Session Location` AS link
            WHERE link.office = %s AND link.alf_key <> ''
            ORDER BY label, location_id""",
        (office, office, CONNECTED, office), as_dict=True,
    )
    if selected is not None:
        site = next((row for row in rows if row.location_id == selected), None)
        if not site or not _lock_booking_site(office, site):
            return []
    # Distinct facilities can share a display name. Use the same label in both views.
    counts = Counter(_location_key(row.label) for row in rows)
    for row in rows:
        key = _location_key(row.label)
        if counts[key] > 1 or key.startswith("saved location ("):
            row.label = f"{row.label} ({row.location_id})"
            while _location_key(row.label) in counts:
                row.label += f" ({row.location_id})"
    return rows


def _alf_result(row):
    return {
        "location_id": row.name,
        "label": row.alf_label,
        "address": row.alf_address,
        "contract_status": row.alf_contract_status,
        "revision": row.alf_revision,
    }


def _agreement_status(payload):
    status = payload["contract_status"]
    if status not in CONTRACT_STATUSES:
        raise ApiFault(400, "invalid_request")
    return status


def list_alf_locations(payload, practice, request_id):
    closed_fields(payload, SCOPE_FIELDS)
    office, actor = _scope(payload, practice)
    rows = frappe.get_all(
        SESSION_LOCATION, filters={"office": office, "alf_key": ["is", "set"]},
        fields=ALF_FIELDS, order_by="alf_label asc, name asc",
    )
    audit.record_event(actor, action="list_alf_locations", request_id=request_id, subjects=[office])
    return {"locations": [_alf_result(row) for row in rows]}


def register_alf_location(payload, practice, request_id):
    closed_fields(payload, SCOPE_FIELDS | {"label", "address", "contract_status"})
    office, actor = _scope(payload, practice)
    try:
        label = _location_text(payload, "label", "facility name", 140)
        address = _location_text(payload, "address", "facility address", 140)
    except ValueError:
        raise ApiFault(400, "invalid_request") from None
    status = _agreement_status(payload)
    identity = [_location_key(value) for value in (label, address)]
    key = sha256(json.dumps(identity).encode()).hexdigest()
    # The versioned API holds the practice row lock until this write and its audit commit.
    existing = frappe.db.get_value(SESSION_LOCATION, {"office": office, "alf_key": key}, ALF_FIELDS,
                                   as_dict=True, for_update=True)
    if existing:
        if existing.alf_contract_status != status:
            raise ApiFault(409, "location_exists")
        audit.record_event(actor, action="replay_register_alf_location", request_id=request_id,
                           subjects=[office, existing.name])
        return _alf_result(existing)
    row = frappe.get_doc(
        doctype=SESSION_LOCATION, office=office, alf_key=key, alf_label=label, alf_address=address,
        alf_contract_status=status, alf_revision=1,
    ).insert(ignore_permissions=True)
    result = _alf_result(row)
    audit.record_event(actor, action="register_alf_location", request_id=request_id,
                       subjects=[office, row.name], after=result)
    return result


def set_alf_agreement(payload, practice, request_id):
    closed_fields(payload, SCOPE_FIELDS | {"location_id", "expected_revision", "contract_status"})
    office, actor = _scope(payload, practice)
    location = opaque_id(payload["location_id"])
    revision = payload["expected_revision"]
    if type(revision) is not int or revision < 1:
        raise ApiFault(400, "invalid_request")
    status = _agreement_status(payload)
    row = frappe.db.get_value(
        SESSION_LOCATION, {"name": location, "office": office, "alf_key": ["is", "set"]},
        ALF_FIELDS, as_dict=True, for_update=True,
    )
    if not row:
        raise ApiFault(404, "not_found")
    before = _alf_result(row)
    if status == row.alf_contract_status:
        audit.record_event(actor, action="replay_set_alf_agreement", request_id=request_id,
                           subjects=[office, location])
        return before
    if revision != row.alf_revision:
        raise ApiFault(409, "stale_revision")
    updates = {"alf_contract_status": status, "alf_revision": revision + 1}
    frappe.db.set_value(SESSION_LOCATION, location, updates)
    row.update(updates)
    result = _alf_result(row)
    audit.record_event(actor, action="set_alf_agreement", request_id=request_id,
                       subjects=[office, location], before=before, after=result)
    return result


def _visit_ref(appointment):
    """A display label for matching procedure cards, never a lookup or write key."""
    value = sha256(f"registry-schedule-v1:{appointment}".encode()).hexdigest()[:16].upper()
    return "-".join(value[i:i + 4] for i in range(0, len(value), 4))


def _project(row, location_kind=None):
    events = json.loads(row.events)
    stage = events[-1]["stage"]
    result = {
        "appointment_id": row.name,
        "patient_id": row.registry_patient,
        "provider_id": getattr(row, "registry_provider", None) or None,
        "location_id": row.location,
        "location_kind": location_kind,
        "day": str(row.day),
        "time": row.slot,
        "mode": row.mode,
        "visit_type": getattr(row, "visit_type", None) or STANDARD_VISIT,
        "stage": stage,
        "ready_for_billing": stage == "wrapped",
    }
    if result["visit_type"] != STANDARD_VISIT:
        result["visit_ref"] = _visit_ref(row.name)
    return result


def _session_event(row):
    # Retain the actual readiness decision, without the transient chart read or its deadline.
    return {key: value for key, value in row.items() if key not in {
        "can_prepare_mock_billing", "billing_case_id", "billing_check_required", "documentation_hold", "manual_billing",
        "filing_clock", "visit_ref",
    }}


def _visit(practice, office, appointment, *, for_update=True):
    row = frappe.db.get_value(
        desk.APPOINTMENT,
        {"name": appointment, "registry_practice": practice, "registry_office": office},
        SESSION_FIELDS, as_dict=True, for_update=for_update,
    )
    if not row:
        raise ApiFault(404, "not_found")
    return row


def _allows_activity(practice, office, patient, day):
    if not lifecycle.allows_activity(practice, patient, day, office=office):
        raise ApiFault(409, "patient_inactive")


def _staffing_inputs(payload):
    closed_fields(payload, SCOPE_FIELDS | {"day"}, {"coverage_location"})
    location = opaque_id(payload["coverage_location"]) if "coverage_location" in payload else None
    try:
        return staffing_date(desk.session_date(payload["day"])), location
    except (TypeError, ValueError):
        raise ApiFault(400, "invalid_request") from None


def prepare_coverage(payload, practice):
    """Read the selected day and mapped adjacent rosters only for an explicit coverage request."""
    day, location = _staffing_inputs(payload)
    if not location or not desk.enabled():
        return None
    office = opaque_id(payload["office_id"])
    if not frappe.db.get_value(desk.APPOINTMENT, {
        "registry_practice": practice, "registry_office": office, "location": location,
        **desk.dated_staffing_filters(day),
    }, "name"):
        return None
    return session_coverage.fetch(frappe, practice, office, location, day.isoformat())


def _describe_gaps(coverage, bookings, location):
    """Resolve exactly the engine's affected bookings from the same scoped snapshot."""
    if coverage is None:
        return
    labels = {
        row["name"]: {
            "visit_ref": _visit_ref(row["name"]), "day": str(row["day"]), "time": local_booking_minute(row["slot"]),
        }
        for row in bookings if row["location"] == location
    }
    counts = Counter(label["visit_ref"] for label in labels.values())
    for state in ("published", "revised", "approved"):
        for gap in coverage[state] or ():
            ids = gap.pop("booking_ids")
            gap["affected_visits"] = len(ids)
            visits = [labels[key] for key in ids]
            # Preserve the count but never suggest an ambiguous match.
            if all(v["time"] and counts[v["visit_ref"]] == 1 for v in visits):
                gap["affected_appointments"] = sorted(visits, key=lambda v: (v["day"], v["time"], v["visit_ref"]))


def session_demand(payload, practice, request_id, *, prepared=None):
    """Compare current demand to one optional workforce read without exposing identities."""
    day, selected = _staffing_inputs(payload)
    office, actor = _scope(payload, practice)
    evidence = session_coverage.current(frappe, prepared, practice, office, selected, day.isoformat())
    # Only legacy Desk bookings can predate staffing snapshots. Registry standard visits have no demand.
    # A booking may have committed while this request waited for the practice lock.
    bookings = frappe.db.get_values(
        desk.APPOINTMENT,
        {"registry_practice": practice, "registry_office": office, **desk.dated_staffing_filters(day)},
        ("name", *desk.STAFFING_FIELDS), as_dict=True, for_update=True,
    )
    locations = {row.location_id: row.label for row in _location_rows(office)}

    # A single native work date cannot attest to coverage for a previous day's procedure.
    carry_in = any(row["location"] == selected and str(row["day"]) < day.isoformat() for row in bookings)

    def read(location, _day):
        if location != selected or not evidence:
            return None
        rosters, includes_previous = evidence
        if carry_in and not includes_previous:
            return None
        return AdjacentRosters(rosters[0], rosters[1:]) if len(rosters) > 1 else rosters[0]

    report = staffing_report(bookings, day, read)
    subjects = set()
    for site in report:
        site["label"] = locations.get(site["location"], f"Saved location ({site['location']})")
        _describe_gaps(site["coverage"], bookings, site["location"])
        for interval in site["demand"]:
            # Only the audit journal needs to identify the underlying appointments.
            subjects.update(interval.pop("booking_ids"))
    scope = [office, *sorted(subjects)]
    if selected:
        site = next((item for item in report if item["location"] == selected), None)
        if site:
            scope.append(site["location"])
        available = site is not None and site["coverage"] is not None
        audit.record_event(actor, action="session_coverage", request_id=request_id, subjects=scope,
                           after={"day": day.isoformat(), "available": available})
    else:
        audit.record_event(actor, action="session_demand", request_id=request_id, subjects=scope)
    return {"locations": report}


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
        desk.APPOINTMENT, filters={"registry_practice": practice, "registry_office": office, "day": day,
                                   "stage": ["!=", "cancelled"]},
        fields=SESSION_FIELDS, order_by="slot asc, name asc",
    )
    audit.record_event(
        actor, action="list_sessions", request_id=request_id,
        subjects=list(dict.fromkeys(subject for row in rows for subject in (row.name, row.registry_patient))),
    )
    sessions = [_project(row, kinds.get(row.location)) for row in rows]
    _apply_billing_status(sessions, practice, office)
    return {"locations": locations, "providers": _clinicians(practice), "sessions": sessions}


def _current_billing_setup():
    """Frappe web workers can keep a site configuration snapshot across requests."""
    def billing_fields(settings):
        routing = {
            key: value for key, value in settings.items()
            if key.startswith(("open_practice_novitas_", "open_practice_mock_"))
            or key in {"ehr_exchange", "open_practice_manual_charge_entry",
                       "open_practice_practicelab", "open_practice_test_filing_deadlines"}
        }
        # Keep JSON booleans distinct from numeric flags, including nested capabilities.
        return json.dumps(routing, sort_keys=True, allow_nan=False)

    try:
        # The default read is uncached on Frappe 15 and 16. Never mix a new
        # chart route with subscriber data from the current request's snapshot.
        latest = frappe.get_site_config()
        return isinstance(latest, dict) and billing_fields(latest) == billing_fields(frappe.conf)
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def _apply_billing_status(sessions, practice, office):
    if any(row["stage"] == "wrapped" for row in sessions) and not _current_billing_setup():
        for row in sessions:
            if row["stage"] == "wrapped":
                row.update(ready_for_billing=False, billing_check_required=True)
        return

    # A completed session and an eligible flu claim are separate decisions.
    # Use the configured practice only, without looking up any chart or subscriber.
    config = frappe.conf.get("open_practice_novitas_registry")
    configured = isinstance(config, dict) and config.get("practice_id") == practice
    wrapped = []
    for row in sessions:
        if row["stage"] != "wrapped":
            continue
        if row["mode"] == "in-person":
            wrapped.append(row)
        elif row["mode"] == "telemedicine" and configured and frappe.conf.get("open_practice_novitas_test") == 1:
            row.update(ready_for_billing=False, billing_check_required=True, billing_hold="flu_in_person_required")
    if not wrapped:
        return
    signed = "ehr_exchange" in frappe.conf
    subscribers = registry_mock_subscribers(practice) if not signed or signed_visits.enabled(frappe.conf) else {}
    if not subscribers or not _can_read_patient(practice, office):
        # Scheduling alone grants no chart read. Do not disclose which visits have a link.
        if configured:
            for row in wrapped:
                row.update(ready_for_billing=False, billing_check_required=True)
        return

    links = unique_subscribers(subscribers)
    eligible = []
    for row in wrapped:
        if row["patient_id"] in links:
            eligible.append(row)
        else:
            row.update(ready_for_billing=False, billing_check_required=True)
    if not eligible:
        return
    cases = frappe.get_all(
        BILLING_CASE, filters={"source_appointment": ["in", [row["appointment_id"] for row in eligible]]},
        fields=["name", "source_appointment", "claim_batch", "charge_source", "docstatus", "chart_encounter_ref",
                "manual_visit_ref", "subscriber_ref", "service_date", "registry_binding_sha256"],
    )
    by_appointment = {case.source_appointment: case for case in cases}
    signed_refs = signed_visits.listed_encounters(eligible, links, practice, office) if signed else {}
    pending = []
    for row in eligible:
        visit = row["appointment_id"]
        case = by_appointment.get(visit)
        subscriber = links[row["patient_id"]]
        binding = getattr(case, "registry_binding_sha256", None)
        if ((case and case.subscriber_ref != subscriber)
                or (binding and binding != registry_binding_fingerprint(practice, row["patient_id"]))):
            row.update(ready_for_billing=False, billing_check_required=True)
            continue
        if signed:
            encounter = signed_refs.get(visit)
            if not encounter:
                row.update(ready_for_billing=False, billing_check_required=True)
                continue
            if case and (case.chart_encounter_ref != encounter or str(case.service_date) != str(row["day"])):
                row.update(ready_for_billing=False, billing_check_required=True)
                continue
            if not case or case.docstatus == 0:
                # Prepare is an explicit capability check. Listing never presumes final documentation.
                row.update(ready_for_billing=False, billing_check_required=True)
            if not case or not case.claim_batch:
                check = (row["patient_id"], str(row["day"]), encounter)
                pending.append((row, case, case and case.charge_source == "Manual", check))
                continue
        if case and getattr(case, "charge_source", None) == "Manual" and case.docstatus == 1:
            row.update(manual_billing=True)
        elif not case or not case.claim_batch:
            try:
                reason, encounter, hold = registry_billing_path(visit, row["day"], row["time"], subscriber, case)
            except (ValueError, TypeError):
                row.update(ready_for_billing=False, billing_check_required=True)
                continue
            if hold:
                row.update(ready_for_billing=False, documentation_hold=hold)
                continue
            check = (row["patient_id"], str(row["day"]), encounter or visit)
            pending.append((row, case, reason, check))
            continue
        row.update(can_prepare_mock_billing=True, billing_case_id=case.name)

    held = charge_reconciliation.preview_holds(practice, (entry[3] for entry in pending))
    for row, case, reason, check in pending:
        if check in held:
            row.update(ready_for_billing=False, billing_check_required=True)
            continue
        if signed and not case:
            # Only mapped, authorized visits with an explicit check action reach this point.
            # Use a separate, explicit status. Silence keeps the existing neutral clock.
            deadlines = frappe.conf.get("open_practice_test_filing_deadlines")
            due = deadlines.get(row["appointment_id"]) if isinstance(deadlines, dict) else None
            row["filing_clock"] = filing_clock(due)
        if reason:
            row.update(manual_billing=True)
        row.update(can_prepare_mock_billing=True, billing_case_id=case.name if case else None)


def _can_read_patient(practice, office):
    try:
        authorize_request(practice_id=practice, office_id=office, capability="patient.read", for_update=True)
    except frappe.PermissionError:
        return False
    return True


def _native_status(practice, office):
    cfg = frappe.conf.get("ehr_exchange")
    if not isinstance(cfg, dict) or not ("documentation_status_pin" in cfg or cfg.get("handoff_enabled") is True):
        return False
    # Another explicitly admitted office keeps its ordinary signed billing path.
    # A malformed native route must never be taken as permission to bypass finality.
    route = cfg.get("handoff_office")
    if not isinstance(route, list) or len(route) != 2:
        return True
    try:
        return [opaque_id(value) for value in route] == [practice, office]
    except ApiFault:
        return True


def _statuses(practice, office, rows):
    """Read only locally mapped visits, outside the practice write transaction."""
    from open_practice.ehr_handoff import StatusPreview

    if not _current_billing_setup():
        return {}
    for capability in (CAPABILITY, "patient.read"):
        authorize_request(practice_id=practice, office_id=office, capability=capability, for_update=False)
    subscribers = unique_subscribers(registry_mock_subscribers(practice))
    candidates = [r for r in rows if r["patient_id"] in subscribers]
    mapped = signed_visits.listed_encounters(candidates, subscribers, practice, office, include_links=True)
    preview = StatusPreview(practice, office)
    return {r["appointment_id"]: preview.read(*mapped[r["appointment_id"]], subscribers[r["patient_id"]])
            for r in candidates if r["appointment_id"] in mapped}


def apply_documentation_status(payload, practice, result):
    """An optional status failure cannot turn an already committed booking into a failed write."""
    try:
        if not _native_status(practice, payload["office_id"]):
            return
        rows = [r for r in result.get("sessions", [result]) if "filing_clock" in r]
        if not rows:
            return
        statuses = _statuses(practice, payload["office_id"], rows)
        for row in rows:
            if statuses.get(row["appointment_id"]) == "unsigned":
                row["documentation_hold"] = dict(row.pop("filing_clock"), status="unsigned")
                row.pop("can_prepare_mock_billing", None)
    except Exception:
        # Keep the neutral clock. The preparation endpoint obtains its own fresh evidence.
        return


def prepare_documentation_status(payload, practice):
    """Only an exact final response can admit native preparation, including a manual draft."""
    closed_fields(payload, SCOPE_FIELDS | {"appointment_id"})
    office = opaque_id(payload["office_id"])
    if not _native_status(practice, office) or not signed_visits.enabled(frappe.conf):
        return None
    if not desk.enabled():
        raise ApiFault(403, "permission_denied")
    authorize_request(practice_id=practice, office_id=office, capability="patient.read", for_update=False)
    visit = _visit(practice, office, opaque_id(payload["appointment_id"]), for_update=False)
    row = _project(visit)
    if (row["stage"] != "wrapped" or row["mode"] != "in-person"
            or _statuses(practice, office, [row]).get(visit.name) != "final"):
        raise ApiFault(409, "action_held")
    return row


def prepare_mock_billing(payload, practice, request_id, *, prepared=None):
    closed_fields(payload, SCOPE_FIELDS | {"appointment_id"})
    office, actor = _scope(payload, practice)
    if not _current_billing_setup():
        raise ApiFault(409, "action_held")
    signed = "ehr_exchange" in frappe.conf
    if (signed and not signed_visits.enabled(frappe.conf)) or not registry_mock_subscribers(practice):
        raise ApiFault(403, "permission_denied")
    authorize_request(practice_id=practice, office_id=office, capability="patient.read", for_update=True)
    visit = _visit(practice, office, opaque_id(payload["appointment_id"]))
    _allows_activity(practice, office, visit.registry_patient, visit.day)
    if _native_status(practice, office) and prepared != _project(visit):
        raise ApiFault(409, "action_held")
    try:
        result = prepare_registry_mock_billing(visit.name, actor=actor, request_id=request_id)
        if isinstance(result, charge_reconciliation.BillingHold):
            return result
        case, created, manual = result
    except ValueError:
        raise ApiFault(409, "action_held") from None
    audit.record_event(
        actor, action="prepare_mock_billing" if created else "read_mock_billing_case", request_id=request_id,
        subjects=[visit.registry_patient, visit.name, case],
        reason_code="manual_charge" if manual else ("signed_chart" if signed else "mock_openchart"),
    )
    return {"billing_case_id": case}



def _booking_receipt(actor, patient, intent):
    # Read only after the practice lock and the current eligibility checks.
    name, digest, stored = receipts.lookup(
        RegistryTokens(audit._master_key()), actor, "book_session",
        frappe.request.headers.get("Idempotency-Key"), intent,
    )
    if stored is None:
        return name, digest, None
    reference = frappe.db.get_value(receipts.TYPE, name, "result_ref", for_update=True)
    if stored != patient or not reference:
        raise ApiFault(409, "session_conflict")
    return name, digest, reference


def shared_schedule(practice):
    """Only the practice explicitly enrolled in the pilot shares this 15-minute pool."""
    return frappe.conf.get("open_practice_portal_schedule") == practice


def _elapsed_start(day, minute, zone):
    local = datetime.combine(day, datetime.min.time(), zone) + timedelta(minutes=minute)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        return None  # A skipped or repeated wall time has no unique appointment start.
    return local.astimezone(timezone.utc)


def capacity_available(db, booking, *, previous=None, override=False, staff=False, zone=None, snapshot=None):
    """Both writers hold the practice lock. Read the current winner after waiting."""
    return bool(available_sources(db, booking, (previous,), override=override, staff=staff, zone=zone,
                                  snapshot=snapshot))


def available_sources(db, booking, sources, *, override=False, staff=False, zone=None, snapshot=None):
    """Return the source appointments that can move here. None represents a new booking."""
    allowed = set(sources)
    day = date.fromisoformat(booking["day"])
    start = _minute(booking["slot"])
    zone = ZoneInfo(zone or db.get_value("Registry Practice", booking["registry_practice"],
                                        "time_zone", for_update=True))
    instant = _elapsed_start(day, start, zone)
    if instant is None or not allowed:
        return set()
    days = [day.isoformat()]
    # A prior family visit may last up to an hour. The proposed interval
    # can also be a longer, uninterrupted coverage window.
    if start < 59 and day > date.min:
        days.append((day - timedelta(days=1)).isoformat())
    if start + booking.get("portal_minutes", 15) > 1440 and day < date.max:
        days.append((day + timedelta(days=1)).isoformat())
    if _rounds_conflict(booking, day, start, zone=zone, snapshot=snapshot):
        return set()
    # Only a single locked search may reuse rows. Confirmation starts a fresh search.
    key = (booking["registry_practice"], *days)
    if snapshot is not None and key in snapshot:
        rows = snapshot[key]
    else:
        rows = _capacity_rows(db, booking["registry_practice"], days)
        if snapshot is not None:
            snapshot[key] = rows
    if rows is None:
        return set()
    for row in rows:
        if row.stage == "cancelled" or (len(allowed) == 1 and row.name in allowed):
            continue
        if _blocks_capacity(row, booking, instant, zone, override=override, staff=staff):
            # Only the move replacing this very occurrence can ignore its conflict.
            allowed.intersection_update((row.name,))
            if not allowed:
                break
    return allowed


def _has_rounds_calendar(practice, snapshot):
    if getattr(getattr(frappe, "local", None), "site", None) != "registry.localhost":
        return False
    if frappe.conf.get("open_practice_flutter_portal") == practice:
        return True
    # Plain registry acceptance sites have no portal storage. Check once per list.
    table = "openpractice_portal_records"
    cache = snapshot if snapshot is not None else {}
    if table not in cache:
        cache[table] = table in frappe.db.get_tables(cached=False)
    return cache[table]


def _rounds_conflict(booking, day, start, *, zone=None, snapshot=None):
    """A reserved development shift survives disabling either portal switch."""
    practice = booking["registry_practice"]
    if not _has_rounds_calendar(practice, snapshot):
        return False
    from ..patient_portal.installed.store import shift_blocks

    minutes = booking.get("portal_minutes", 15)
    days = [day.isoformat()]
    if start + minutes > 1440 and day < date.max:
        days.append((day + timedelta(days=1)).isoformat())
    blocks = shift_blocks(practice, booking["registry_provider"], days, snapshot)
    if not blocks:
        return False
    if zone is None:
        zone = ZoneInfo(frappe.db.get_value("Registry Practice", practice, "time_zone", for_update=True))
    instant = _elapsed_start(day, start, zone)
    if instant is None:
        return True
    finish = instant + timedelta(minutes=minutes)
    for when, first, last in blocks:
        start_at = _elapsed_start(date.fromisoformat(when), first, zone)
        end_at = _elapsed_start(date.fromisoformat(when), last, zone)
        if not start_at or not end_at or (instant < end_at and finish > start_at):
            return True
    return False


def _capacity_rows(db, practice, days):
    rows = db.get_values(
        desk.APPOINTMENT, {"registry_practice": practice, "day": ["in", days]},
        ("name", "registry_office", "registry_provider", "registry_patient", "location", "mode", "day", "slot", "stage"),
        as_dict=True, for_update=True,
    )
    # The rehearsal stores lengths independently of the portal entry switch.
    # Existing registry appointments retain their length when the UI is disabled.
    if getattr(getattr(frappe, "local", None), "site", None) == "registry.localhost":
        grouped = [row for row in rows if row.stage != "cancelled" and row.registry_patient
                   and row.name.startswith("group-")]
        if grouped:
            from ..patient_portal.installed.store import load_durations
            # A list projection supplies only get_values. SQL belongs to the locked connection.
            if not load_durations(frappe.db, practice, grouped):
                return None
    return rows


def _blocks_capacity(row, booking, instant, zone, *, override, staff):
    same_patient = row.registry_patient == booking["registry_patient"]
    if not same_patient and (override or row.registry_provider != booking["registry_provider"]):
        return False
    minute = local_booking_minute(row.slot)
    if not minute:
        return True
    other = _elapsed_start(date.fromisoformat(str(row.day)), _minute(minute), zone)
    if other is None:
        return True
    offset = (other - instant).total_seconds()
    if offset >= booking.get("portal_minutes", 15) * 60 or offset <= -row.get("portal_minutes", 15) * 60:
        return False
    if staff and same_patient and offset == 0 and all(
        row[key] == booking[key] for key in ("registry_office", "location", "mode")
    ):
        # The Desk validates the full natural-key match and any original receipt.
        return False
    return True


def _minute(value):
    hour, minute = value.split(":")
    return int(hour) * 60 + int(minute)


def book_session(payload, practice, request_id):
    closed_fields(payload, SCOPE_FIELDS | {"patient_id", "provider_id", "location_id", "day", "time", "mode"}, {"visit_type"})
    office, actor = _scope(payload, practice)
    patient = opaque_id(payload["patient_id"])
    location = opaque_id(payload["location_id"])
    sites = _location_rows(office, selected=location if shared_schedule(practice) else None)
    site = next((row for row in sites if row.location_id == location), None)
    if site is None:
        raise ApiFault(404, "not_found")
    try:
        _, mode, day, slot = desk.session_slot({**payload, "location": location})
        if payload.get("visit_type", STANDARD_VISIT) != STANDARD_VISIT:
            staffing_date(day)
        visit = visit_type(payload)
    except ValueError:
        raise ApiFault(400, "invalid_request") from None
    _allows_activity(practice, office, patient, day)
    provider = opaque_id(payload["provider_id"])
    if not _clinicians(practice, selected=provider):
        raise ApiFault(404, "not_found")
    # Preserve the booking key. A different clinician on retry must
    # conflict with the saved assignment, never create a second visit.
    reference = "visit-" + sha256(json.dumps([practice, office, patient, location, mode, day, slot]).encode()).hexdigest()
    booking = {
        "registry_practice": practice, "registry_office": office, "registry_patient": patient,
        "location": location, "mode": mode, "day": day, "slot": slot,
        "roster": "[]", "visit_type": visit, "registry_provider": provider,
    }
    receipt, digest, replay_of = _booking_receipt(actor, patient, {**payload, "visit_type": visit})
    if shared_schedule(practice):
        if replay_of is None and not capacity_available(frappe.db, booking, staff=True):
            raise ApiFault(409, "session_conflict")
        # A fresh request after cancellation needs a new occurrence. Stale
        # retries still have to identify the saved occurrence via replay_of.
        reference = "visit-" + sha256(receipt.encode()).hexdigest()
    elif replay_of is None and _rounds_conflict(booking, date.fromisoformat(day), _minute(slot)):
        raise ApiFault(409, "session_conflict")
    try:
        reference = desk.save_session_booking(reference, booking, replay_of=replay_of)
    except TransitionConflict:
        raise ApiFault(409, "session_conflict") from None
    if replay_of is None:
        receipts.record(receipt, digest, patient, result_ref=reference)
    row = _visit(practice, office, reference)
    result = _project(row, site.kind)
    _apply_billing_status([result], practice, office)
    audit.record_event(actor, action="book_session", request_id=request_id,
                       subjects=[patient, reference], after=_session_event(result))
    return result


def advance_session(payload, practice, request_id):
    closed_fields(payload, SCOPE_FIELDS | {"appointment_id", "stage"}, {"chart_complete"})
    office, actor = _scope(payload, practice)
    if "chart_complete" in payload and type(payload["chart_complete"]) is not bool:
        raise ApiFault(400, "invalid_request")
    row = _visit(practice, office, opaque_id(payload["appointment_id"]))
    _allows_activity(practice, office, row.registry_patient, row.day)
    before = _session_event(_project(row))
    try:
        desk.advance_session_row(row, payload)
    except TransitionConflict:
        raise ApiFault(409, "session_conflict") from None
    except ValueError:
        raise ApiFault(400, "chart_confirmation_required") from None
    after = _project(row)
    _apply_billing_status([after], practice, office)
    audit.record_event(actor, action="advance_session", request_id=request_id,
                       subjects=[row.registry_patient, row.name], before=before, after=_session_event(after))
    return after
