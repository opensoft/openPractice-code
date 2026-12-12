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
    assert.match(state.markup, /As submitted on the 837P.*Z23.*Current mock openChart.*I10.*differ/s);
    state.dialog.onhide();
    assert.equal(state.markup, "");
});

test("unverified reads never show the historical diagnosis as current", async () => {
    for (const status of ["unavailable", "no_billable_facts"]) {
        const state = comparisonHarness({status, submitted: ["Z23"], current: []});
        await state.click();
        assert.equal(state.markup.match(/Z23/g).length, 1);
        assert.match(state.markup, /Current mock openChart.*Unavailable/s);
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
