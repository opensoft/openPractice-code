// Disposable browser only. Never serialize cookies, codes, passwords or redirect URLs.
const { chromium } = require("playwright-core");
const fs = require("node:fs");
const path = require("node:path");
const { X509Certificate, createHash } = require("node:crypto");
const assert = require("node:assert/strict");
const users = JSON.parse(fs.readFileSync(path.join(__dirname, "users.json")));
const cert = new X509Certificate(fs.readFileSync(path.join(__dirname, "cert.pem")));
const pin = createHash("sha256")
  .update(cert.publicKey.export({ type: "spki", format: "der" }))
  .digest("base64");
const app = "https://practice.test:8000",
  settings = app + "/connected-logins";
const partner = "https://hospital.test:8100";
const pages = [];
let browser,
  step = "start";
function stage(name) {
  step = name;
  console.log(name);
}
async function fresh() {
  const context = await browser.newContext();
  const p = await context.newPage();
  p.setDefaultTimeout(26000);
  pages.push(p);
  p.on("response", (r) => {
    if (r.status() >= 400 && r.request().isNavigationRequest()) {
      const u = new URL(r.url());
      console.log("HTTP", r.status(), u.host, u.pathname.split("/").pop().slice(0, 48));
    }
  });
  return p;
}
const button = (p, name) => p.getByRole("button", { name, exact: true });
const click = (p, name) => button(p, name).click();
const link = (p, name) => p.getByRole("link", { name, exact: true }).click();
const see = (p, value) => p.getByText(value, { exact: false }).first().waitFor();
async function credentials(p, realm, who) {
  await p.locator("#password").waitFor();
  assert.equal(new URL(p.url()).origin, "https://" + realm + ".test:8443");
  const user = p.locator("#username");
  if ((await user.count()) && (await user.isEditable())) await user.fill(who);
  await p.locator("#password").fill(users[realm + "_" + who]);
  await p.locator("#kc-login").click();
}
async function home(who) {
  const p = await fresh();
  await p.goto(settings);
  await click(p, "Sign in at home");
  await credentials(p, "home", who);
  await p.waitForURL(app + "/home");
  await see(p, "My Practice");
  return p;
}
async function review(p, who, external = who) {
  await p.goto(settings);
  await click(p, "Connect hospital");
  await credentials(p, "home", who);
  await credentials(p, "partner", external);
  await button(p, "Confirm connection").waitFor();
  await see(p, who + "@home.example.org");
}
const readline = require("node:readline");
const input = readline.createInterface({ input: process.stdin });
async function control(action) {
  const reply = new Promise((resolve) => input.once("line", resolve));
  console.log("FIXTURE " + action);
  assert.equal(await reply, "done");
}
async function pass(id) {
  stage("PASS ID-" + id);
}
async function opened(p, site) {
  await p.goto(app + "/home?practice=" + site);
  await click(p, "Open openChart");
  await p.waitForURL("https://" + site + ".test:8000/clinician");
  await see(p, "clinician@" + site + ".example.org");
  await see(p, site === "north" ? "North Practice" : "South Practice");
}
async function hospital(who) {
  const p = await fresh();
  await p.goto(partner);
  await credentials(p, "partner", who);
  await see(p, "Synthetic Hospital");
  return p;
}
async function enterHospital(who) {
  const p = await hospital(who);
  await link(p, "Open openPractice");
  await p.waitForURL(app + "/home");
  await p.goto(settings);
  await see(p, who + "@home.example.org");
  return p;
}
async function denied(p, url) {
  const response = await p.goto(url);
  assert(![500, 502, 503].includes(response.status()));
  assert(
    [401, 403, 404].includes(response.status()) ||
      ["/login", "/start", "/connected-logins"].includes(new URL(p.url()).pathname),
  );
  assert.equal(await p.getByText("Clinician workspace", { exact: false }).count(), 0);
}
async function refusedHospital(who) {
  const p = await hospital(who);
  await link(p, "Open openPractice");
  await p.waitForLoadState("domcontentloaded");
  const u = new URL(p.url());
  assert(
    (u.hostname === "home.test" &&
      (await p.locator("#kc-error-message, #kc-info-message, #kc-page-title").count()) > 0) ||
      (u.hostname === "practice.test" && u.searchParams.get("result") === "retry"),
  );
  await p.goto(settings);
  await button(p, "Sign in at home").waitFor();
  await p.close();
}
async function disconnect(who) {
  const p = await home(who);
  await p.goto(settings);
  await click(p, "Disconnect hospital");
  await credentials(p, "home", who);
  await see(p, "Hospital login disconnected.");
}
async function pendingLaunch(chart, reason, change) {
  const waiting = await chart.context().newPage();
  await waiting.goto(app + "/home?practice=north");
  let release, reached;
  const ready = new Promise((resolve) => {
    reached = resolve;
  });
  const resume = new Promise((resolve) => {
    release = resolve;
  });
  await waiting.route(
    app + "/api/method/open_practice.staff_sso.launch",
    async (route) => {
      const response = await route.fetch({ maxRedirects: 0 });
      const target = new URL(response.headers().location, app);
      assert([302, 303].includes(response.status()));
      assert(
        target.origin === "https://north.test:8000" &&
          target.pathname === "/api/method/open_chart.staff_sso.enter" &&
          target.searchParams.get("ticket")?.length === 43,
      );
      reached();
      await resume;
      await route.fulfill({ response });
    },
    { times: 1 },
  );
  const started = performance.now();
  await button(waiting, "Open openChart").click({ noWaitAfter: true });
  await Promise.race([
    ready,
    new Promise((_, reject) => {
      const timer = setTimeout(() => reject(new Error("Chart launch did not start")), 12000);
      timer.unref();
    }),
  ]);
  try {
    await change();
  } finally {
    release();
  }
  await waiting.waitForURL(settings + "?result=retry");
  await see(waiting, "Unable to verify");
  const elapsed = Math.ceil(performance.now() - started);
  assert(elapsed < 45000, "Inconclusive pending launch test, ticket lifetime exceeded");
  stage("Pending North launch refused after " + reason + " in " + elapsed + " ms (45 s lifetime)");
  await waiting.close();
}
async function run() {
  stage("ID-01 baseline and home sign-in");
  const [staff, doc] = await Promise.all([home("staff"), home("doctor")]);
  await see(staff, "North Practice");
  await button(doc, "Open openChart").waitFor();
  assert.equal(await button(staff, "Open openChart").count(), 0);
  await staff.getByLabel("Account", { exact: true }).first().click();
  await link(staff, "Connected Logins");
  await see(staff, "staff@home.example.org");
  await control("compare");
  await pass("01");

  stage("ID-02 cancelled and expired requests");
  await review(staff, "staff");
  await click(staff, "Cancel");
  await button(staff, "Connect hospital").waitFor();
  await review(staff, "staff");
  await control("expire-attempt");
  await click(staff, "Confirm connection");
  await see(staff, "Unable to verify");
  await control("unlinked");
  stage("ID-02 confirm both identities");
  await Promise.all([review(staff, "staff"), review(doc, "doctor")]);
  const again = await doc.context().newPage();
  await again.goto(doc.url());
  await button(again, "Confirm connection").waitFor();
  // The server commits the link, but this tab never receives its confirmation page.
  await doc.route(
    app + "/api/method/open_practice.staff_sso.confirm",
    async (route) => {
      const response = await route.fetch({ maxRedirects: 0 });
      const target = new URL(response.headers().location, app);
      assert(
        [302, 303].includes(response.status()) && target.href === settings + "?result=connected",
      );
      await route.fulfill({
        status: 200,
        contentType: "text/plain",
        body: "Confirmation interrupted",
      });
    },
    { times: 1 },
  );
  await Promise.all([click(staff, "Confirm connection"), click(doc, "Confirm connection")]);
  await see(staff, "Hospital login connected.");
  await see(doc, "Confirmation interrupted");
  await pass("02");

  stage("ID-03 repeat the same confirmation after an unobserved result");
  await click(again, "Confirm connection");
  await see(again, "Hospital login connected.");
  await again.close();
  await control("linked");
  const [fromStaff, fromDoctor] = await Promise.all([
    enterHospital("staff"),
    enterHospital("doctor"),
  ]);
  await control("compare");
  await pass("03");

  stage("ID-04 chart launch, return and account reuse");
  for (const k of ["north", "south", "north"]) {
    await opened(fromDoctor, k);
    await link(fromDoctor, "Return to My Practice");
    await fromDoctor.waitForURL(app + "/home?practice=" + k);
    await see(fromDoctor, k === "north" ? "North Practice" : "South Practice");
  }
  await fromStaff.goto(app + "/home");
  assert.equal(await button(fromStaff, "Open openChart").count(), 0);
  await denied(fromStaff, "https://north.test:8000/clinician");
  await pass("04");

  stage("ID-05 hospital and selected practice");
  await fromStaff.goto(partner);
  await link(fromStaff, "Open South");
  await see(fromStaff, "Unable to verify");
  await fromStaff.goto(app + "/home");
  await see(fromStaff, "North Practice");
  await pass("05");

  stage("ID-06 matching email alone and simultaneous second claimant");
  await refusedHospital("other");
  const [one, two] = await Promise.all([home("other"), home("other")]);
  await Promise.all([review(one, "other", "staff"), review(two, "other", "doctor")]);
  await Promise.all([click(one, "Confirm connection"), click(two, "Confirm connection")]);
  for (const p of [one, two]) {
    await see(p, "Unable to verify");
    assert(!/staff@home|doctor@home/.test(await p.locator("body").innerText()));
  }
  await control("linked");
  await pass("06");

  stage("ID-07 recovery protection and disconnect");
  await control("no-fallback");
  const checked = await home("staff");
  await checked.goto(settings);
  await click(checked, "Disconnect hospital");
  await see(checked, "Unable to verify");
  await control("fallback");
  await disconnect("staff");
  await refusedHospital("staff");
  const restored = await home("staff");
  await restored.goto(settings);
  await button(restored, "Connect hospital").waitFor();
  await pass("07");

  stage("ID-06 two home accounts confirm one unlinked hospital identity");
  const contenders = await Promise.all([home("staff"), home("other")]);
  await Promise.all([
    review(contenders[0], "staff", "other"),
    review(contenders[1], "other", "other"),
  ]);
  await Promise.all(contenders.map((p) => click(p, "Confirm connection")));
  const decisions = contenders.map((p) => new URL(p.url()).searchParams.get("result"));
  assert.deepEqual(
    [...decisions].sort((a, b) => a.localeCompare(b)),
    ["connected", "retry"],
  );
  const winner = decisions.indexOf("connected");
  await see(contenders[winner], "Hospital login connected.");
  await see(contenders[1 - winner], "Unable to verify");
  await disconnect(winner === 0 ? "staff" : "other");
  stage("Exclusive ownership verified");

  stage("ID-08 withdraw only North while both sites are open");
  const active = await enterHospital("doctor");
  const second = await active.context().newPage();
  await opened(active, "north");
  await opened(second, "south");
  const north = await active.context().newPage();
  await north.goto(app + "/home?practice=north");
  await button(north, "Open openChart").waitFor();
  await pendingLaunch(active, "membership withdrawal", async () => {
    await control("revoke");
    await denied(active, "https://north.test:8000/clinician");
  });
  await click(north, "Open openChart");
  await see(north, "Unable to verify");
  await denied(active, app + "/home?practice=north");
  await control("permissions-revoked");
  await second.reload();
  await see(second, "clinician@south.example.org");
  await control("restore");
  await pass("08");

  stage("ID-09 local and coordinated sign-out");
  const local = await home("staff");
  await local.goto(settings);
  await click(local, "Sign out here");
  await button(local, "Sign in at home").waitFor();
  const signout = await active.context().newPage();
  await signout.goto(settings);
  await click(signout, "Sign out of practice and charts");
  await button(signout, "Sign in at home").waitFor();
  await denied(second, "https://south.test:8000/clinician");
  await signout.goto(partner);
  await see(signout, "Synthetic Hospital");
  stage("ID-09 expiration and hospital outage");
  const expired = await home("doctor");
  await control("expire-session");
  await denied(expired, app + "/home");
  await control("outage");
  const offline = await fresh();
  await offline.goto(app + "/api/method/open_practice.staff_sso.hospital");
  await see(offline, "Unable to verify");
  await button(offline, "Sign in at home").waitFor();
  await home("staff");
  await control("recover");
  await enterHospital("doctor");
  await pass("09");

  stage("ID-10 grants, records, revoked launches and return to home login");
  const chart = await enterHospital("doctor");
  await opened(chart, "south");
  stage("ID-07 and ID-10 disconnect with an issued North launch still pending");
  await pendingLaunch(chart, "disconnect", () => disconnect("doctor"));
  await denied(chart, "https://south.test:8000/clinician");
  await refusedHospital("doctor");
  await Promise.all([home("staff"), home("doctor")]);
  await control("unlinked");
  await control("compare");
  await control("audit");
  await pass("10");
  await control("disable");
  const original = await fresh();
  await original.goto(app + "/home");
  await original.locator('a[href^="/login"]').first().waitFor();
  assert.equal(await original.locator('a[href="/connected-logins"]').count(), 0);
  for (const url of [
    settings,
    "https://north.test:8000/clinician",
    "https://south.test:8000/clinician",
  ]) {
    const stopped = await original.goto(url);
    assert([403, 404].includes(stopped.status()));
  }
  stage("Original sign-in restored and pilot routes disabled");
}
async function main() {
  try {
    browser = await chromium.launch({
      executablePath:
        "/ms-playwright/chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell",
      args: ["--ignore-certificate-errors-spki-list=" + pin, "--no-proxy-server"],
    });
    await run();
  } catch (e) {
    console.error(
      "FAILED",
      step,
      e.name,
      (e.stack || "")
        .split("\n")
        .filter((l) => /at .*browser.cjs:/.test(l))
        .slice(0, 3),
    );
    for (const p of pages.filter((p) => !p.isClosed()).slice(-3)) {
      const u = new URL(p.url());
      console.log(
        u.host,
        u.pathname.slice(0, 90),
        u.searchParams.get("result"),
        (await p.title().catch(() => "")).slice(0, 60),
        (
          await p
            .locator("h1")
            .first()
            .textContent({ timeout: 500 })
            .catch(() => "")
        )
          .trim()
          .slice(0, 90),
      );
    }
    if (!pages.length) console.log(String(e).split("\n")[0].slice(0, 160));
    process.exitCode = 1;
  } finally {
    input.close();
    if (browser) await browser.close();
  }
}

main().catch(() => {
  console.error("Browser runner failed to finish", step);
  process.exitCode = 1;
});
