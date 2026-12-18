// Pure Desk form checks with a synthetic Frappe transport. No site or network needed.
const assert = require("node:assert/strict");
const {test} = require("node:test");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {runInNewContext} = require("node:vm");

const formScript = readFileSync(join(__dirname,
    "../../src/open_practice/open_practice/doctype/openpractice_billing_case/openpractice_billing_case.js"), "utf8");

function harness({doc = {}, biller = true, review = {}} = {}) {
    const state = {calls: [], reloads: 0};
    const form = {
        doc: {docstatus: 1, name: "SYNTHETIC-CASE", registry_binding_sha256: "binding", ...doc},
        add_custom_button(label, click) {
            assert.equal(label, "Review coverage");
            state.click = click;
        },
        async reload_doc() { state.reloads++; },
    };
    const frappe = {
        ui: {form: {on(doctype, handlers) {
            assert.equal(doctype, "OpenPractice Billing Case");
            handlers.refresh(form);
        }}},
        session: {user: "synthetic"},
        user: {has_role: role => biller && role === "OpenPractice Test Biller"},
        async call({method, args, freeze}) {
            assert.equal(freeze, true);
            state.calls.push([method.split(".").pop(), {...args}]);
            return {message: review};
        },
        msgprint: text => { state.notice = text; },
        confirm: (text, proceed) => { state.prompt = text; state.confirm = proceed; },
    };
    runInNewContext(formScript, {frappe, __: text => text});
    return state;
}

test("only submitted, unreleased, registry-linked cases show the biller review action", () => {
    for (const doc of [{docstatus: 0}, {docstatus: 2}, {claim_batch: "FROZEN"}, {registry_binding_sha256: null}]) {
        assert.equal(harness({doc}).click, undefined);
    }
    assert.equal(harness({biller: false}).click, undefined);
});

test("unchanged version and roster require no write", async () => {
    const state = harness({review: {changed: false}});
    await state.click();
    assert.match(state.notice, /already uses the current coverage/);
    assert.equal(state.confirm, undefined);
    assert.equal(state.calls.length, 1);
});

for (const replaced of [false, true]) {
    test(replaced ? "a new roster needs joint confirmation" : "coverage requires explicit confirmation", async () => {
        const review = {changed: true, digest: "version", roster_digest: "roster", roster_changed: replaced};
        const state = harness({review});
        await state.click();
        assert.equal(state.prompt.includes("new roster"), replaced);
        assert.deepEqual(state.calls, [["review_registry_coverage", {name: "SYNTHETIC-CASE"}]]);
        assert.equal(state.reloads, 0);
        await state.confirm();
        assert.deepEqual(state.calls[1], ["reapprove_registry_coverage", {
            name: "SYNTHETIC-CASE", reviewed_digest: "version", reviewed_roster: "roster",
        }]);
        assert.equal(state.reloads, 1);
    });
}

test("manual entries never offer a comparison with a signed chart", () => {
    const state = comparisonHarness({}, {manual: true});
    assert.equal(state.click, undefined);
    assert.deepEqual(state.calls, []);
});

function comparisonHarness(message, {evidence = true, biller = true, routeName = "CASE-1", manual = false} = {}) {
    const state = {calls: []};
    const doc = {name: "CASE-1", docstatus: 1, claim_batch: "BATCH-1", charge_source: manual ? "Manual" : "Chart"};
    const frm = {doc, add_custom_button(label, click) {
        assert.equal(label, "Compare diagnoses");
        state.click = click;
    }};
    const wrapper = {
        html(markup) { state.markup = markup; },
        empty() { state.markup = ""; },
    };
    const frappe = {
        session: {user: "synthetic"},
        user: {has_role: role => role === "OpenPractice Test Biller" ? biller :
            (role === "OpenPractice Billing Evidence" && evidence)},
        get_route: () => ["Form", "OpenPractice Billing Case", routeName],
        utils: {escape_html: text => text.replaceAll("<", "&lt;")},
        ui: {
            form: {on: (_, handlers) => handlers.refresh(frm)},
            Dialog: class {
                constructor(args) {
                    assert.equal(args.fields[0].fieldname, "comparison");
                    this.fields_dict = {comparison: {$wrapper: wrapper}};
                }
                show() { state.dialog = this; }
            },
        },
        msgprint: text => { state.notice = text; },
        async call({method, args, freeze}) {
            assert.equal(freeze, true);
            state.calls.push([method.split(".").pop(), {...args}]);
            return {message};
        },
    };
    runInNewContext(formScript, {frappe, __: text => text});
    return state;
}

test("the submission comparison requires both roles and only sends the case name", async () => {
    assert.equal(comparisonHarness(null, {evidence: false}).click, undefined);
    assert.equal(comparisonHarness(null, {biller: false}).click, undefined);
    const state = comparisonHarness({status: "changed", submitted: ["Z23"], current: ["I10"]});
    await state.click();
    assert.deepEqual(state.calls, [["compare_submitted_diagnoses", {name: "CASE-1"}]]);
    assert.match(state.markup, /As submitted on the 837P.*Z23.*Current chart diagnoses.*I10.*differ/s);
    state.dialog.onhide();
    assert.equal(state.markup, "");
});

test("unverified reads never show the historical diagnosis as current", async () => {
    for (const status of ["unavailable", "no_billable_facts"]) {
        const state = comparisonHarness({status, submitted: ["Z23"], current: []});
        await state.click();
        assert.equal(state.markup.match(/Z23/g).length, 1);
        assert.match(state.markup, /Current chart diagnoses.*Unavailable/s);
        assert.match(state.markup, status === "unavailable" ? /could not be verified/ : /no billable facts/);
    }
});

test("pending uploads and late responses never render a comparison", async () => {
    const waiting = comparisonHarness({status: "awaiting_upload"});
    await waiting.click();
    assert.match(waiting.notice, /upload reference/);
    assert.equal(waiting.dialog, undefined);
    const stale = comparisonHarness({status: "changed"}, {routeName: "CASE-2"});
    await stale.click();
    assert.equal(stale.dialog, undefined);
});

test("the comparison escapes values and reports unchanged codes", async () => {
    const state = comparisonHarness({status: "unchanged", submitted: ["<img>"], current: ["<img>"]});
    await state.click();
    assert.doesNotMatch(state.markup, /<img>/);
    assert.match(state.markup, /same diagnoses/);
});

function clinicalHarness(message, {manual = false, biller = true, evidence = true, stale = false, draft = false, signed = false, eligible = true} = {}) {
    const state = {calls: [], reloads: 0};
    const doc = {name: "CASE-1", docstatus: draft ? 0 : 1, claim_batch: "BATCH-1", clinical_review_sha256: signed ? null : "stamp",
        chart_revision: signed ? "revision" : null, __onload: {signed_claim_review: signed && eligible},
        charge_source: manual ? "Manual" : "Chart"};
    const frm = {
        doc,
        add_custom_button(label, click) {
            if (label === "Review clinical change") state.open = click;
        },
        async reload_doc() { state.reloads++; },
    };
    state.route = stale ? "CASE-2" : doc.name;
    const frappe = {
        session: {user: "synthetic"},
        user: {has_role: role => role === "OpenPractice Test Biller" ? biller : evidence},
        get_route: () => ["Form", "OpenPractice Billing Case", state.route],
        ui: {form: {on: (_, handlers) => handlers.refresh(frm)}, Dialog: class {
            constructor(config) { state.dialog = config; }
            show() { state.visible = true; }
            hide() { state.visible = false; }
        }},
        async call({method, args, freeze}) {
            assert.equal(freeze, true);
            assert.match(method, /\.review_clinical_change$/);
            state.calls.push({...args});
            return {message: args.work_id ? {status: "recorded"} : message};
        },
        msgprint: text => { state.notice = text; },
    };
    state.changeRevision = () => { doc.chart_revision = "different"; };
    runInNewContext(formScript, {frappe, __: text => text});
    return state;
}

test("signed chart correction permits only an explicit request on the same revision", async () => {
    const message = {kind: "correction", reason: "corrected", id: "work", actions: ["correct"]};
    for (const options of [{manual: true}, {evidence: false}, {draft: true}, {eligible: false}]) {
        assert.equal(clinicalHarness(message, {signed: true, ...options}).open, undefined);
    }
    const state = clinicalHarness(message, {signed: true});
    await state.open();
    await state.dialog.primary_action({action: "void"});
    assert.equal(state.calls.length, 1);
    state.changeRevision();
    await state.dialog.primary_action({action: "correct"});
    assert.equal(state.calls.length, 1);
    const fresh = clinicalHarness(message, {signed: true});
    await fresh.open();
    await fresh.dialog.primary_action({action: "correct"});
    assert.deepEqual(fresh.calls, [{name: "CASE-1"}, {name: "CASE-1", work_id: "work", action: "correct"}]);
    assert.equal(fresh.reloads, 1);
});

test("review requires a chart, both billing roles and the current case", async () => {
    for (const options of [{manual: true}, {biller: false}, {evidence: false}]) {
        assert.equal(clinicalHarness({}, options).open, undefined);
    }
    const draft = clinicalHarness({kind: "hold"}, {draft: true});
    await draft.open();
    assert.match(draft.notice, /on hold/);
    const state = clinicalHarness({kind: "hold"}, {stale: true});
    await state.open();
    assert.equal(state.notice, undefined);
    assert.equal(state.dialog, undefined);
});

test("a held charge and a prior decision have no outbound action or untrusted text", async () => {
    for (const [message, expected] of [[{kind: "hold", reason: "<cause>"}, /on hold/],
        [{kind: "review", decision: "void"}, /void was requested/], [{status: "none"}, /No clinical change/]]) {
        const state = clinicalHarness(message);
        await state.open();
        assert.match(state.notice, expected);
        assert.doesNotMatch(state.notice, /<cause>/);
        assert.equal(state.dialog, undefined);
        assert.deepEqual(state.calls, [{name: "CASE-1"}]);
    }
});

test("only the current work item and an offered request may be returned", async () => {
    const state = clinicalHarness({kind: "correction", reason: "corrected", id: "work", actions: ["correct"]});
    await state.open();
    assert.match(state.dialog.fields[0].options, /sends nothing/);
    assert.equal(state.dialog.fields[1].options.length, 2);
    await state.dialog.primary_action({action: "void"});
    state.route = "CASE-2";
    await state.dialog.primary_action({action: "correct"});
    assert.equal(state.calls.length, 1);
    assert.equal(state.reloads, 0);
});

test("withdrawal permits a staff request without sending a claim", async () => {
    const state = clinicalHarness({kind: "review", id: "work", actions: ["correct", "void"]});
    await state.open();
    assert.equal(state.dialog.fields[1].options.length, 3);
    await state.dialog.primary_action({action: "void"});
    assert.deepEqual(state.calls, [{name: "CASE-1"}, {name: "CASE-1", work_id: "work", action: "void"}]);
    assert.equal(state.visible, false);
    assert.equal(state.reloads, 1);
});

const batchScript = readFileSync(join(__dirname,
    "../../src/open_practice/open_practice/doctype/openpractice_claim_batch/openpractice_claim_batch.js"), "utf8");

function claimHarness(rows, overrides = {}) {
    const state = {calls: [], nodes: [], route: "BATCH-1", roles: true};
    const doc = {name: "BATCH-1", docstatus: 1, file_sha256: "abc", upload_file_sha256: "abc",
        frozen_billing: JSON.stringify({clinical_review_sha256: "binding"}), phi_snapshot_ref: "pointer",
        portal_reference: "transmission", ...overrides};
    const frm = {
        doc, is_dirty: () => state.dirty || false, set_df_property() {},
        add_custom_button(label, click) {
            if (label === "Claim follow-up") state.open = click;
            if (label === "277CA claim results") state.results = click;
        },
    };
    const wrapper = {0: {appendChild() {}}, empty() { state.nodes = []; }};
    const frappe = {
        session: {user: "staff"},
        user: {has_role: role => role === overrides.omit ? false : state.roles},
        get_route: () => ["Form", "OpenPractice Claim Batch", state.route],
        set_route: (...path) => { state.path = path; },
        msgprint: text => { state.notice = text; },
        ui: {form: {on: (_, handlers) => handlers.refresh(frm)}, Dialog: class {
            constructor() { this.fields_dict = {requests: {$wrapper: wrapper}}; }
            show() { state.visible = true; }
            hide() { state.visible = false; this.onhide(); }
        }},
        async call({method, args, freeze}) {
            assert.match(method, overrides.claim_ack ? /\.claim_results$/ : /\.claim_follow_ups$/);
            assert.equal(freeze, true);
            state.calls.push({...args});
            if (state.afterCall) state.afterCall();
            return {message: rows};
        },
    };
    const document = {createElement(tag) {
        const node = {tag, appendChild() {}, set innerHTML(_) { throw new Error("unsafe markup"); }};
        state.nodes.push(node);
        return node;
    }};
    runInNewContext(batchScript, {document, frappe, __: text => text});
    return state;
}

test("exchange batch opens the recorded request for the affected case", async () => {
    const row = {case: "CASE-2", action: "correct", reason: "corrected", submitted: ["Z23"], requested_at: "UTC"};
    const state = claimHarness([row], {frozen_billing: JSON.stringify({exchange_review_sha256: "binding"})});
    await state.open();
    assert.deepEqual(state.calls, [{name: "BATCH-1"}]);
    assert.match(state.nodes.map(n => n.textContent).join(" "), /Correction requested.*Z23.*CASE-2/);
    state.nodes.find(n => n.tag === "button").onclick();
    assert.deepEqual(state.path, ["Form", "OpenPractice Billing Case", "CASE-2"]);
});

test("claim queue requires a saved tracked upload and both roles", () => {
    for (const change of [{docstatus: 0}, {portal_reference: null}, {upload_file_sha256: "other"},
        {omit: "OpenPractice Test Biller"}, {omit: "OpenPractice Billing Evidence"},
        {frozen_billing: "{}"}, {frozen_billing: "malformed"}]) {
        assert.equal(claimHarness([], change).open, undefined);
    }
});

test("claim queue reads only the active batch and links each item to the right case", async () => {
    const state = claimHarness([
        {case: "CASE-1", action: "correct", submitted: ["<unsafe>"], reason: "corrected", requested_at: "UTC"},
        {case: "CASE-2", action: "void", submitted: ["Z23"], reason: "<cause>", requested_at: "UTC"},
    ]);
    await state.open();
    assert.deepEqual(state.calls, [{name: "BATCH-1"}]);
    const text = state.nodes.map(n => n.textContent).join(" ");
    assert.match(text, /Correction requested.*as submitted.*<unsafe>.*Void requested.*Z23/);
    assert.doesNotMatch(text, /<cause>/);
    state.nodes.filter(n => n.tag === "button")[1].onclick();
    assert.deepEqual(state.path, ["Form", "OpenPractice Billing Case", "CASE-2"]);
    assert.equal(state.nodes.length, 0);
});

test("late queue responses and late case clicks cannot cross submissions", async () => {
    for (const change of [{dirty: true}, {route: "BATCH-2"}, {roles: false}]) {
        const state = claimHarness([{case: "CASE-1", action: "correct", submitted: ["Z23"]}]);
        state.afterCall = () => Object.assign(state, change);
        await state.open();
        assert.equal(state.visible, undefined);
    }
    const current = claimHarness([{case: "CASE-1", action: "void", submitted: ["Z23"]}]);
    await current.open();
    current.route = "BATCH-2";
    current.nodes.find(n => n.tag === "button").onclick();
    assert.equal(current.path, undefined);
    assert.equal(current.nodes.length, 0);
});

test("empty follow-up queue makes no transmission or status update", async () => {
    const state = claimHarness([]);
    await state.open();
    assert.match(state.notice, /no follow-up/);
    assert.equal(state.calls.length, 1);
    assert.equal(state.visible, undefined);
});

const acknowledged = {file_ack: "Accepted", claim_ack: "Rejected", frozen_billing: "{}"};

test("277CA read requires both roles and saved evidence, independently of chart access", () => {
    for (const change of [{docstatus: 0}, {file_ack: "Rejected"}, {claim_ack: "Not generated"},
        {omit: "OpenPractice Test Biller"}, {omit: "OpenPractice Billing Evidence"},
        {claim_ack: "Pending"}, {portal_reference: null}, {upload_file_sha256: "other"}]) {
        assert.equal(claimHarness({}, {...acknowledged, ...change}).results, undefined);
    }
});

test("277CA shows separate counts and links from a mixed batch with no write or unsafe markup", async () => {
    const state = claimHarness({scope: "claim", claims: [
        {status: "Accepted", case: "A", payer_control: "000017X"},
        {status: "Rejected", case: "B", payer_control: "wrong"},
        {status: "Accepted", case: "C", payer_control: null},
        {status: "Accepted", case: "D", payer_control: "<sample>"},
    ]}, {...acknowledged, file_ack: "Accepted with errors"});
    await state.results();
    assert.deepEqual(state.calls, [{name: "BATCH-1"}]);
    const text = state.nodes.map(n => n.textContent).join(" ");
    assert.match(text, /Accepted 3 · Rejected 1.*000017X.*case A.*Rejected.*case B.*Unavailable.*<sample>/);
    assert.doesNotMatch(text, /wrong/);
    state.nodes.filter(n => n.tag === "button")[1].onclick();
    assert.deepEqual(state.path, ["Form", "OpenPractice Billing Case", "B"]);
    assert.equal(state.nodes.length, 0);
});

test("277CA reports whole transaction or provider rejection without individual case links", async () => {
    for (const scope of ["provider", "transaction"]) {
        const state = claimHarness({scope, claims: []}, acknowledged);
        await state.results();
        assert.match(state.nodes[0].textContent, new RegExp(scope + ".*no individual"));
        assert.equal(state.nodes.filter(n => n.tag === "button").length, 0);
    }
});

test("277CA response stays hidden when the caller loses the batch during the read", async () => {
    for (const change of [{dirty: true}, {route: "BATCH-2"}, {roles: false}]) {
        const state = claimHarness({scope: "claim", claims: [{case: "A", status: "Accepted"}]}, acknowledged);
        state.afterCall = () => Object.assign(state, change);
        await state.results();
        assert.equal(state.visible, undefined);
        assert.equal(state.nodes.length, 0);
    }
});
