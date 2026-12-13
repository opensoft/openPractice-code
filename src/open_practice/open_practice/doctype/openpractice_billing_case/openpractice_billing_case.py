from datetime import datetime, timezone

import frappe
from frappe.model.document import Document
from frappe.utils import getdate

from open_practice import clinical_billing, manual_charge
from open_practice.billing import CHART_SOURCES, case_to_claim, coverage_digest, registry_coverage_version
from open_practice.desk_billing import REGISTRY_HANDOFF_CREATION, validate_manual_source, validate_mock_source
from open_practice.mock_openchart import REGISTRY_FLU_PREFIX
from open_practice.site import (
    load_site_registry_identity, load_site_roster, lock_billing_practice, registry_draft_binding, require_test_site,
)


MANUAL_FIELDS = ("manual_visit_ref", "manual_diagnoses", "manual_final", "manual_reason",
                 "manual_actor", "manual_at", "manual_digest")


class OpenPracticeBillingCase(Document):
    def onload(self):
        if (frappe.conf.get("ehr_exchange") and self.docstatus == 1 and self.claim_batch
                and self.get("charge_source") in CHART_SOURCES and not self.get(clinical_billing.STAMP)):
            from open_practice.exchange_review import can_review

            if can_review(self):
                self.set_onload("signed_claim_review", True)

    def validate(self):
        require_test_site()
        if (self.is_new() and (self.chart_encounter_ref or "").startswith(REGISTRY_FLU_PREFIX)
                and self.flags.get("registry_handoff") is not REGISTRY_HANDOFF_CREATION):
            frappe.throw("Prepare this case from its wrapped registry session.", frappe.PermissionError)
        previous = self.get_doc_before_save()
        self.clinical_review_sha256 = previous.get("clinical_review_sha256") if previous else None
        self.registry_binding_sha256 = previous.get("registry_binding_sha256") if previous else None
        try:
            if previous and previous.source_appointment != self.source_appointment:
                raise ValueError("The source appointment is fixed for this billing case.")
            source = self.get("charge_source") or "Chart"
            if previous and (previous.get("charge_source") or "Chart") != source:
                raise ValueError("The saved charge source cannot be changed.")
            if source == "Manual":
                self._manual(previous)
                return
            if source != "Chart" or any(self.get(k) for k in MANUAL_FIELDS):
                raise ValueError("Chart cases cannot carry a manual entry.")
            self.manual_visit_ref = None
            if (self.is_new() and self.source_appointment and "ehr_exchange" in frappe.conf
                    and self.flags.get("registry_handoff") is not REGISTRY_HANDOFF_CREATION):
                frappe.throw("Start this case from the wrapped session.", frappe.PermissionError)
            linked = validate_mock_source(self.source_appointment, self.chart_encounter_ref)
            if not self.get("charges") and not (linked and self.docstatus == 0):
                raise ValueError("A chart case requires service lines.")
            if linked and self.docstatus == 1 and (self.subscriber_ref, str(self.service_date)) != linked:
                raise ValueError("The signed case must match the wrapped visit.")
        except ValueError as error:
            frappe.throw(str(error))
        if self.docstatus == 0:
            try:
                facts, self.clinical_review_sha256 = clinical_billing.capture(self.as_dict())
                if linked and (facts.subscriber_ref, str(facts.service_date)) != linked:
                    raise ValueError("The signed chart does not match the wrapped visit.")
                binding = registry_draft_binding(facts.subscriber_ref, facts.service_date) if "ehr_exchange" in frappe.conf else None
                if previous and previous.registry_binding_sha256 and previous.registry_binding_sha256 != binding:
                    raise ValueError("The saved registry binding changed.")
            except ValueError as error:
                frappe.throw(str(error))
            if previous and previous.chart_revision != facts.revision:
                self.coverage_verified = 0
            self.subscriber_ref = facts.subscriber_ref
            self.service_date = facts.service_date
            self.diagnosis_count = len(facts.diagnoses)
            self.chart_revision = facts.revision
            self.claim_batch = None
            self.registry_binding_sha256 = binding
            self.registry_coverage_sha256 = None

    def _manual(self, previous):
        user = frappe.session.user
        if not user or user in ("Administrator", "Guest") or "OpenPractice Test Biller" not in frappe.get_roles():
            frappe.throw("A named test biller is required.", frappe.PermissionError)
        if self.is_new() and self.source_appointment and self.flags.get("registry_handoff") is not REGISTRY_HANDOFF_CREATION:
            frappe.throw("Start this case from the wrapped session.", frappe.PermissionError)
        if previous and (previous.docstatus != 0 or previous.claim_batch):
            raise ValueError("An approved manual charge is locked to its submission.")
        self.chart_encounter_ref = None if manual_charge.unlinked(frappe.conf) else self.manual_visit_ref
        self.chart_revision = None
        validate_manual_source(self)
        reason = manual_charge.eligibility(self.as_dict(), frappe.conf)
        if previous and (
            previous.manual_visit_ref != self.manual_visit_ref or previous.subscriber_ref != self.subscriber_ref
            or str(previous.service_date) != str(self.service_date) or previous.manual_reason != reason
        ):
            raise ValueError("The saved visit, subscriber, date and billing source are fixed.")
        self.manual_reason = reason
        self.claim_batch = self.synthetic_roster_sha256 = None
        self.registry_coverage_sha256 = None
        binding = registry_draft_binding(self.subscriber_ref, self.service_date) if "ehr_exchange" in frappe.conf else None
        if previous and previous.registry_binding_sha256 and previous.registry_binding_sha256 != binding:
            raise ValueError("The saved registry binding changed.")
        self.registry_binding_sha256 = binding
        if not self.manual_diagnoses and not self.get("charges") and self.docstatus == 0:
            # The wrapped session can create an empty draft, never a diagnosis or a service line.
            self.manual_actor = self.manual_at = self.manual_digest = None
            self.diagnosis_count = self.manual_final = self.coverage_verified = 0
            return
        self.manual_diagnoses = ", ".join(manual_charge.diagnoses(self.manual_diagnoses))
        self.diagnosis_count = len(self.manual_diagnoses.split(","))
        if previous and previous.manual_digest:
            self.manual_actor = previous.manual_actor
            self.manual_at = previous.manual_at
            self.manual_digest = previous.manual_digest
            if self.docstatus == 1:
                manual_charge.approved(self.as_dict())
                return
            if manual_charge.capture(self.as_dict()).digest == previous.manual_digest:
                return
        if self.docstatus != 0:
            raise ValueError("Save the completed manual charge before approval.")
        self.manual_actor = user
        self.manual_at = datetime.now(timezone.utc).isoformat()
        self.manual_digest = manual_charge.capture(self.as_dict()).digest

    def _verified_binding(self):
        try:
            roster = load_site_roster()
            case = self.as_dict()
            identity = load_site_registry_identity(self.subscriber_ref, cases=[case], roster=roster)
            if self.registry_binding_sha256 and (not identity or self.registry_binding_sha256 != identity["binding_sha256"]):
                raise ValueError("The saved registry binding changed.")
            entry = manual_charge.approved(case) if case.get("charge_source") == "Manual" else None
            with clinical_billing.releasing([case]):
                case_to_claim(case, today=getdate(), roster=roster, registry_identity=identity, manual_entry=entry)
            return (
                roster.sha256 if roster else None,
                identity["binding_sha256"] if identity else None,
                coverage_digest(registry_coverage_version(case, identity)),
            )
        except ValueError as error:
            frappe.throw(str(error))

    def before_submit(self):
        self.synthetic_roster_sha256, self.registry_binding_sha256, self.registry_coverage_sha256 = (
            self._verified_binding()
        )


def _reviewable_coverage(name):
    require_test_site()
    frappe.only_for("OpenPractice Test Biller")
    lock_billing_practice()
    case = frappe.get_doc("OpenPractice Billing Case", name, for_update=True)
    case.check_permission("read")
    case.check_permission("submit")
    if case.docstatus != 1 or case.claim_batch or not case.registry_binding_sha256:
        frappe.throw("Only an approved, unreleased registry case can have its coverage reviewed.")
    roster, binding, digest = case._verified_binding()
    if not digest:
        frappe.throw("This case has no registry coverage to reapprove.")
    if binding != case.registry_binding_sha256 or not roster:
        frappe.throw("Coverage review requires the original registry binding and an approved synthetic roster.")
    return case, digest, roster


@frappe.whitelist(methods=["POST"])
def review_registry_coverage(name: str):
    case, digest, roster = _reviewable_coverage(name)
    roster_changed = case.synthetic_roster_sha256 != roster
    return {
        "digest": digest, "roster_digest": roster, "roster_changed": roster_changed,
        "changed": roster_changed or case.registry_coverage_sha256 != digest,
    }


@frappe.whitelist(methods=["POST"])
def reapprove_registry_coverage(name: str, reviewed_digest: str, reviewed_roster: str):
    case, digest, roster = _reviewable_coverage(name)
    if reviewed_digest != digest or reviewed_roster != roster:
        frappe.throw("Coverage or roster changed again. Review the current coverage version.")
    if case.registry_coverage_sha256 != digest or case.synthetic_roster_sha256 != roster:
        # Only unreleased cases can move to a freshly reviewed pair under the case lock.
        previous = case.registry_coverage_sha256 or "unbound"
        old_roster = case.synthetic_roster_sha256
        case.db_set({"registry_coverage_sha256": digest, "synthetic_roster_sha256": roster})
        note = f"Registry coverage reapproved from {previous} to {digest}."
        if old_roster != roster:
            note += f" Approved roster changed from {old_roster} to {roster}."
        case.add_comment("Info", note)
    return {"approved": True}


@frappe.whitelist(methods=["POST"])
def review_clinical_change(name: str, work_id: str | None = None, action: str | None = None):
    require_test_site()
    frappe.flags.clinical_change_read = True
    frappe.flags.disable_traceback = True
    frappe.only_for("OpenPractice Test Biller")
    frappe.only_for("OpenPractice Billing Evidence")
    if "ehr_exchange" in frappe.conf:
        lock_billing_practice()
    case = frappe.get_doc("OpenPractice Billing Case", name, for_update=True)
    case.check_permission("read")
    return clinical_billing.review(case, work_id, action)
