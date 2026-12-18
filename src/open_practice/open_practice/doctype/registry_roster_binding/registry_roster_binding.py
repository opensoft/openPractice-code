import frappe
from frappe.model.document import Document

from open_practice.registry.transport import ApiFault, opaque_id


class RegistryRosterBinding(Document):
    def validate(self):
        # A binding owns its grants. Changing kind would transfer those grants.
        previous = self.get_doc_before_save()
        if previous and previous.actor_kind != self.actor_kind:
            frappe.throw("Create a new roster entry for a different actor kind.")

        if self.get("is_clinician") and (
            self.actor_kind != "human" or (self.user or "").casefold() in {"", "guest", "administrator"}
        ):
            frappe.throw("Only a named human roster entry can be a rendering clinician.")
        party = self.get("party_id")
        if self.actor_kind == "human":
            try:
                opaque_id(party)
            except ApiFault:
                frappe.throw("A human roster entry requires one party ID.")
            if not self.practice or frappe.db.get_value(
                "Registry Party", {"name": party, "practice": self.practice, "kind": "person"}, "name", for_update=True,
            ) != party:
                # MariaDB can match a different spelling than Python's own-record checks.
                frappe.throw("Select a person in this practice.")
            # Even an unbooked ID may already be selected in an open browser.
            if previous and (
                previous.practice != self.practice or previous.party_id != self.party_id
            ):
                frappe.throw("Create a new roster entry for a different practice or person.")
        elif self.actor_kind in ("agent", "integration"):
            if party not in (None, ""):
                frappe.throw("An agent or integration cannot reference a party.")
            self.party_id = None
        else:
            frappe.throw("Unknown roster actor kind.")
