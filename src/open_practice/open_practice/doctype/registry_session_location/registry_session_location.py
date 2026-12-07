import frappe
from frappe.model.document import Document


class RegistrySessionLocation(Document):
    def validate(self):
        if bool(self.get("facility")) == bool(self.get("setup_source")):
            frappe.throw("A registry session location requires one facility or practice setup.")
