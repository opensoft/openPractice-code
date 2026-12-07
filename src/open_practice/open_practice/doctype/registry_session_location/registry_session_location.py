import frappe
from frappe.model.document import Document

from open_practice.session_desk import CONTRACT_STATUSES


class RegistrySessionLocation(Document):
    def validate(self):
        if sum(bool(self.get(source)) for source in ("facility", "setup_source", "alf_key")) != 1:
            frappe.throw("A registry session location requires one facility, practice setup, or ALF registration.")
        if self.alf_key and (not self.alf_label or not self.alf_address
                             or self.alf_contract_status not in CONTRACT_STATUSES or self.alf_revision < 1):
            frappe.throw("Complete the ALF registration.")
