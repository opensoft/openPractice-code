import frappe
from frappe.model.document import Document


class RegistryPersonLinkReview(Document):
    pass


def on_doctype_update():
    frappe.db.add_index(
        "Registry Person Link Review",
        ["practice", "kind", "state", "party_a", "party_b"],
        "registry_link_review_state_pair",
    )
