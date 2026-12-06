import frappe
from frappe.model.document import Document


class RegistryCommunicationVersion(Document):
    def validate(self):
        if not self.is_new():
            raise frappe.PermissionError("Registry communication versions are append-only.")

    def on_trash(self):
        raise frappe.PermissionError("Registry communication versions are append-only.")
