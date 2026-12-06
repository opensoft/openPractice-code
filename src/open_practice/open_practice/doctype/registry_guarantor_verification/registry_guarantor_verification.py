import frappe
from frappe.model.document import Document


class RegistryGuarantorVerification(Document):
    def validate(self):
        if not self.is_new():
            frappe.throw("Guarantor verification is append-only.", frappe.PermissionError)

    def on_trash(self):
        frappe.throw("Guarantor verification is append-only.", frappe.PermissionError)
