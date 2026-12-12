import frappe
from frappe.model.document import Document


class RegistryGuarantorAccount(Document):
    def validate(self):
        if not self.is_new():
            frappe.throw("Registry account identity is immutable.", frappe.PermissionError)

    def on_trash(self):
        frappe.throw("Registry account identity is immutable.", frappe.PermissionError)
