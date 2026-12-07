import frappe
from frappe.model.document import Document


class OpenPracticeClaimAcknowledgment(Document):
    def validate(self):
        if not self.is_new():
            frappe.throw("A recorded acknowledgment is immutable.")

    def on_trash(self):
        frappe.throw("The acknowledgment is retained with the released submission.")
