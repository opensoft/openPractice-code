frappe.ui.form.on("OpenPractice Billing Case", {
    refresh(frm) {
        if (frm.doc.docstatus !== 1 || frm.doc.claim_batch || !frm.doc.registry_binding_sha256 ||
            !frappe.user.has_role("OpenPractice Test Biller")) {
            return;
        }
        const route = "open_practice.open_practice.doctype.openpractice_billing_case.openpractice_billing_case";
        frm.add_custom_button(__("Review coverage"), async () => {
            const name = frm.doc.name;
            const {message} = await frappe.call({
                method: `${route}.review_registry_coverage`, args: {name}, freeze: true,
            });
            if (!message.changed) {
                frappe.msgprint(__("This case already uses the current coverage version."));
                return;
            }
            const prompt = message.roster_changed
                ? __("The approved synthetic roster has changed. Have you verified both the new roster and primary coverage for this service date? Reapprove both for this case?")
                : __("Have you verified primary coverage for this service date in the patient registry? Reapprove this case?");
            frappe.confirm(
                prompt,
                async () => {
                    await frappe.call({
                        method: `${route}.reapprove_registry_coverage`,
                        args: {name, reviewed_digest: message.digest, reviewed_roster: message.roster_digest},
                        freeze: true,
                    });
                    await frm.reload_doc();
                }
            );
        });
    },
});
