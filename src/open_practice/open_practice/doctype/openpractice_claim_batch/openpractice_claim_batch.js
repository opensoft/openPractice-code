frappe.ui.form.on("OpenPractice Claim Batch", {
    setup(frm) {
        frm.set_query("billing_case", "billing_cases", () => ({
            filters: { docstatus: 1 }
        }));
    },
    refresh(frm) {
        const canRecordEvidence = frappe.session.user === "Administrator" ||
            frappe.user.has_role("OpenPractice Billing Evidence");
        frm.set_df_property("portal_reference", "read_only", !canRecordEvidence);
        if (frm.doc.docstatus !== 1 || !frm.doc.phi_snapshot_ref || !canRecordEvidence) {
            return;
        }
        const route = "open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch";
        frm.add_custom_button(__("Download test 837P"), () => {
            open_url_post(`/api/method/${route}.download_837p`, {name: frm.doc.name});
        });
        if (frm.doc.portal_reference && !frm.is_dirty()) {
            frm.add_custom_button(__("Import Novitas acknowledgment"), () => {
                const picker = document.createElement("input");
                picker.type = "file";
                picker.addEventListener("change", () => {
                    const file = picker.files[0];
                    if (!file) {
                        return;
                    }
                    if (file.size > 1024 * 1024) {
                        frappe.msgprint(__("The X12 report is too large."));
                        return;
                    }
                    const reader = new FileReader();
                    reader.onerror = () => frappe.msgprint(__("The X12 report could not be read."));
                    reader.onload = () => frappe.call({
                        method: `${route}.record_novitas_acknowledgment`,
                        args: {name: frm.doc.name, report_base64: reader.result.split(",", 2)[1]},
                        freeze: true
                    }).then(() => frm.reload_doc());
                    reader.readAsDataURL(file);
                }, {once: true});
                picker.click();
            });
        }
    }
});
