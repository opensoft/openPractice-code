from base64 import b64decode
from binascii import Error as Base64Error
from collections import defaultdict
import json
import re
from hashlib import sha256
from typing import NamedTuple

import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime

from open_practice import clinical_billing, manual_charge
from open_practice.booked_renderers import require_booked_renderers
from open_practice.claim_follow_up import Submission
from open_practice.billing import coverage_digest, prepare_test_batch, registry_coverage_version, validate_test_batch
from open_practice.desk_billing import DESK_APPOINTMENT, validate_mock_source
from open_practice.frozen_837p import freeze_837p, load_frozen_json, render_frozen_837p, submitted_diagnoses
from open_practice.mock_openchart import REGISTRY_FLU_PREFIX, compare_mock_diagnoses
from open_practice.novitas_ack import MAX_REPORT_BYTES, correlate_acknowledgment, correlate_with_claims
from open_practice.registry.context import RegistryAccessDenied
from open_practice.registry.frappe_context import resolve_staff_actor
from open_practice.site import (
    load_site_registry_identity, load_site_roster, lock_billing_practice, matches_registry_link,
    registry_binding_fingerprint, require_test_site,
)


class OpenPracticeClaimBatch(Document):
    def validate(self):
        require_test_site()
        if self.docstatus == 0:
            self._clear_release()

    def _clear_release(self):
        self.frozen_billing = None
        self.phi_snapshot_ref = None
        self.file_sha256 = None
        self.interchange_control = None
        self.claim_count = 0
        self.portal_reference = None
        self.upload_file_sha256 = None
        self.interchange_error_code = None
        self.file_ack = "Pending"
        self.claim_ack = "Pending"
        self.portal_result = "Awaiting upload"

    def before_submit(self):
        self._clear_release()
        case_names = [row.billing_case for row in self.billing_cases]
        if not case_names or len(case_names) != len(set(case_names)):
            frappe.throw("Select distinct approved billing cases for this batch.")
        lock_billing_practice()
        cases = []
        for name in sorted(case_names):
            case = frappe.get_doc("OpenPractice Billing Case", name, for_update=True)
            case.check_permission("read")
            if case.docstatus != 1 or case.claim_batch:
                frappe.throw("A billing case is still a draft or already belongs to a released claim batch.")
            cases.append(case.as_dict())

        with clinical_billing.releasing(cases) as commitment:
            self._freeze(cases, case_names, commitment)

    def _freeze(self, cases, case_names, commitment):
        # Serialize allocation for the site's EDI settings through the release transaction.
        settings = frappe.db.get_singles_dict("OpenPractice EDI Settings", for_update=True)
        try:
            control_number = _next_interchange_control(settings)
            now = now_datetime()
            roster = load_site_roster()
            by_subscriber = defaultdict(list)
            for case in cases:
                by_subscriber[case["subscriber_ref"]].append(case)
            registry_identities = {
                ref: load_site_registry_identity(ref, cases=by_subscriber[ref], roster=roster)
                for ref in sorted(by_subscriber)
            }
            entries = {case["name"]: manual_charge.approved(case)
                       for case in cases if case.get("charge_source") == "Manual"}
            data = prepare_test_batch(
                settings, cases, control_number=control_number, now=now, roster=roster,
                registry_identities=registry_identities, manual_entries=entries,
            )
            require_booked_renderers(frappe, data, cases, registry_identities)
            versions = {}
            for case in cases:
                version = registry_coverage_version(case, registry_identities[case["subscriber_ref"]])
                if version:
                    versions[case["name"]] = version
            billing, phi = freeze_837p(data, control_number=control_number, now=now)
        except ValueError as error:
            frappe.throw(str(error))

        if commitment:
            billing[clinical_billing.STAMP] = commitment
        if roster:
            billing["synthetic_roster"] = {"approval_reference": roster.approval_reference, "sha256": roster.sha256}
        billing["registry_scope"] = sorted({
            (identity["practice_id"], identity["office_id"])
            for identity in registry_identities.values() if identity is not None
        })
        references = None
        if versions:
            references = json.dumps(versions, sort_keys=True, separators=(",", ":"))
            billing["coverage_versions_sha256"] = sha256(references.encode("utf-8")).hexdigest()
        provenance = None
        if entries:
            provenance = json.dumps({name: entry.provenance() for name, entry in entries.items()},
                                    sort_keys=True, separators=(",", ":"))
            billing["manual_provenance_sha256"] = sha256(provenance.encode()).hexdigest()
        if "ehr_exchange" in frappe.conf and len(entries) < len(cases):
            billing["exchange_review_sha256"] = clinical_billing.exchange_digest(cases)
        snapshot = frappe.get_doc(
            doctype="OpenPractice Claim PHI Snapshot",
            exchange_review_sha256=billing.get("exchange_review_sha256"),
            submission=self.name,
            frozen_phi=json.dumps(phi, separators=(",", ":")),
            coverage_versions=references,
            manual_provenance=provenance,
            registry_scope_sha256=_scope_digest(billing["registry_scope"]),
        ).insert(ignore_permissions=True)
        self.phi_snapshot_ref = snapshot.name
        if commitment:
            billing["clinical_snapshot_sha256"] = _scope_digest([self.name, snapshot.name])
        self.frozen_billing = json.dumps(billing, separators=(",", ":"))
        payload = _read_frozen_pair(self)
        try:
            validate_test_batch(payload)
        except ValueError as error:
            frappe.throw(str(error))
        self.file_sha256 = sha256(payload).hexdigest()
        self.interchange_control = f"{control_number:09d}"
        self.claim_count = len(cases)
        self.flags.released_cases = case_names
        self.set("billing_cases", [])

    def on_submit(self):
        for name in self.flags.released_cases:
            frappe.db.set_value("OpenPractice Billing Case", name, "claim_batch", self.name)

    def before_cancel(self):
        frappe.throw("A released submission is retained for reconstruction.")

    def before_update_after_submit(self):
        require_test_site()
        previous = self.get_doc_before_save()
        access = _require_frozen_registry_access(previous)
        if previous.portal_reference and self.portal_reference != previous.portal_reference:
            frappe.throw("The recorded portal transmission reference is fixed for this submission.")
        self.interchange_error_code = None
        if not self.portal_reference:
            self.file_ack = self.claim_ack = "Pending"
            self.portal_result = "Awaiting upload"
            self.upload_file_sha256 = None
            return
        frappe.only_for("OpenPractice Billing Evidence")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,79}", self.portal_reference):
            frappe.throw("Enter the portal transmission reference only.")
        if not previous.phi_snapshot_ref or not previous.file_sha256:
            frappe.throw("Upload evidence requires a frozen submission.")
        outbound = _read_released_payload(previous, checked_scope=access)
        evidence = _recorded_acknowledgments(self, outbound)
        with clinical_billing.before_upload(previous, portal_reference=self.portal_reference):
            self.upload_file_sha256 = previous.file_sha256
        if rejection := evidence.get("TA1"):
            self.interchange_error_code = rejection.note_code
            self.file_ack = self.claim_ack = "Not generated"
            self.portal_result = "Rejected"
            return
        self.file_ack = evidence["999"].status if "999" in evidence else "Pending"
        self.claim_ack = evidence["277CA"].status if "277CA" in evidence else "Pending"
        if self.file_ack == "Rejected":
            self.claim_ack = "Not generated"
        if "Rejected" in (self.file_ack, self.claim_ack):
            self.portal_result = "Rejected"
        elif self.file_ack in _ACCEPTED_FILE and self.claim_ack == "Accepted":
            self.portal_result = "Accepted"
        else:
            self.portal_result = "Awaiting acknowledgments"


def _next_interchange_control(settings):
    first = int(settings.get("first_interchange_control") or 0)
    if not 1 <= first <= 999_999_999:
        raise ValueError("Configure the first unused interchange control number in EDI Settings.")
    last = int(settings.get("last_interchange_control") or 0) or 999_999_999
    if not first <= last <= 999_999_999:
        raise ValueError("The last interchange control number must be between the first and 999999999.")

    used_controls = frappe.db.get_values(
        "OpenPractice Claim Batch",
        {"interchange_control": ["between", [f"{first:09d}", f"{last:09d}"]]},
        "interchange_control", order_by="interchange_control asc", for_update=True,
    )
    control = first
    for (used,) in used_controls:
        if used != f"{control:09d}":
            break
        control += 1
    if control > last:
        raise ValueError("The configured test interchange control number range is exhausted.")
    return control


def _legacy_scope_rows(names):
    """Read the oldest submissions together. Keep the lookup local to this permission check."""
    cases = defaultdict(list)
    appointments = set()
    manual = set()
    for case in frappe.get_all(
        "OpenPractice Billing Case", filters={"claim_batch": ["in", names]},
        fields=["claim_batch", "source_appointment", "registry_binding_sha256", "chart_encounter_ref"],
    ):
        cases[case.claim_batch].append(case)
        if case.source_appointment:
            appointments.add(case.source_appointment)
        elif case.registry_binding_sha256:
            manual.add(case.registry_binding_sha256)

    bookings = {}
    if appointments:
        bookings = {row.name: row for row in frappe.get_all(
            DESK_APPOINTMENT, filters={"name": ["in", sorted(appointments)]},
            fields=["name", "registry_practice", "registry_office", "registry_patient"],
        )}
    # A manual submission without a booking has only its original exact role digest.
    offices = {}
    if manual:
        for role in frappe.get_all("Registry Patient Role", fields=["name", "practice", "office"]):
            fingerprint = registry_binding_fingerprint(role.practice, role.name)
            if fingerprint in manual:
                offices[fingerprint] = (role.practice, role.office)
    return cases, bookings, offices


def _legacy_registry_scope(batch, lookup=None):
    cases_by_batch, bookings, offices = lookup or _legacy_scope_rows([batch.name])
    cases = cases_by_batch.get(batch.name)
    if not cases or len(cases) != batch.claim_count:
        raise RegistryAccessDenied()
    scopes = set()
    for case in cases:
        binding = case.registry_binding_sha256
        if case.source_appointment:
            # An incomplete or removed booking cannot be replaced with a current office grant.
            booking = bookings.get(case.source_appointment)
            if not booking:
                raise RegistryAccessDenied()
            practice, office = booking.registry_practice, booking.registry_office
            patient = booking.registry_patient
            if practice and office and patient:
                if binding and registry_binding_fingerprint(practice, patient) != binding:
                    raise RegistryAccessDenied()
                scopes.add((practice, office))
                continue
            if binding or practice or office or patient:
                raise RegistryAccessDenied()
        elif binding:
            if binding not in offices:
                raise RegistryAccessDenied()
            scopes.add(offices[binding])
            continue
        if (case.chart_encounter_ref or "").startswith(REGISTRY_FLU_PREFIX):
            raise RegistryAccessDenied()
    return sorted(scopes)


def _scope_digest(scope):
    return sha256(json.dumps(scope, separators=(",", ":")).encode("utf-8")).hexdigest()


def _valid_frozen_scope(scope, sealed):
    return (isinstance(scope, list)
            and all(isinstance(pair, (list, tuple)) and len(pair) == 2
                    and all(isinstance(value, str) and value for value in pair) for pair in scope)
            and (not sealed or sealed == _scope_digest(scope)))


def _frozen_scope(batch, frozen, sealed, legacy_lookup=None, *, checked_scope=None):
    # A legacy record may omit the list. Reuse only this operation's authorized
    # offices, and still verify the seal on the snapshot actually loaded.
    if "registry_scope" in frozen:
        scope = frozen["registry_scope"]
    elif checked_scope is not None:
        scope = checked_scope.offices
    else:
        scope = _legacy_registry_scope(batch, legacy_lookup)
    if not _valid_frozen_scope(scope, sealed):
        raise RegistryAccessDenied()
    return scope


def _verified_offices(batch, snapshot_name, submission, sealed, legacy_lookup=None):
    if not batch.phi_snapshot_ref or snapshot_name != batch.phi_snapshot_ref or submission != batch.name:
        raise RegistryAccessDenied()
    frozen = load_frozen_json(batch.frozen_billing)
    if not isinstance(frozen, dict):
        raise RegistryAccessDenied()
    scope = _frozen_scope(batch, frozen, sealed, legacy_lookup)
    # A complete legacy list lookup has already checked every case binding.
    # An explicit empty scope still needs an independent check.
    recovered = legacy_lookup is not None and "registry_scope" not in frozen
    if not recovered and not sealed and not scope and frappe.db.exists("OpenPractice Billing Case", {
        "claim_batch": batch.name, "registry_binding_sha256": ["is", "set"],
    }):
        raise RegistryAccessDenied()
    for pair in scope:
        yield tuple(pair)


class _CheckedScope(NamedTuple):
    offices: list[tuple[str, str]]
    seal: str | None


def _authorized_frozen_scope(batch, user, *, for_update=False):
    try:
        if not batch.phi_snapshot_ref:
            return None
        snapshot = frappe.db.get_value(
            "OpenPractice Claim PHI Snapshot", batch.phi_snapshot_ref,
            ["name", "submission", "registry_scope_sha256"], as_dict=True,
        )
        if not snapshot:
            return None
        seal = snapshot.registry_scope_sha256
        offices = list(_verified_offices(
            batch, snapshot.name, snapshot.submission, seal,
        ))
        for practice, office in offices:
            resolve_staff_actor(
                user, practice_id=practice, office_id=office,
                capability="patient.read", for_update=for_update,
            )
    except (AttributeError, RegistryAccessDenied, TypeError, ValueError):
        return None
    return _CheckedScope(offices, seal)


def _require_frozen_registry_access(batch):
    access = _authorized_frozen_scope(batch, frappe.session.user, for_update=True)
    if access is None:
        frappe.flags.disable_traceback = True
        frappe.throw("The frozen submission is unavailable in your registry scope.", frappe.PermissionError)
    return access


def registry_batch_has_permission(doc, user=None, ptype=None):
    """Apply the frozen scope to plain Desk and REST reads as well as evidence actions."""
    # During submit Frappe checks permission before before_submit freezes the pair.
    if doc.docstatus != 1:
        return None
    if not doc.frozen_billing or not doc.phi_snapshot_ref:
        if ptype in {"write", "submit"} and frappe.db.get_value(doc.doctype, doc.name, "docstatus") == 0:
            return None
        return False
    if _authorized_frozen_scope(doc, user or frappe.session.user) is None:
        return False
    return None


def _readable_offices(user):
    practices = frappe.get_all("Registry Roster Binding", filters={"active": 1, "user": user}, pluck="practice")
    if not practices:
        return
    for office in frappe.get_all("Registry Office", filters={"practice": ["in", practices], "active": 1},
                                 fields=["name", "practice"]):
        try:
            resolve_staff_actor(user, practice_id=office.practice, office_id=office.name, capability="patient.read")
        except RegistryAccessDenied:
            continue
        yield office.practice, office.name


def registry_batch_permission_query(user=None):
    """Filter before pagination. A multi-office submission requires every frozen grant."""
    user = user or frappe.session.user
    table = "`tabOpenPractice Claim Batch`"
    scope = f"JSON_EXTRACT({table}.frozen_billing, '$.registry_scope')"
    readable = set(_readable_offices(user))
    allowed = " OR ".join(
        f"(BINARY offices.practice = {frappe.db.escape(practice)} AND BINARY offices.office = {frappe.db.escape(office)})"
        for practice, office in sorted(readable)
    ) or "0"
    # Only the earliest releases need to recover offices from cases. A frozen scope
    # without a digest can still be checked set-wise, before counting and pagination.
    legacy = frappe.db.sql("""
        SELECT b.name, b.claim_count, b.frozen_billing, b.phi_snapshot_ref,
               s.name AS snapshot_name, s.submission, s.registry_scope_sha256
        FROM `tabOpenPractice Claim Batch` b
        JOIN `tabOpenPractice Claim PHI Snapshot` s ON s.name=b.phi_snapshot_ref AND s.submission=b.name
        WHERE b.docstatus=1 AND JSON_TYPE(b.frozen_billing)='OBJECT'
            AND JSON_CONTAINS_PATH(b.frozen_billing, 'one', '$.registry_scope')=0
    """, as_dict=True)
    lookup = _legacy_scope_rows([row.name for row in legacy]) if legacy else None
    names = []
    for row in legacy:
        try:
            offices = _verified_offices(
                row, row.snapshot_name, row.submission, row.registry_scope_sha256, lookup,
            )
            if all(pair in readable for pair in offices):
                names.append(frappe.db.escape(row.name))
        except (AttributeError, RegistryAccessDenied, TypeError, ValueError):
            continue
    older = f"{table}.name IN ({', '.join(names)})" if names else "0"
    return f"""({table}.docstatus=0 OR {older} OR (
        {table}.docstatus=1 AND JSON_TYPE({scope})='ARRAY'
        AND EXISTS (SELECT 1 FROM `tabOpenPractice Claim PHI Snapshot` s
            WHERE s.name={table}.phi_snapshot_ref AND BINARY s.name={table}.phi_snapshot_ref
            AND BINARY s.submission={table}.name AND (
                BINARY s.registry_scope_sha256=SHA2(JSON_COMPACT({scope}), 256)
                OR (COALESCE(s.registry_scope_sha256, '')='' AND (
                    JSON_LENGTH({scope})>0 OR NOT EXISTS (
                        SELECT 1 FROM `tabOpenPractice Billing Case` c
                        WHERE c.claim_batch={table}.name AND COALESCE(c.registry_binding_sha256, '')!=''
                    )
                ))
            ))
        AND NOT EXISTS (SELECT 1 FROM JSON_TABLE({scope}, '$[*]' COLUMNS (
            practice VARCHAR(141) PATH '$[0]', office VARCHAR(141) PATH '$[1]',
            extra INT EXISTS PATH '$[2]'
        )) AS offices WHERE offices.extra=1 OR NOT COALESCE(({allowed}), 0))
    ))"""


def _check_approved_versions(batch, references):
    # Submitted case digests are sealed at release. Never consult current patient data.
    approvals = frappe.get_all(
        "OpenPractice Billing Case",
        filters={"claim_batch": batch.name, "registry_coverage_sha256": ["is", "set"]},
        fields=["name", "registry_coverage_sha256"],
    )
    if not approvals and not references:
        return
    frozen = json.loads(references or "{}")
    if not isinstance(frozen, dict) or not approvals or len(frozen) != len(approvals):
        raise ValueError("Inconsistent claim coverage references.")
    for case in approvals:
        version = frozen.get(case.name)
        if not isinstance(version, str) or coverage_digest(version) != case.registry_coverage_sha256:
            raise ValueError("Coverage reference differs from the approved case.")


def _check_manual_entries(batch, provenance):
    saved = json.loads(provenance) if provenance else {}
    cases = frappe.get_all(
        "OpenPractice Billing Case", filters={"claim_batch": batch.name, "charge_source": "Manual"},
        fields=["name", "manual_digest", "manual_reason", "manual_actor", "manual_at", "manual_visit_ref"],
    )
    expected = {case.name: {
        "source": "manual", "entry_sha256": case.manual_digest, "actor": case.manual_actor,
        "entered_at": case.manual_at, "reason": case.manual_reason, "visit": case.manual_visit_ref,
    } for case in cases}
    if saved != expected or (provenance and not expected):
        raise ValueError("The frozen manual entry does not match the approved case.")


_BATCH_METADATA = {
    "registry_scope", "synthetic_roster", "coverage_versions_sha256", "manual_provenance_sha256",
    "clinical_snapshot_sha256", "exchange_review_sha256", clinical_billing.STAMP,
}


def _check_billing_metadata(batch, billing, sealed, checked_scope):
    if not isinstance(billing, dict):
        raise ValueError("Invalid frozen billing record.")
    if checked_scope is not None and checked_scope.seal != sealed:
        raise ValueError("The frozen registry scope changed.")
    if "registry_scope" in billing or sealed:
        try:
            _frozen_scope(batch, billing, sealed, checked_scope=checked_scope)
        except RegistryAccessDenied:
            raise ValueError("Invalid frozen registry scope.") from None
    for key in _BATCH_METADATA.intersection(billing):
        if key.endswith("_sha256") and not re.fullmatch(r"[0-9a-f]{64}", billing[key]):
            raise ValueError("Invalid frozen billing commitment.")
    if "synthetic_roster" in billing:
        roster = billing["synthetic_roster"]
        if (not isinstance(roster, dict) or set(roster) != {"approval_reference", "sha256"}
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}", roster["approval_reference"])
                or not re.fullmatch(r"[0-9a-f]{64}", roster["sha256"])):
            raise ValueError("Invalid frozen roster reference.")


def _read_frozen_pair(batch, *, released=False, checked_scope=None):
    snapshot = frappe.get_doc("OpenPractice Claim PHI Snapshot", batch.phi_snapshot_ref)
    if snapshot.submission != batch.name:
        frappe.throw("The restricted snapshot belongs to a different submission.")
    try:
        billing = load_frozen_json(batch.frozen_billing)
        _check_billing_metadata(batch, billing, snapshot.registry_scope_sha256, checked_scope)
        if ("clinical_snapshot_sha256" in billing
                and billing["clinical_snapshot_sha256"] != _scope_digest([batch.name, snapshot.name])):
            raise ValueError("The frozen clinical snapshot reference changed.")
        if snapshot.get("exchange_review_sha256") != billing.get("exchange_review_sha256"):
            raise ValueError("The linked chart review does not match the submission.")
        provenance = snapshot.get("manual_provenance")
        if (sha256(provenance.encode()).hexdigest() if provenance else None) != billing.get("manual_provenance_sha256"):
            raise ValueError("The manual provenance does not match the submission.")
        references = snapshot.coverage_versions
        if references and not snapshot.registry_scope_sha256:
            raise ValueError("The restricted coverage references lack a scope commitment.")
        digest = sha256(references.encode("utf-8")).hexdigest() if references else None
        if billing.get("coverage_versions_sha256") != digest:
            raise ValueError("The restricted coverage references do not match the submission.")
        if released:
            _check_approved_versions(batch, references)
            _check_manual_entries(batch, provenance)
        return render_frozen_837p(billing, load_frozen_json(snapshot.frozen_phi), metadata_keys=_BATCH_METADATA)
    except (ValueError, KeyError, TypeError):
        frappe.throw("The stored submission could not be reconstructed.")


_ACK_DOCTYPE = "OpenPractice Claim Acknowledgment"
_ACCEPTED_FILE = {"Accepted", "Accepted with errors"}


def _read_released_payload(batch, *, checked_scope=None):
    outbound = _read_frozen_pair(batch, released=True, checked_scope=checked_scope)
    if sha256(outbound).hexdigest() != batch.file_sha256:
        frappe.throw("The stored claim export does not match its release digest.")
    return outbound


def _decode_x12_report(report_base64):
    if not report_base64 or len(report_base64) > 4 * ((MAX_REPORT_BYTES + 2) // 3):
        raise ValueError("The X12 report is empty or too large.")
    try:
        return b64decode(report_base64, validate=True)
    except (Base64Error, ValueError):
        raise ValueError("Supply the original X12 report bytes.") from None


def _recorded_acknowledgments(batch, outbound):
    return _verified_reports(batch, outbound)[0]


def _verified_reports(batch, outbound):
    claims = ()
    records = frappe.db.get_values(
        _ACK_DOCTYPE, {"submission": batch.name},
        ["report_type", "portal_reference", "outbound_sha256", "report_sha256", "status", "scope", "report_base64"],
        as_dict=True, for_update=True,
    )
    invalid_evidence = "The saved acknowledgment evidence is inconsistent with this submission."
    results = {}
    for row in records:
        if (row.report_type not in {"TA1", "999", "277CA"} or row.report_type in results
                or row.portal_reference != batch.portal_reference or row.outbound_sha256 != batch.file_sha256):
            frappe.throw(invalid_evidence)
        try:
            report, individual = correlate_with_claims(outbound, _decode_x12_report(row.report_base64))
        except ValueError:
            frappe.throw(invalid_evidence)
        if (report.kind, report.report_sha256, report.status, report.scope) != (
            row.report_type, row.report_sha256, row.status, row.scope,
        ):
            frappe.throw(invalid_evidence)
        results[row.report_type] = report
        if row.report_type == "277CA":
            if report.scope == "claim" and len(individual) != batch.claim_count:
                frappe.throw(invalid_evidence)
            claims = individual
    if "TA1" in results and len(results) != 1:
        frappe.throw(invalid_evidence)
    if "277CA" in results and ("999" not in results or results["999"].status not in _ACCEPTED_FILE):
        frappe.throw(invalid_evidence)
    return results, claims


@frappe.whitelist(methods=["POST"])
def claim_results(name: str):
    """Reconstruct per-case 277CA results from the two retained reports on every read."""
    frappe.flags.claim_result_read = True
    frappe.flags.disable_traceback = True
    require_test_site()
    frappe.only_for("OpenPractice Test Biller")
    frappe.only_for("OpenPractice Billing Evidence")
    lock_billing_practice()
    batch = frappe.get_doc("OpenPractice Claim Batch", name, for_update=True)
    try:
        _submission(batch)
    except RegistryAccessDenied:
        frappe.throw("Select a recorded submission.", frappe.PermissionError)
    evidence, claims = _verified_reports(batch, _audited_payload(batch))
    report = evidence.get("277CA")
    if not report:
        frappe.throw("Record the matching 999 and 277CA first.")
    if (batch.file_ack != evidence["999"].status or batch.claim_ack != report.status
            or batch.portal_result != report.status):
        frappe.throw("The batch summary differs from the recorded acknowledgments.")
    rows = []
    for item in claims:
        case = frappe.get_doc("OpenPractice Billing Case", item.case)
        case.check_permission("read")
        if case.name != item.case or case.docstatus != 1 or case.claim_batch != batch.name:
            frappe.throw("The billing case is unavailable for this submission.", frappe.PermissionError)
        rows.append({"case": item.case, "status": item.status, "payer_control": item.payer_control})
    return {"scope": report.scope, "claims": rows}


@frappe.whitelist(methods=["POST"])
def record_novitas_acknowledgment(name: str, report_base64: str):
    require_test_site()
    frappe.flags.disable_traceback = True
    frappe.only_for("OpenPractice Billing Evidence")
    lock_billing_practice()
    batch = frappe.get_doc("OpenPractice Claim Batch", name, for_update=True)
    batch.check_permission("write")
    if (batch.docstatus != 1 or not batch.phi_snapshot_ref or not batch.frozen_billing
            or not batch.portal_reference or not batch.file_sha256 or batch.upload_file_sha256 != batch.file_sha256):
        frappe.throw("Record the Novitasphere transmission for this released submission first.")
    access = _require_frozen_registry_access(batch)
    outbound = _read_released_payload(batch, checked_scope=access)
    try:
        acknowledgment = correlate_acknowledgment(outbound, _decode_x12_report(report_base64))
    except ValueError as error:
        frappe.throw(str(error))

    evidence = _recorded_acknowledgments(batch, outbound)
    is_ta1 = acknowledgment.kind == "TA1"
    if evidence and is_ta1 != ("TA1" in evidence):
        frappe.throw("A rejected TA1 cannot accompany a 999 or 277CA for the same transmission.")
    file_evidence = evidence.get("999")
    if acknowledgment.kind == "277CA" and (not file_evidence or file_evidence.status not in _ACCEPTED_FILE):
        frappe.throw("Record the matching accepted 999 before the 277CA.")
    existing = evidence.get(acknowledgment.kind)
    if existing:
        if existing.report_sha256 != acknowledgment.report_sha256:
            frappe.throw("This submission already has different evidence for that acknowledgment.")
    else:
        frappe.get_doc(
            doctype=_ACK_DOCTYPE,
            submission=batch.name,
            portal_reference=batch.portal_reference,
            outbound_sha256=batch.file_sha256,
            report_type=acknowledgment.kind,
            report_sha256=acknowledgment.report_sha256,
            status=acknowledgment.status,
            scope=acknowledgment.scope,
            recorded_by=frappe.session.user,
            report_base64=report_base64,
        ).insert(ignore_permissions=True)
        batch.save()
    return {
        "kind": acknowledgment.kind, "status": acknowledgment.status, "scope": acknowledgment.scope,
        "report_sha256": acknowledgment.report_sha256, "portal_result": batch.portal_result,
    }


def _audited_payload(batch):
    access = _require_frozen_registry_access(batch)
    payload = _read_released_payload(batch, checked_scope=access)
    frappe.get_doc(
        doctype="OpenPractice Reconstruction Event",
        submission=batch.name,
        performed_by=frappe.session.user,
        file_sha256=batch.file_sha256,
    ).insert(ignore_permissions=True)
    return payload


@frappe.whitelist(methods=["POST"])
def compare_submitted_diagnoses(name: str):
    """Compare one released billing case. Never accept a patient, encounter or batch from the client."""
    frappe.flags.submitted_diagnosis_read = True
    require_test_site()
    frappe.flags.disable_traceback = True
    frappe.only_for("OpenPractice Billing Evidence")
    case = frappe.get_doc("OpenPractice Billing Case", name)
    case.check_permission("read")
    if case.docstatus != 1 or not case.claim_batch:
        frappe.throw("Select a released billing case.")
    if case.get("charge_source") == "Manual":
        frappe.throw("Manual charges have no comparable signed chart revision.")
    batch = frappe.get_doc("OpenPractice Claim Batch", case.claim_batch)
    batch.check_permission("read")
    if batch.docstatus != 1 or not batch.phi_snapshot_ref or not batch.frozen_billing:
        frappe.throw("The released submission is unavailable.")
    if not batch.portal_reference:
        _require_frozen_registry_access(batch)
        return {"status": "awaiting_upload"}
    if not batch.file_sha256 or batch.upload_file_sha256 != batch.file_sha256:
        frappe.throw("The upload does not match the released submission.")

    outbound = _audited_payload(batch)
    try:
        submitted = submitted_diagnoses(outbound, case.name)
    except ValueError:
        frappe.throw("The submitted diagnoses could not be verified.")

    unavailable = {"submitted": submitted, "current": [], "status": "unavailable"}
    try:
        if not matches_registry_link(case):
            return unavailable
        validate_mock_source(case.source_appointment, case.chart_encounter_ref)
    except ValueError:
        return unavailable
    if "ehr_exchange" in frappe.conf:
        if case.get(clinical_billing.STAMP):
            return unavailable
        return {"submitted": submitted, **clinical_billing.compare_exchange(case, submitted)}
    with clinical_billing.comparing(case, batch) as allowed:
        if not allowed:
            return unavailable
        comparison = compare_mock_diagnoses(
            case.chart_encounter_ref, case.subscriber_ref, case.chart_revision, submitted,
        )
    return {"submitted": submitted, **comparison}


@frappe.whitelist(methods=["POST"])
def download_837p(name: str):
    require_test_site()
    batch = frappe.get_doc("OpenPractice Claim Batch", name)
    batch.check_permission("read")
    frappe.only_for("OpenPractice Billing Evidence")
    if batch.docstatus != 1 or not batch.phi_snapshot_ref or not batch.frozen_billing:
        frappe.throw("Release the claim batch before downloading its 837P.")
    with clinical_billing.before_upload(batch):
        payload = _audited_payload(batch)
    frappe.local.response.update(
        filename=f"{batch.name}-TEST.837",
        filecontent=payload,
        type="download",
    )


def _submission(batch):
    batch.check_permission("read")
    if (batch.docstatus != 1 or not batch.portal_reference or not batch.frozen_billing
            or batch.file_sha256 != batch.upload_file_sha256):
        raise RegistryAccessDenied()
    return Submission.recorded(batch.name, batch.file_sha256, batch.phi_snapshot_ref, batch.portal_reference)


def _verified_file(batch):
    payload = _audited_payload(batch)
    _recorded_acknowledgments(batch, payload)
    return payload


def case_submission(case):
    """Verify case membership, both frozen records and any returned reports before staff action."""
    batch = frappe.get_doc("OpenPractice Claim Batch", case.claim_batch, for_update=True)
    receipt = _submission(batch)
    submitted_diagnoses(_verified_file(batch), case.name)
    return receipt


@frappe.whitelist(methods=["POST"])
def claim_follow_ups(name: str):
    """Read the caller's work for this exact upload. No lookup of current EHR facts."""
    require_test_site()
    frappe.flags.clinical_change_read = True
    frappe.flags.disable_traceback = True
    frappe.only_for("OpenPractice Test Biller")
    frappe.only_for("OpenPractice Billing Evidence")
    try:
        if "ehr_exchange" in frappe.conf:
            lock_billing_practice()
        batch = frappe.get_doc("OpenPractice Claim Batch", name)
        receipt = _submission(batch)
        with clinical_billing.assigned_requests(receipt) as requests:
            if requests:
                # Take the batch lock inside the journal transaction, as on the decision path.
                batch = frappe.get_doc("OpenPractice Claim Batch", name, for_update=True)
                if _submission(batch) != receipt:
                    raise RegistryAccessDenied()
                payload = _verified_file(batch)
                for item in requests:
                    item["submitted"] = submitted_diagnoses(payload, item["case"])
                frappe.only_for("OpenPractice Test Biller")
                frappe.only_for("OpenPractice Billing Evidence")
                batch.check_permission("read")
        return requests
    except (RegistryAccessDenied, ValueError):
        frappe.throw("Claim follow-up is unavailable for this submission.", frappe.PermissionError)
