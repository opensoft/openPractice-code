import frappe
from frappe.model.document import Document


class OpenPracticeDeskAppointment(Document):
    pass


def on_doctype_update():
    frappe.db.add_index(
        "OpenPractice Desk Appointment",
        ["registry_office", "registry_patient", "day", "slot"],
        "desk_appointment_scoped_minute",
    )
    frappe.db.add_index(
        "OpenPractice Desk Appointment",
        ["patient", "day", "slot"],
        "desk_appointment_legacy_minute",
    )


def legacy_permissions_query(user=None):
    return "COALESCE(`tabOpenPractice Desk Appointment`.`registry_practice`, '') = ''"


def legacy_has_permission(doc, user=None, permission_type=None):
    if doc.registry_practice:
        return False
