import frappe
from frappe.model.document import Document


class RegistryPatientRole(Document):
    def validate(self):
        old = self.get_doc_before_save()
        fields = ("active", "deactivated_on", "deactivation_reason", "reactivated_on")
        if old:
            if old.get("self_account_ref") != self.get("self_account_ref"):
                frappe.throw("The self guarantor account number is immutable.", frappe.PermissionError)
            changed = any(self.get(field) != old.get(field) for field in fields)
        else:
            changed = not self.active or any(self.get(field) for field in fields[1:])
        if changed:
            frappe.throw("Patient lifecycle changes require a registry command.")
