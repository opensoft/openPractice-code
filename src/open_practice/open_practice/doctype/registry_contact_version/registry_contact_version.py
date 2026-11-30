import frappe
from frappe.model.document import Document


class RegistryContactVersion(Document):
    def validate(self):
        if not self.is_new():
            raise frappe.PermissionError("Registry contact versions are append-only.")

    def on_trash(self):
        raise frappe.PermissionError("Registry contact versions are append-only.")
