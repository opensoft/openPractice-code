frappe.ui.form.on("OpenPractice Billing Case", {
    refresh(frm) {
        if (![0, 1].includes(frm.doc.docstatus) || !frappe.user.has_role("OpenPractice Test Biller")) {
            return;
        }
        const uploadedChart = frm.doc.docstatus === 1 && frm.doc.claim_batch && frm.doc.chart_revision &&
            frm.doc.__onload?.signed_claim_review === true;
        if ((frm.doc.clinical_review_sha256 || uploadedChart) && frm.doc.charge_source !== "Manual" &&
                frappe.user.has_role("OpenPractice Billing Evidence")) {
            frm.add_custom_button(__("Review clinical change"), () => reviewClinicalChange(frm));
        }
        if (frm.doc.docstatus !== 1) return;
        if (frm.doc.claim_batch) {
            if (frm.doc.charge_source !== "Manual" &&
                    (frappe.session.user === "Administrator" || frappe.user.has_role("OpenPractice Billing Evidence"))) {
                frm.add_custom_button(__("Compare diagnoses"), () => compareSubmittedDiagnoses(frm));
            }
            return;
        }
        if (!frm.doc.registry_binding_sha256) {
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

async function compareSubmittedDiagnoses(frm) {
    const {name, claim_batch} = frm.doc;
    const {message} = await frappe.call({
        method: "open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch.compare_submitted_diagnoses",
        args: {name},
        freeze: true,
    });
    const [view, doctype, current] = frappe.get_route();
    if (view !== "Form" || doctype !== "OpenPractice Billing Case" || current !== name ||
            frm.doc.name !== name || frm.doc.claim_batch !== claim_batch) {
        return;
    }
    if (message.status === "awaiting_upload") {
        frappe.msgprint(__("Record the upload reference before comparing submitted diagnoses."));
        return;
    }
    const notes = {
        changed: __("The signed chart and the submitted claim differ. Review the change before taking action."),
        unchanged: __("The signed chart and the submitted claim show the same diagnoses."),
        no_billable_facts: __("The chart returned no billable facts."),
        unavailable: __("A signed chart response could not be verified. Try again later."),
    };
    const dialog = new frappe.ui.Dialog({
        title: __("Compare diagnoses"),
        fields: [{fieldtype: "HTML", fieldname: "comparison"}],
    });
    const wrapper = dialog.fields_dict.comparison.$wrapper;
    const codes = list => list.map(code => `<li>${frappe.utils.escape_html(code)}</li>`).join("");
    const chart = message.current.length
        ? `<ol class="pl-3 mb-0">${codes(message.current)}</ol>`
        : `<span class="text-muted">${__("Unavailable")}</span>`;
    wrapper.html(`
        <p class="text-muted">${__("ICD-10-CM codes in diagnosis order")}</p>
        <div class="row">
            <div class="col-sm-6 mb-3">
                <strong>${__("As submitted on the 837P")}</strong>
                <ol class="pl-3 mb-0">${codes(message.submitted)}</ol>
            </div>
            <div class="col-sm-6 mb-3">
                <strong>${__("Current chart diagnoses")}</strong>
                ${chart}
            </div>
        </div>
        <p>${notes[message.status] || notes.unavailable}</p>
        <small class="text-muted">${__("This comparison leaves the submitted claim unchanged.")}</small>
    `);
    dialog.onhide = () => wrapper.empty();
    dialog.show();
}

// These are requests for follow-up. Only the claim workflow can send a replacement or void.
async function reviewClinicalChange(frm) {
    const {name, claim_batch, clinical_review_sha256, chart_revision} = frm.doc;
    const user = frappe.session.user;
    const active = () => {
        const [view, doctype, current] = frappe.get_route();
        return view === "Form" && doctype === "OpenPractice Billing Case" && current === name &&
            frm.doc.name === name && frm.doc.claim_batch === claim_batch &&
            frm.doc.clinical_review_sha256 === clinical_review_sha256 && frm.doc.chart_revision === chart_revision &&
            user === frappe.session.user && !frm.is_dirty?.();
    };
    const method = "open_practice.open_practice.doctype.openpractice_billing_case.openpractice_billing_case.review_clinical_change";
    const {message} = await frappe.call({method, args: {name}, freeze: true});
    if (!active()) return;
    if (message.status === "none") {
        frappe.msgprint(__("No clinical change is assigned to you for this case."));
        return;
    }
    const reason = message.reason === "corrected" ? __("The EHR corrected a fact on this claim.") :
        message.reason === "entered_in_error" ? __("The EHR marked a fact as entered in error.") :
        __("A fact on this claim was withdrawn by the EHR.");
    if (message.kind === "hold") {
        frappe.msgprint(reason + " " + __("This case is on hold. Do not upload the claim."));
        return;
    }
    if (message.decision) {
        frappe.msgprint(reason + " " + (message.decision === "void" ?
            __("A void was requested.") : __("A correction was requested.")) + " " + __("Open Claim follow-up on the claim batch to review it."));
        return;
    }
    const options = [{label: __("Request correction"), value: "correct"}, {label: __("Request void"), value: "void"}]
        .filter(option => message.actions.includes(option.value));
    if (!options.length) return;
    const dialog = new frappe.ui.Dialog({
        title: __("Review clinical change"),
        fields: [
            {fieldtype: "HTML", options: reason + " " + __("This request leaves the submitted file unchanged and sends nothing.")},
            {fieldtype: "Select", fieldname: "action", label: __("Follow-up"), reqd: 1,
                options: [{label: "", value: ""}, ...options]},
        ],
        primary_action_label: __("Record request"),
        async primary_action({action}) {
            if (!active() || !options.some(option => option.value === action)) return;
            const {message: result} = await frappe.call({
                method, args: {name, work_id: message.id, action}, freeze: true,
            });
            dialog.hide();
            if (active() && result.status === "recorded") {
                frappe.msgprint(__("Follow-up request recorded. Open Claim follow-up on the claim batch to review it."));
                await frm.reload_doc();
            }
        },
    });
    dialog.show();
}
