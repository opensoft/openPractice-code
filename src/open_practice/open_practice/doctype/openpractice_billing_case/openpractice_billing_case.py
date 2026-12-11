import frappe
from frappe.model.document import Document
from frappe.utils import getdate

from open_practice.billing import case_to_claim, coverage_digest, registry_coverage_version
from open_practice.desk_billing import REGISTRY_HANDOFF_CREATION, validate_mock_source
from open_practice.mock_openchart import REGISTRY_FLU_PREFIX, read_mock_billing_facts
from open_practice.site import load_site_registry_identity, load_site_roster, lock_billing_practice, require_test_site


class OpenPracticeBillingCase(Document):
    def validate(self):
        require_test_site()
        if (self.is_new() and (self.chart_encounter_ref or "").startswith(REGISTRY_FLU_PREFIX)
                and self.flags.get("registry_handoff") is not REGISTRY_HANDOFF_CREATION):
            frappe.throw("Prepare this case from its wrapped registry session.", frappe.PermissionError)
        previous = self.get_doc_before_save()
        try:
            if previous and previous.source_appointment != self.source_appointment:
                raise ValueError("The source appointment is fixed for this billing case.")
            validate_mock_source(self.source_appointment, self.chart_encounter_ref)
        except ValueError as error:
            frappe.throw(str(error))
        if self.docstatus == 0:
            try:
                facts = read_mock_billing_facts(self.chart_encounter_ref)
            except ValueError as error:
                frappe.throw(str(error))
            if previous and previous.chart_revision != facts.revision:
                self.coverage_verified = 0
            self.subscriber_ref = facts.subscriber_ref
            self.service_date = facts.service_date
            self.diagnosis_count = len(facts.diagnoses)
            self.chart_revision = facts.revision
            self.claim_batch = None
            self.registry_binding_sha256 = None
            self.registry_coverage_sha256 = None

    def _verified_binding(self):
        try:
            roster = load_site_roster()
            identity = load_site_registry_identity(
                self.subscriber_ref, service_dates=(self.service_date,), roster=roster,
            )
            case = self.as_dict()
            case_to_claim(case, today=getdate(), roster=roster, registry_identity=identity)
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
