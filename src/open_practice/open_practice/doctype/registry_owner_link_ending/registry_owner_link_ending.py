import frappe
from frappe.model.document import Document


class RegistryOwnerLinkEnding(Document):
    def validate(self):
        if not self.is_new():
            raise frappe.PermissionError("Registry owner evidence is append-only.")

    def on_trash(self):
        raise frappe.PermissionError("Registry owner evidence is append-only.")
