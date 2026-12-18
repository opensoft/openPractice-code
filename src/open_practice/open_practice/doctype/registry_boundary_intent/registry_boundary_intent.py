import frappe
from frappe.model.document import Document


class RegistryBoundaryIntent(Document):
    def validate(self):
        if not self.is_new():
            frappe.throw("Registry boundary intents are append-only.", frappe.PermissionError)

    def on_trash(self):
        frappe.throw("Registry boundary intents are append-only.", frappe.PermissionError)
