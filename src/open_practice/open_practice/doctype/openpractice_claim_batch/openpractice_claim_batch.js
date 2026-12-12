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
            if (canReviewClaimRequests(frm.doc)) {
                frm.add_custom_button(__("Claim follow-up"), () => showClaimRequests(frm, route));
            }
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

function canReviewClaimRequests(doc) {
    if (!doc.file_sha256 || doc.upload_file_sha256 !== doc.file_sha256 ||
            !frappe.user.has_role("OpenPractice Test Biller") ||
            !frappe.user.has_role("OpenPractice Billing Evidence")) return false;
    try {
        return Boolean(JSON.parse(doc.frozen_billing).clinical_review_sha256);
    } catch {
        return false;
    }
}

async function showClaimRequests(frm, route) {
    const {name, portal_reference, file_sha256} = frm.doc;
    const active = () => {
        const [view, doctype, current] = frappe.get_route();
        return view === "Form" && doctype === "OpenPractice Claim Batch" && current === name &&
            frm.doc.name === name && frm.doc.portal_reference === portal_reference &&
            frm.doc.file_sha256 === file_sha256 && !frm.is_dirty() && canReviewClaimRequests(frm.doc);
    };
    if (!active()) return;
    const {message: rows} = await frappe.call({
        method: route + ".claim_follow_ups", args: {name}, freeze: true,
    });
    if (!active()) return;
    if (!rows.length) {
        frappe.msgprint(__("You have no follow-up requests in this batch."));
        return;
    }
    const dialog = new frappe.ui.Dialog({
        title: __("Claim follow-up"),
        fields: [{fieldtype: "HTML", fieldname: "requests"}],
    });
    const wrapper = dialog.fields_dict.requests.$wrapper;
    const add = (root, tag, label, classes) => {
        const el = document.createElement(tag);
        el.className = classes;
        el.textContent = label;
        root.appendChild(el);
        return el;
    };
    add(wrapper[0], "p", __("Review only. Opening a case sends nothing to the payer."), "text-muted");
    for (const row of rows) {
        const item = add(wrapper[0], "section", "", "border-top py-3");
        const title = row.action === "void" ? __("Void requested") : __("Correction requested");
        add(item, "strong", title, "d-block");
        const reason = row.reason === "corrected" ? __("Corrected by the EHR") :
            row.reason === "entered_in_error" ? __("Entered in error") : __("Withdrawn by the EHR");
        add(item, "p", reason + " · " + row.requested_at, "text-muted small mb-1");
        add(item, "p", __("ICD-10-CM as submitted") + " · " + row.submitted.join(", "), "mb-2");
        const button = add(item, "button", __("Open billing case") + " " + row.case, "btn btn-default btn-sm");
        button.type = "button";
        button.onclick = () => {
            dialog.hide();
            if (active()) frappe.set_route("Form", "OpenPractice Billing Case", row.case);
        };
    }
    dialog.onhide = () => wrapper.empty();
    dialog.show();
}
