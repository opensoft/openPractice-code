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
