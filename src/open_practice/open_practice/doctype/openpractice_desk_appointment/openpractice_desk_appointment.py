from frappe.model.document import Document


class OpenPracticeDeskAppointment(Document):
    pass


def legacy_permissions_query(user=None):
    return "COALESCE(`tabOpenPractice Desk Appointment`.`registry_practice`, '') = ''"


def legacy_has_permission(doc, user=None, permission_type=None):
    if doc.registry_practice:
        return False
