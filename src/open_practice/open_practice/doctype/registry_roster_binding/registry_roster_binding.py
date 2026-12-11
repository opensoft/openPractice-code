import frappe
from frappe.model.document import Document

from open_practice.registry.transport import ApiFault, opaque_id


class RegistryRosterBinding(Document):
    def validate(self):
        # A binding owns its grants. Changing kind would transfer those grants.
        previous = self.get_doc_before_save()
        if previous and previous.actor_kind != self.actor_kind:
            frappe.throw("Create a new roster entry for a different actor kind.")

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
        elif self.actor_kind in ("agent", "integration"):
            if party not in (None, ""):
                frappe.throw("An agent or integration cannot reference a party.")
            self.party_id = None
        else:
            frappe.throw("Unknown roster actor kind.")
