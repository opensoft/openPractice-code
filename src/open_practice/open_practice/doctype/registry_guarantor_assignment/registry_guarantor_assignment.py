import frappe
from frappe.model.document import Document


class RegistryGuarantorAssignment(Document):
    def validate(self):
        if not self.is_new():
            frappe.throw("Registry evidence is append-only.", frappe.PermissionError)

    def on_trash(self):
        frappe.throw("Registry evidence is append-only.", frappe.PermissionError)
