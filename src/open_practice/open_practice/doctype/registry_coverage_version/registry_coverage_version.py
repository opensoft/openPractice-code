import frappe
from frappe.model.document import Document


class RegistryCoverageVersion(Document):
    def validate(self):
        if not self.is_new():
            raise frappe.PermissionError("Coverage evidence is append-only.")

    def on_trash(self):
        raise frappe.PermissionError("Coverage evidence is append-only.")
