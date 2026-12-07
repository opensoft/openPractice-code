import frappe
from frappe.model.document import Document

from open_practice.session_desk import CONTRACT_STATUSES


class RegistrySessionLocation(Document):
    def validate(self):
        if sum(bool(self.get(source)) for source in ("facility", "setup_source", "alf_key")) != 1:
            frappe.throw("A registry session location requires one facility, practice setup, or ALF registration.")
        if self.get("alf_key") and (
            not self.get("alf_label") or not self.get("alf_address")
            or self.get("alf_contract_status") not in CONTRACT_STATUSES or (self.get("alf_revision") or 0) < 1
        ):
            frappe.throw("Complete the ALF registration.")
