import frappe
from frappe.model.document import Document


class RegistryDuplicateWork(Document):
    pass


def on_doctype_update():
    frappe.db.add_index(
        "Registry Duplicate Work",
        ["practice", "duplicate_patient", "staying_patient", "kind", "state"],
        "registry_duplicate_work_pair",
    )
