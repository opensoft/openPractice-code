import frappe
from frappe.model.document import Document


class RegistrySubscriberVerification(Document):
    def validate(self):
        if not self.is_new():
            frappe.throw("Subscriber verification is append-only.", frappe.PermissionError)

    def on_trash(self):
        frappe.throw("Subscriber verification is append-only.", frappe.PermissionError)
