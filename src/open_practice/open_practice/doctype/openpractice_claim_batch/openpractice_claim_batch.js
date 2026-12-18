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
            if (canReviewResults(frm.doc)) {
                frm.set_df_property("claim_ack", "description",
                    __("Any rejection marks the batch Rejected. Open 277CA claim results for the breakdown."));
                frm.add_custom_button(__("277CA claim results"), () => reviewBatch(frm, route, true));
            }
            if (canReviewClaimRequests(frm.doc)) {
                frm.add_custom_button(__("Claim follow-up"), () => reviewBatch(frm, route, false));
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

function canReviewBatch(doc) {
    return doc.docstatus === 1 && doc.phi_snapshot_ref && doc.portal_reference &&
        doc.file_sha256 && doc.upload_file_sha256 === doc.file_sha256 &&
        frappe.user.has_role("OpenPractice Test Biller") && frappe.user.has_role("OpenPractice Billing Evidence");
}

function canReviewResults(doc) {
    return canReviewBatch(doc) && ["Accepted", "Accepted with errors"].includes(doc.file_ack) &&
        ["Accepted", "Rejected"].includes(doc.claim_ack);
}

function canReviewClaimRequests(doc) {
    if (!canReviewBatch(doc)) return false;
    try {
        const frozen = JSON.parse(doc.frozen_billing);
        return Boolean(frozen.clinical_review_sha256 || frozen.exchange_review_sha256);
    } catch {
        return false;
    }
}

function claimText(root, tag, label, classes) {
    const el = document.createElement(tag);
    el.className = classes;
    el.textContent = label;
    root.appendChild(el);
    return el;
}

function showClaimResults(root, result, openCase) {
    if (result.scope !== "claim") {
        const reason = result.scope === "provider" ? __("Novitas rejected the billing provider.") :
            __("Novitas rejected the transaction.");
        claimText(root, "p", reason + " " + __("The 277CA contains no individual claim results."), "mb-2");
        return;
    }
    const rows = result.claims;
    const rejected = rows.filter(row => row.status === "Rejected").length;
    claimText(root, "strong", __("Accepted") + " " + (rows.length - rejected) +
        " · " + __("Rejected") + " " + rejected, "d-block");
    claimText(root, "p", __("Acceptance confirms receipt for processing only. Payment is unconfirmed."), "text-muted");
    for (const row of rows) {
        const item = claimText(root, "section", "", "border-top py-3");
        if (row.status === "Rejected") {
            claimText(item, "strong", __("Rejected"), "d-block text-danger mb-2");
        } else {
            claimText(item, "strong", __("Accepted"), "d-block text-success");
            claimText(item, "p", __("Payer claim number") + " · " +
                (row.payer_control || __("Unavailable")), "text-break mb-2");
        }
        openCase(item, row.case);
    }
}

function showClaimRequests(root, rows, openCase) {
    claimText(root, "p", __("Review only. Opening a case sends nothing to the payer."), "text-muted");
    for (const row of rows) {
        const item = claimText(root, "section", "", "border-top py-3");
        const title = row.action === "void" ? __("Void requested") : __("Correction requested");
        claimText(item, "strong", title, "d-block");
        const reason = row.reason === "corrected" ? __("Corrected by the EHR") :
            row.reason === "entered_in_error" ? __("Entered in error") : __("Withdrawn by the EHR");
        claimText(item, "p", reason + " · " + row.requested_at, "text-muted small mb-1");
        claimText(item, "p", __("ICD-10-CM as submitted") + " · " + row.submitted.join(", "), "mb-2");
        openCase(item, row.case);
    }
}

async function reviewBatch(frm, route, results) {
    const {name, portal_reference, file_sha256, phi_snapshot_ref} = frm.doc;
    const user = frappe.session.user;
    const active = () => {
        const [view, doctype, current] = frappe.get_route();
        return view === "Form" && doctype === "OpenPractice Claim Batch" && current === name &&
            frm.doc.name === name && frm.doc.portal_reference === portal_reference &&
            frm.doc.file_sha256 === file_sha256 && frm.doc.phi_snapshot_ref === phi_snapshot_ref &&
            user === frappe.session.user && !frm.is_dirty() &&
            (results ? canReviewResults(frm.doc) : canReviewClaimRequests(frm.doc));
    };
    if (!active()) return;
    const {message} = await frappe.call({
        method: route + (results ? ".claim_results" : ".claim_follow_ups"), args: {name}, freeze: true,
    });
    if (!active()) return;
    if (!results && !message.length) {
        frappe.msgprint(__("You have no follow-up requests in this batch."));
        return;
    }
    const dialog = new frappe.ui.Dialog({
        title: results ? __("277CA claim results") : __("Claim follow-up"),
        fields: [{fieldtype: "HTML", fieldname: "requests"}],
    });
    const wrapper = dialog.fields_dict.requests.$wrapper;
    const openCase = (item, id) => {
        const button = claimText(item, "button", __("Open billing case") + " " + id, "btn btn-default btn-sm");
        button.type = "button";
        button.onclick = () => {
            dialog.hide();
            if (active()) frappe.set_route("Form", "OpenPractice Billing Case", id);
        };
    };
    if (results) showClaimResults(wrapper[0], message, openCase);
    else showClaimRequests(wrapper[0], message, openCase);
    dialog.onhide = () => wrapper.empty();
    dialog.show();
}
