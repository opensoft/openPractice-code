"""Chromium acceptance through the disposable Frappe HTTPS site."""

if not __debug__:
    raise SystemExit("Portal browser checks require Python assertions.")

from collections import Counter
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
import re
import sys
from time import monotonic
from urllib.parse import parse_qs, unquote_plus, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from playwright.sync_api import expect, sync_playwright

ORIGIN = "https://127.0.0.1:8443"
ROUTE = ORIGIN + "/api/method/open_practice.patient_portal.web.screen"
traffic = Counter()
guest_requests = Counter()
PHONE_ACTIONS = (("Call scheduling", "+1 (720) 555-0130", "+17205550130"),
                 ("Call billing", "720.555.0131", "7205550131"))


# Counts only. Never read or report cookie contents or browser storage entries.
# Compare only synthetic deliveries received by this test. Keep values in
# memory, including earlier messages after replacement. Persist counts only.
delivery_markers = set()
invitation_markers = set()
observations = Counter()
counts = Counter()
markers = ("registry@example.invalid", "r***@example.invalid", "synthetic portal guest",
           "synthetic second guest", "1991-04-13", "1993-02-03", "synthetic.portal@registry.test",
           "synthetic.household@registry.test", "synthetic.registrar@registry.test", "visit share",
           "statement usd", "paid usd", "check in at", "test-person", "second-person")


# Only the disposable realm runner sets this option and supplies private fixtures.
KEYCLOAK = os.environ.get("T026_KEYCLOAK") == "1"
NATIVE_STAFF = sys.argv[1:] == ["--native-staff"]
NATIVE_REGISTRARS = os.environ.get("T026_NATIVE_REGISTRARS") == "1"
KEYCLOAK_SITE = "https://keycloak.test:9444" if NATIVE_STAFF or NATIVE_REGISTRARS else "https://localhost:9444"
LOGIN = ORIGIN + "/api/method/open_practice.patient_portal.sign_in."
STAFF_LOGIN = ORIGIN + "/api/method/t026_host._t026_staff_oidc."
SPLIT = os.environ.get("T026_SPLIT_CLIENTS") == "1"
client_returns = Counter()
identities = {}
logins = Counter()
pending_login = {}
active_login = {}
if KEYCLOAK:
    from pathlib import Path

    path = Path("/tmp/t026-users")
    identities = json.loads(path.read_bytes())
    path.unlink()
    assert not os.environ.get("REGISTRY_TEST_PASSWORD")


def native_member_count(options):
    """Count completed staff returns, including a fresh sign-in after inactivity."""
    if options in (["--household"], ["--installed-healthlinc"], ["--installed-healthlinc", "--patient-first"],
                   ["--idle"], ["--idle-default"]):
        return 2
    if options in (["--delivery-timeout"], ["--account-free"], ["--contact-window"],
                   ["--claim-rehearsal"], ["--cancellation"], ["--no-healthlinc"]):
        return 1
    raise ValueError("Unexpected portal journey for existing practice members")


def resolver_rules(installed, native):
    # Chromium honors only the last occurrence of this flag.
    hosts = []
    if installed:
        hosts.append("MAP healthlinc.example.test 127.0.0.1:9443")
    if native:
        hosts.append("MAP keycloak.test 127.0.0.1")
    return ["--host-resolver-rules=" + ",".join(hosts)] if hosts else []


def login_target(user, split):
    if split and user == "synthetic.practice-admin@registry.test":
        return ORIGIN + "/api/method/open_practice.frappe_keycloak.", "openpractice-t026-staff"
    if split and user in {"synthetic.registrar@registry.test", "synthetic.concurrent-registrar@registry.test",
                          "synthetic.other-registrar@registry.test"}:
        if NATIVE_REGISTRARS:
            return ORIGIN + "/api/method/open_practice.frappe_keycloak.", "openpractice-t026-staff"
        return STAFF_LOGIN, "openpractice-t026-staff"
    return LOGIN, "openpractice-t026"


def check_destination(location, user, split):
    entry, client = login_target(user, split)
    # Keep only the expected application and return route. Never report the authorization URL.
    options = parse_qs(urlsplit(location).query)
    if (options.get("client_id") != [client] or options.get("redirect_uri") != [entry + "callback"]
            or options.get("code_challenge_method") != ["S256"]):
        raise AssertionError("Unexpected sign-in destination")
    return entry, client


def keycloak_result(options, accounts, callbacks, result):
    """Check the imported realm separately from sign-ins made during this journey."""
    realm = {"registrar", "other-registrar", "portal", "household", "facility"}
    evidence = dict(logins=dict(callbacks), tls="1.3", native_callback=True, password_path=False)
    if options in (["--account-free"], ["--contact-window"]):
        assert result["counts"]["account_free"]
        realm = {"registrar"}
        expected = Counter(registrar=1)
        evidence["staff_only"] = True
    elif options == ["--native-staff"]:
        realm = {"practice-admin", "portal", "facility"}
        expected = Counter(realm)
    elif options == ["--household"]:
        realm = {"registrar", "concurrent-registrar", "portal", "household"}
        expected = Counter(realm) + Counter(portal=1, household=1)
        assert result["shared_browser"] == dict(local_exits=2, keycloak_exits=2, fresh_records=2)
    elif options in (["--delivery-timeout"], ["--cancellation"], ["--claim-rehearsal"], ["--no-healthlinc"]):
        expected = Counter(registrar=1, portal=1)
    elif options in (["--idle"], ["--idle-default"]):
        expected = Counter(registrar=2, portal=4)
    elif options in ([], ["--patient-first"], ["--installed-healthlinc"],
                     ["--installed-healthlinc", "--patient-first"]):
        expected = Counter(realm) + Counter(portal=1)
        if "--installed-healthlinc" in options:
            expected["portal"] += 1
            assert result["visit_help"]["return_after_exit"] == dict(
                local_exit=True, guest_reopened=True, keycloak_exit=True, same_appointment=True,
                input="touch" if "--patient-first" in options else "keyboard")
        evidence["facility_without_assignment_denied"] = True
    else:
        raise ValueError("Unexpected browser journey")
    assert set(accounts) == {f"synthetic.{role}@registry.test" for role in realm}
    assert callbacks == expected
    return evidence


def keycloak_login(page, *, touch=False, status=200, hold_view=False, retry=False):
    user = pending_login[page]
    username, password = identities[user]
    button = page.get_by_role("button", name="Sign in with Keycloak", exact=True)
    with page.expect_response(lambda reply: reply.url.startswith(KEYCLOAK_SITE + "/realms/portal-test/")
                              and reply.request.is_navigation_request(), timeout=30000) as challenge:
        button.tap() if touch else button.press("Enter")
    assert challenge.value.security_details()["protocol"] == "TLS 1.3"
    entry, client = check_destination(challenge.value.url, user, SPLIT)
    page.wait_for_url(KEYCLOAK_SITE + "/realms/portal-test/**", timeout=30000)
    assert page.url.startswith(KEYCLOAK_SITE + "/realms/portal-test/")
    expect(page.locator("#password")).to_be_visible(timeout=20000)
    assert page.url.startswith(KEYCLOAK_SITE + "/realms/portal-test/")
    if page.locator("#username").is_visible():
        page.locator("#username").fill(username)
    else:
        # prompt=login can present a password-only challenge for the current user.
        assert username == "portal" and (active_login.get(page) == username or retry)
        print("STEP returning Keycloak patient prompted again", flush=True)
    page.locator("#password").fill(password)
    destination = nullcontext() if hold_view else page.expect_response(ROUTE, timeout=30000)
    with destination as landing:
        with page.expect_response(lambda reply: reply.url.startswith(entry + "callback?"),
                                  timeout=30000) as callback:
            page.locator("#kc-login").click(timeout=30000)
        response = callback.value
        assert response.status == (403 if hold_view else 303), f"Keycloak callback returned {response.status}"
        assert response.security_details()["protocol"] == "TLS 1.3"
        assert response.headers.get("referrer-policy") == "no-referrer"
        assert "no-store" in response.headers.get("cache-control", "")
    if hold_view:
        assert "location" not in response.headers
        expect(page.get_by_role("heading", name="Sign-in unavailable", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Sign in with Keycloak")).to_be_visible()
        expect(page.locator("main")).to_have_text("Sign-in unavailableSign in with Keycloak")
        return
    page.wait_for_url(ROUTE, timeout=30000)
    assert not landing.value.request.header_value("referer")
    check(page, landing.value, status)
    active_login[page] = username
    logins[username] += 1
    client_returns[client] += 1
    print("STEP HTTPS Keycloak callback and Frappe landing", sum(logins.values()), status, flush=True)


def report(kind, value):
    observations[kind] += 1
    raw = value.lower()
    decoded = unquote_plus(value).lower()
    if any(marker in raw or marker in decoded for marker in (*markers, *delivery_markers, *invitation_markers)):
        observations["matching_" + kind] += 1


def observe(page):
    report("urls", page.url)
    sizes = page.evaluate("""async () => ({
      local: localStorage.length,
      session: sessionStorage.length,
      databases: (await indexedDB.databases()).length,
      caches: (await caches.keys()).length,
      workers: (await navigator.serviceWorker.getRegistrations()).length
    })""")
    for key, size in sizes.items():
        counts[key] = max(counts[key], size)
    observations["registry" if page.url.endswith("/registry-staff") else "portal"] += 1


def control(action):
    print("CONTROL " + action, flush=True)
    return json.loads(sys.stdin.readline())


def check(page, reply, status=200, *, anchor=""):
    if not reply or reply.status != status:
        print("STEP unexpected HTTP status", reply.status if reply else 0, status, flush=True)
        raise AssertionError("Unexpected response")
    assert reply.url == ROUTE and page.url == ROUTE + anchor
    tls = reply.security_details()
    assert tls["protocol"] == "TLS 1.3" and "openPractice registry acceptance CA" in tls["issuer"]
    assert "no-store" in reply.headers.get("cache-control", "")
    assert reply.headers.get("referrer-policy") == "same-origin"
    assert reply.headers.get("x-content-type-options") == "nosniff"
    assert reply.headers.get("x-frame-options") == "DENY"
    policy = reply.headers.get("content-security-policy", "")
    assert all(rule in policy.split("; ") for rule in ("default-src 'none'", "form-action 'self'",
                                                      "base-uri 'none'", "frame-ancestors 'none'"))
    if reply.request.method == "POST":
        assert reply.request.header_value("origin") == ORIGIN
        assert reply.request.header_value("referer") == ROUTE
    assert page.evaluate("isSecureContext && document.documentElement.scrollWidth <= innerWidth")
    for label, display, dial in PHONE_ACTIONS:
        action = page.get_by_role("link", name=label, exact=True)
        expect(action).to_be_visible()
        expect(action).to_have_attribute("href", "tel:" + dial)
        expect(page.locator("#practice-help")).to_contain_text(display)
    if status != 200:
        content = page.locator("body").inner_text()
        assert "Request unavailable" in content
        assert not any(term in content for term in ("Test", "Visit share", "Check in", "USD", "Receipt"))
    observe(page)
    traffic[str(status)] += 1


def home(page, status=200):
    check(page, page.goto(ROUTE), status)


def session(browser, user=None, *, mobile=False, status=200, guest_link=None):
    viewport = {"width": 320, "height": 740} if guest_link else {"width": 360 if mobile else 1200, "height": 780}
    context = browser.new_context(viewport=viewport, has_touch=mobile)
    context.on("console", lambda message: report("console", message.text))
    context.on("weberror", lambda error: report("page_errors", str(error.error)))
    context.on("request", lambda request: report("requests", request.url))
    if not user:
        # Include the first navigation, redirects, and any other tabs in this
        # guest context. Count destinations without retaining URLs or codes.
        guest_requests["contexts"] += 1

        def count_destination(request):
            guest_requests["screen" if request.url == ROUTE else "other"] += 1

        context.on("request", count_destination)
    page = context.new_page()
    page.set_default_timeout(8500)
    if user and KEYCLOAK:
        assert not guest_link
        pending_login[page] = user
        prefix, _ = login_target(user, SPLIT)
        if NATIVE_REGISTRARS and prefix == ORIGIN + "/api/method/open_practice.frappe_keycloak.":
            native_staff_login(page, user, "/my-practices", "My Practices")
            label = ("Synthetic Other Practice" if user == "synthetic.other-registrar@registry.test"
                     else "Synthetic Portal Practice")
            expect(page.locator("section[data-practice] h2")).to_have_text([label])
            expect(page.get_by_role("link", name="New Practice", exact=True)).to_have_count(0)
            home(page, status)
            return page
        entry = page.goto(prefix + "entry")
        assert entry.status == 200 and entry.security_details()["protocol"] == "TLS 1.3"
        assert entry.headers.get("referrer-policy") == "no-referrer"
        assert "no-store" in entry.headers["cache-control"]
        assert "frame-ancestors 'none'" in entry.headers["content-security-policy"]
        expect(page).to_have_title("Sign in to openPractice")
        expect(page.get_by_role("heading", name="Sign in to openPractice", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Sign in with Keycloak")).to_have_attribute(
            "href", prefix.removeprefix(ORIGIN) + "begin"
        )
        if user not in ("synthetic.portal@registry.test", "synthetic.household@registry.test"):
            keycloak_login(page, status=status)
        return page
    if user:
        assert page.goto(ORIGIN + "/api/method/ping").ok
        login = page.evaluate("""async ([usr,pwd]) => {
            const result = await fetch('/api/method/login', {
              method:'POST', body:new URLSearchParams({usr,pwd})});
            return result.status;
        }""", [user, os.environ["REGISTRY_TEST_PASSWORD"]])
        assert login == 200, login
    if guest_link:
        assert not user and guest_link in (ROUTE + "#visit-code", ROUTE + "#payment-code")
        check(page, page.goto(guest_link), anchor=guest_link[len(ROUTE):])
        assert "USD" not in page.locator("main").inner_text() and "Check in" not in page.locator("main").inner_text()
    else:
        home(page, status)
    return page


def press(page, label, status=200, *, touch=False, within=None):
    if KEYCLOAK and label == "Sign in with Keycloak":
        return keycloak_login(page, touch=touch, status=status)
    scope = page if within is None else within
    button = scope.get_by_role("button", name=label, exact=True)
    with page.expect_navigation(wait_until="domcontentloaded") as pending:
        if touch:
            button.tap()
        else:
            button.focus()
            button.press("Enter")
    check(page, pending.value, status)


def notice(page, expected):
    # The verification reference also has an implicit status role.
    assert page.locator("#notice[role=status]").inner_text() == expected, expected


def assisted_invitation():
    code = control("hand")
    assert isinstance(code, str) and code
    invitation_markers.add(code.lower())
    return code


def receive(kind, *, with_link=False):
    first = control(kind)
    assert first == control(kind)
    assert control("received")["unread"] == 0
    assert isinstance(first[1], str) and first[1]
    if kind == "email":
        invitation_markers.add(first[1].lower())
    else:
        assert kind in ("visit", "payment")
        delivery_markers.add(first[1].lower())
    if with_link:
        return first[1], first[2] if len(first) == 3 else None
    return first[1]


def fingerprint(value):
    return sha256(value.encode()).hexdigest()


def field(page, label, value):
    target = page.get_by_role("textbox", name=label, exact=True)
    target.click()
    expect(target).to_be_focused()
    expect(target).to_have_attribute("autocomplete", "off")
    # Flutter can replace the focused input while attaching the keyboard.
    target.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    expect(target).to_be_focused()
    expect(target).to_have_attribute("autocomplete", "off")
    target.press("ControlOrMeta+a")
    if value:
        target.press_sequentially(value, delay=15)
    else:
        target.press("Backspace")
    expect(target).to_have_value(value)


def open_registry_desk(page):
    # The Flutter practice picker is the readiness signal. An unrelated asset
    # can keep the browser's full load event pending after the desk is usable.
    started = monotonic()
    stage = "reload" if page.url.endswith("/registry-staff") else "open"
    try:
        navigation = dict(wait_until="domcontentloaded", timeout=30000)
        if stage == "reload":
            reply = page.reload(**navigation)
        else:
            reply = page.goto(ORIGIN + "/registry-staff", **navigation)
        assert reply.ok and "no-store" in reply.headers.get("cache-control", "")
        assert reply.security_details()["protocol"] == "TLS 1.3"
        stage = "practice picker"
        picker = page.get_by_role("button", name=re.compile("^Practice and office"))
        picker.wait_for(state="visible", timeout=30000)
        picker.click()
    except Exception as error:
        print("STEP registry", stage, type(error).__name__, int((monotonic() - started) * 1000), "ms", flush=True)
        raise


def desk_read(page, snapshot, *, open_patient=False, search_only=False, can_invite=True):
    def click(label, method):
        url = ORIGIN + "/api/method/open_practice.registry.api.v1." + method
        observed = []

        def capture(route):
            print("STEP staff request", method, flush=True)
            reply = route.fetch(max_retries=0, max_redirects=0, timeout=12000)
            print("STEP staff response", method, reply.status, flush=True)
            observed.append(reply.json()["message"]["result"])
            route.fulfill(response=reply)
            reply.dispose()

        print("STEP waiting for", method, flush=True)
        page.get_by_role("button", name=label, exact=True).click(trial=True)
        page.route(url, capture, times=1)
        with page.expect_response(url) as response:
            page.get_by_role("button", name=label, exact=True).click()
        reply = response.value
        assert reply.ok and reply.request.method == "POST" and "no-store" in reply.headers["cache-control"]
        result, = observed
        return result

    if open_patient:
        open_registry_desk(page)
        page.get_by_role("menuitem", name=re.compile("^Synthetic Portal Practice.*Portal test office$")).click()
        page.get_by_role("checkbox", name="Patient uses one legal name").click()
        field(page, "Legal name", "Synthetic Portal Guest")
        field(page, "Birth date (YYYY-MM-DD)", "1991-04-13")
        # Wait for the asynchronous invitation row before interacting with the
        # patient tile. Flutter replaces its semantics nodes when the row loads.
        with page.expect_response(ORIGIN + "/api/method/open_practice.patient_portal.staff.invitation_v1") as pending:
            assert len(click("Search patients", "search_candidates")["items"]) == 1
        reply = pending.value
        print("STEP registry invitation status", reply.status, flush=True)
        assert reply.request.post_data_json["request"]["action"] == "status"
        if not can_invite:
            assert reply.status == 404 and "no-store" in reply.headers["cache-control"]
            expect(page.get_by_role("button", name="Invite to portal", exact=True)).to_have_count(0)
            expect(page.get_by_role("button", name="Synthetic Portal Guest Select patient")).to_be_visible()
        else:
            assert reply.ok
            expect(page.get_by_role("button", name="Invite to portal", exact=True)).to_be_visible()
        tile = page.get_by_role("button", name="Synthetic Portal Guest Select patient", exact=True)
        expect(tile).to_have_count(1)
        expect(tile.get_by_role("button", name="Invite to portal", exact=True)).to_have_count(0)
        if search_only:
            return
        click("Synthetic Portal Guest Select patient", "list_sessions")
        field(page, "Session date (YYYY-MM-DD)", snapshot["day"])
    result = click("Load sessions", "list_sessions")
    active = {slot: ref for slot, stage, _, ref, _ in snapshot["desk"] if stage == "scheduled"}
    # The API reads the office day. Flutter filters that list to the selected patient.
    other = {slot: ref for slot, stage, ref in snapshot["other"] if stage == "scheduled"}
    assert len(result["sessions"]) == len(active) + len(other)
    _, _, primary, second, day, clinician = control("booking")
    assert day == snapshot["day"] and clinician == "synthetic-rendering-clinician"
    for item in result["sessions"]:
        assert item["stage"] == "scheduled" and not item["ready_for_billing"]
        assert item["provider_id"] == clinician and item["day"] == day
        if item["patient_id"] == primary:
            assert item["mode"] == "in-person" and item["location_id"] == "clinic"
            assert active[item["time"]] == fingerprint(item["appointment_id"])
        else:
            assert item["patient_id"] == second
            assert item["mode"] == "telemedicine" and item["location_id"] == "t026-alf"
            assert other[item["time"]] == fingerprint(item["appointment_id"])
    for slot in other:
        details = re.compile(re.escape(slot) + r"[\s\S]*telemedicine")
        expect(page.get_by_text(details).or_(page.get_by_label(details))).to_have_count(0)
    actions = page.get_by_role("button", name="Mark available", exact=True)
    expect(actions).to_have_count(len(active))
    for slot in active:
        details = re.compile(re.escape(slot) + r"[\s\S]*in-person[\s\S]*Demo clinic[\s\S]*Synthetic Visit Clinician")
        expect(page.get_by_text(details).or_(page.get_by_label(details)).first).to_be_visible()
    return result["sessions"]


def start_staff_booking(page, booking, slot, *, second=False, key=None):
    practice, office, patient, other, day, clinician = booking
    request = dict(practice_id=practice, office_id=office, patient_id=other if second else patient,
                   provider_id=clinician, location_id="t026-alf" if second else "clinic",
                   mode="telemedicine" if second else "in-person", day=day, time=slot)
    page.evaluate("""([request,key]) => {
        const csrf = document.querySelector('meta[name="registry-csrf"]').content;
        window.bookingResult = fetch('/api/method/open_practice.registry.api.v1.book_session', {
            method:'POST', headers:{'Content-Type':'application/json', 'X-Frappe-CSRF-Token':csrf,
                'Idempotency-Key':key || crypto.randomUUID(), 'Cache-Control':'no-store'},
            body:JSON.stringify({request})
        }).then(async r => [r.status, (await r.json()).message]);
    }""", [request, key])


def staff_result(page, expected):
    status, body = page.evaluate("() => window.bookingResult")
    print("STEP staff booking", status, flush=True)
    assert status == expected
    if status == 409:
        assert body["code"] == "session_conflict"
        return
    assert body["result"]["stage"] == "scheduled"
    return fingerprint(body["result"]["appointment_id"])


def originate(staff):
    print("STEP independent registry booking before portal invitation", flush=True)
    desk = staff.context.new_page()
    desk_url = ORIGIN + "/registry-staff"
    response = desk.goto(desk_url)
    assert response.ok and desk.url == desk_url
    assert desk.locator('meta[name="registry-csrf"]').count() == 1
    booking = control("booking")
    for attempt in range(2):
        start_staff_booking(desk, booking, "09:00", key="synthetic-desk-origination")
        observed = staff_result(desk, 200)
        if attempt == 0:
            reference = observed
        assert observed == reference
        state = control("status")
        assert state["visits"] == state["history"] == state["linked"] == 0
        assert state["desk"] == [["09:00", "scheduled", None, reference, None]]
    desk.close()
    return reference


def compete(staff, patient):
    print("STEP concurrent clinic moves and ALF telemedicine for a different patient", flush=True)
    desk = staff.context.new_page()
    assert desk.goto(ORIGIN + "/registry-staff").ok
    booking = control("booking")
    original = control("status")
    assert original["history"] == 3 and original["linked"] == 1
    # The approved cancellation must have released capacity to the other patient.
    start_staff_booking(desk, booking, "11:05", second=True)
    released = staff_result(desk, 200)

    def race(hour, staff_first):
        visit = patient.locator("section").filter(has_text=re.compile(r"^\d{4}-\d{2}-\d{2} 09:00")).filter(has_text="Status")
        button = visit.get_by_role("button", name=re.compile(f"^Move to .*{hour}:00 "))
        expect(button).to_be_visible()
        form = button.evaluate("el => el.form.cloneNode(true).outerHTML")

        def send_staff():
            start_staff_booking(desk, booking, f"{hour}:05", second=True)

        def send_patient():
            button.evaluate("el => { setTimeout(() => el.click(), 0); }")

        first, second = (send_staff, send_patient) if staff_first else (send_patient, send_staff)
        if not staff_first:
            control("after")
        with patient.expect_navigation(wait_until="domcontentloaded", timeout=25000) as done:
            assert control("lock")
            first()
            assert control("first")
            second()
            assert control("release")
        check(patient, done.value, 200 if staff_first else 503)
        return staff_result(desk, 200 if staff_first else 409), form

    winner, _ = race(12, True)
    notice(patient, "That time is no longer available. Your original appointment is still booked. "
                    "Choose another time or call scheduling.")
    lost = control("status")
    assert lost["desk"] == original["desk"] and lost["history"] == original["history"]
    assert lost["other"] == [["11:05", "scheduled", released], ["12:05", "scheduled", winner]]
    assert "12:00" not in patient.locator("main").inner_text()
    assert "North ALF" not in patient.locator("main").inner_text()
    print("STEP patient wins, committed response lost, same move repeated", flush=True)
    _, retry = race(13, False)
    saved = control("status")
    assert saved["other"] == lost["other"] and saved["history"] == 4
    assert saved["desk"][0] == ["09:00", "cancelled", None, original["desk"][0][3], None]
    assert saved["desk"][-1][:3] == ["13:00", "scheduled", "confirmed"]
    assert saved["desk"][-1][-1] == original["desk"][0][-1]
    with patient.expect_navigation(wait_until="domcontentloaded") as replay:
        patient.evaluate("""html => {
            const form = new DOMParser().parseFromString(html, "text/html").querySelector("form");
            document.body.append(form);
            form.requestSubmit();
        }""", retry)
    check(patient, replay.value)
    notice(patient, "Appointment confirmed")
    home(patient)
    assert "13:00" in patient.locator("section").filter(has_text="Next appointment").inner_text()
    final = control("status")
    assert final["desk"] == saved["desk"] and final["other"] == saved["other"]
    assert final["history"] == 4 and final["visits"] == 2 and final["linked"] == 1
    start_staff_booking(desk, booking, "09:00", key="synthetic-desk-origination")
    staff_result(desk, 409)
    assert control("status")["desk"] == saved["desk"]
    desk.close()
    return dict(writers_waiting=2, staff_won=winner, retained=original["desk"][0][3], released=released,
                patient_won=final["desk"][-1][3], same_thread=True, stale_staff_retry=409, move_replayed=True)


def exercise_desk(staff, patient, reference):
    desk = staff.context.new_page()
    desk.set_viewport_size({"width": 1440, "height": 1600})
    desk.set_default_timeout(18000)
    print("STEP load real Flutter registry and existing Session Desk appointment", flush=True)
    initial = control("status")
    assert initial["audit_counts"]["staff.identity.verified"] == 1
    assert initial["audit_counts"]["patient.identity.pending"] == 1
    assert initial["audit_counts"]["schedule.appointment.linked"] == 1
    assert initial["visits"] == initial["history"] == initial["linked"] == 1
    assert initial["desk"][0][:4] == ["09:00", "scheduled", "confirmed", reference]
    assert "09:00" in patient.locator("section").filter(has_text="Next appointment").inner_text()

    def choice():
        return patient.get_by_role("button", name=re.compile("^Book .*10:00 .*Demo clinic$")).inner_text()

    def visit(slot):
        return patient.locator("section").filter(has_text=re.compile(r"^"+r"\d{4}-\d{2}-\d{2} "+slot)).filter(has_text="Status")

    print("STEP reject withdrawn rendering clinician and roll back interrupted booking", flush=True)
    withdrawn = control("undesignate")
    press(patient, choice(), 403, touch=True)
    designated = control("designate")
    assert designated["desk"] == initial["desk"]
    assert designated["disclosures"] == withdrawn["disclosures"]
    home(patient)
    prior = control("before")["disclosures"]
    press(patient, choice(), 503, touch=True)
    rolled_back = control("status")
    assert rolled_back["disclosures"] == prior
    assert rolled_back["desk"] == initial["desk"]
    assert rolled_back["audit_counts"] == initial["audit_counts"]
    # Flutter can refresh invitation status while rendering the staff view.
    # Compare all disclosures before that independent read can begin.
    desk_read(desk, initial, open_patient=True)
    home(patient)
    # Keep a separate rendering of the original form, including its nonce, for a genuine retry.
    retry_form = patient.get_by_role("button", name=choice(), exact=True).evaluate(
        "el => el.form.cloneNode(true).outerHTML"
    )
    ready = control("after")["disclosures"]
    press(patient, choice(), 503, touch=True)
    booked = control("status")
    # A prepared response can be lost after commit. Retry is a separate read.
    assert booked["disclosures"]["portal_record"] == ready["portal_record"] + 1
    assert booked["visits"] == booked["history"] == 2
    assert booked["desk"][1][:3] == ["10:00", "scheduled", "confirmed"]
    print("STEP retry same committed booking and compare linked Desk read after reload", flush=True)
    with patient.expect_navigation(wait_until="domcontentloaded") as resubmitted:
        patient.evaluate("""html => {
          const form = new DOMParser().parseFromString(html, "text/html").querySelector("form");
          document.body.append(form);
          form.requestSubmit();
        }""", retry_form)
    assert resubmitted.value.request.method == "POST"
    check(patient, resubmitted.value)
    notice(patient, "Appointment confirmed")
    assert "Status · confirmed" in visit("10:00").inner_text()
    thread = visit("10:00").locator('form:has(button:text("Download calendar entry")) input[name="thread"]').input_value()
    assert booked["desk"][1][-1] == fingerprint(thread)
    retried = control("status")
    assert retried["disclosures"]["portal_record"] == booked["disclosures"]["portal_record"] + 1
    assert retried["audit_counts"] == booked["audit_counts"]
    assert booked["audit_counts"]["patient.appointment.confirmed"] == 1
    assert retried["history"] == 2 and retried["desk"] == booked["desk"]
    desk_read(desk, retried, open_patient=True)

    print("STEP preserve original on failed move then commit replacement on same thread", flush=True)
    def move():
        return visit("10:00").get_by_role("button", name=re.compile("^Move to .*11:00 ")).inner_text()

    control("before")
    press(patient, move(), 503, within=visit("10:00"), touch=True)
    unchanged = control("status")
    assert unchanged["desk"] == booked["desk"] and unchanged["audit_counts"] == booked["audit_counts"]
    home(patient)
    press(patient, move(), within=visit("10:00"), touch=True)
    notice(patient, "Appointment confirmed")
    moved = control("status")
    assert moved["audit_counts"]["patient.appointment.confirmed"] == 2
    assert moved["visits"] == 2 and moved["history"] == 3
    assert moved["desk"][1] == ["10:00", "cancelled", None, booked["desk"][1][3], None]
    assert moved["desk"][2][:3] == ["11:00", "scheduled", "confirmed"]
    assert moved["desk"][2][-1] == fingerprint(thread)
    desk_read(desk, moved)

    print("STEP keep pending capacity, check grant again and retire approved session", flush=True)
    press(patient, "Request cancellation", within=visit("11:00"), touch=True)
    notice(patient, "Cancellation pending staff review")
    pending = control("status")
    assert pending["cancellations"] == 0 and pending["desk"][2][2] == "pending"
    assert pending["desk"][2][3:] == moved["desk"][2][3:]
    appointments = desk_read(desk, pending)
    start_staff_booking(desk, control("booking"), "11:05", second=True)
    staff_result(desk, 409)
    assert not control("status")["other"]
    press(staff, "Patient details")
    control("unschedule")
    press(staff, "Approve cancellation", 403)
    home(staff)
    press(staff, "Patient details")
    expect(staff.get_by_role("button", name="Approve cancellation")).to_have_count(0)
    expect(staff.get_by_role("button", name="Revoke access")).to_be_visible()
    denied = control("reschedule")
    assert denied["desk"] == pending["desk"] and denied["audit_counts"] == pending["audit_counts"]
    assert pending["audit_counts"]["patient.cancel.pending"] == 1
    assert "staff.cancel.cancelled" not in pending["audit_counts"]
    home(staff)
    press(staff, "Patient details")
    press(staff, "Approve cancellation")
    notice(staff, "Cancellation reviewed")
    approved = control("status")
    assert approved["audit_counts"]["staff.cancel.cancelled"] == 1
    assert approved["cancellations"] == 1
    assert approved["desk"][2] == ["11:00", "cancelled", "cancelled", *pending["desk"][2][3:]]
    assert approved["desk"][0] == initial["desk"][0]
    press(patient, "Refresh my record", touch=True)
    assert "Status · cancelled" in visit("11:00").inner_text()
    assert patient.get_by_role("button", name=re.compile("^Book .*11:00 ")).count() == 1
    # Submit a real stale staff action while the old screen still displays both visits.
    assert appointments[-1]["time"] == "11:00"
    with desk.expect_response(ORIGIN + "/api/method/open_practice.registry.api.v1.advance_session") as stale:
        desk.get_by_role("button", name="Mark available", exact=True).last.click()
    assert stale.value.status == 409 and stale.value.json()["message"]["code"] == "session_conflict"
    desk_read(desk, approved, open_patient=True)
    assert control("status")["desk"] == approved["desk"]
    desk.close()
    return dict(native_desk=True, independent=reference, pending_conflict=409, same_booking_on_retry=True, moved_same_thread=True, rollback_preserved=True,
                pending_active=True, cancelled_on_reload=True, stale_advance=409, grant_rechecked=True,
                roster_rechecked=True, confirmed=booked["desk"][1][3], replacement=approved["desk"][2][3])


def statement(patient, expected):
    with patient.expect_download() as download:
        patient.get_by_role("button", name="Download Statement", exact=True).tap()
    assert download.value.path().read_bytes() == expected
    download.value.delete()


def exercise_billing(browser, staff, patient):
    print("STEP scoped statements and unavailable billing feed", flush=True)
    home(patient)
    view = patient.locator("main").inner_text()
    assert "USD 15.40" in view and "88.44" not in view and "Restricted" not in view
    assert "Family statement" not in view
    downloads = patient.get_by_role("button", name=re.compile("^Download ")).all_inner_texts()
    assert sorted(downloads) == ["Download Statement", "Download calendar entry"]
    original = control("status")
    assert original["documents"] == 3 and original["reads"] == 0
    statement(patient, b"Issued USD 15.40")
    statement(patient, b"Issued USD 15.40")
    downloaded = control("status")
    assert downloaded["documents"] == 3 and downloaded["issued"] == original["issued"]
    assert downloaded["reads"] == 2 and downloaded["receipts"] == 0

    # Keep two real pages open while the authoritative projection changes.
    stale = patient.context.new_page()
    home(stale)
    press(staff, "Patient details")
    press(staff, "Send payment link")
    older = session(browser)
    older.get_by_label("Payment link").fill(receive("payment"))
    press(older, "View permitted amount")
    assert "USD 15.40" in older.locator("main").inner_text()
    control("offline")
    press(patient, "Download Statement", 403, touch=True)
    home(patient)
    view = patient.locator("main").inner_text()
    assert "Balance unavailable. Call billing for help." in view
    assert "USD" not in view and "Visit share" not in view and "09:00" in view
    assert not patient.get_by_role("button", name=re.compile("^(Pay now|Download (Statement|Receipt))")).count()
    restored = control("online")
    assert restored["issued"] == original["issued"]
    assert restored["audit_counts"]["patient.document.Statement"] == 2
    home(patient)
    assert "USD 15.40" in patient.locator("main").inner_text()

    print("STEP replace issued statement and refuse old download and both payment paths", flush=True)
    revised = control("correct")
    assert revised["documents"] == 4 and revised["issued"]["first"] == original["issued"]["first"]
    press(patient, "Download Statement", 403, touch=True)
    press(stale, "Pay now", 403)
    stale.close()
    press(older, "Pay now", 403)
    blocked = control("status")
    assert blocked["disclosures"] == revised["disclosures"]
    assert blocked["audit_counts"] == revised["audit_counts"]
    assert blocked["reads"] == 2 and blocked["checkout"] == blocked["paid"] == blocked["receipts"] == 0
    home(patient)
    view = patient.locator("main").inner_text()
    assert "USD 12.75" in view and "15.40" not in view and "88.44" not in view
    statement(patient, b"Corrected USD 12.75")
    latest = control("status")
    assert latest["issued"] == revised["issued"] and latest["reads"] == 3
    return dict(unavailable=True, withheld_family=True, outage_download=403, stale_download=403,
                stale_signed_payment=403, stale_guest_payment=403, checkout_after_refusal=0,
                original=original["issued"]["first"], corrected=latest["issued"]["corrected"])


def practice_help(page, *, link):
    skip = page.get_by_role("link", name="Skip to practice help")
    expect(skip).to_be_focused()
    expect(skip).to_have_attribute("aria-describedby", "notice")
    expect(page.get_by_role("status")).to_have_attribute("aria-live", "polite")
    page.keyboard.press("Enter")
    expect(page.locator("#practice-help")).to_be_focused()
    for label, _, number in PHONE_ACTIONS:
        page.keyboard.press("Tab")
        action = page.get_by_role("link", name=label)
        expect(action).to_be_focused()
        expect(action).to_have_attribute("href", "tel:" + number)
    target = page.get_by_role("link", name="Open HealthLinc")
    if link:
        page.keyboard.press("Tab")
        expect(target).to_be_focused()
    else:
        expect(target).to_have_count(0)


def confirmed_visit(patient):
    """Match the displayed visit to the single scheduled Session Desk appointment."""
    state = control("status")
    assert state["visits"] == state["history"] == state["linked"] == 1
    appointment, = state["desk"]
    assert appointment[:3] == ["09:00", "scheduled", "confirmed"]
    assert appointment[3] and appointment[4]
    expected = f'{state["day"]} 09:00 America/Denver · Synthetic Visit Clinician · Demo clinic'
    card = patient.locator("main section").filter(has=patient.get_by_role("heading", name="Next appointment", exact=True))
    expect(card).to_be_visible()
    assert " ".join(card.inner_text().split()) == f"Next appointment {expected} Confirmed"
    return appointment


def installed_fallback(patient):
    origin = "https://healthlinc.example.test"
    start, end = origin + "/app", origin + "/intake"
    context = patient.context
    reports = []
    before = confirmed_visit(patient)
    for action in ("keyboard", "touch"):
        print("STEP installed HealthLinc web fallback", action, flush=True)
        practice_help(patient, link=True)
        practice_url = patient.url
        assert practice_url == ROUTE + "#practice-help"
        prior_visit = patient.locator("main").inner_text()
        assert "09:00" in prior_visit and "Demo clinic" in prior_visit
        link = patient.get_by_role("link", name="Open HealthLinc")
        expect(link).to_have_attribute("href", start)
        with context.expect_event("response", predicate=lambda r: r.url == end, timeout=22000) as target:
            with context.expect_event("response", predicate=lambda r: r.url == start, timeout=22000) as hop:
                with context.expect_page(timeout=22000) as launch:
                    if action == "keyboard":
                        patient.keyboard.press("Enter")
                    else:
                        link.tap()
        page = launch.value
        first, last = hop.value, target.value
        print("STEP installed web responses", first.status, last.status, flush=True)
        assert first.status == 302 and last.status == 200
        assert last.request.redirected_from.url == start
        for response in (first, last):
            request = response.request
            assert request.method == "GET" and not request.post_data
            assert request.is_navigation_request() and request.resource_type == "document"
            assert not request.header_value("referer") and not request.header_value("authorization")
            if action == "keyboard":
                assert not request.header_value("cookie")
            tls = response.security_details()
            assert tls["protocol"] == "TLS 1.3" and "openPractice registry acceptance CA" in tls["issuer"]
        assert "no-store" in last.headers.get("cache-control", "")
        expect(page).to_have_title("Your health intake")
        expect(page.get_by_role("heading", name="Your health intake")).to_be_visible()
        login = page.get_by_role("link", name="Sign in to start your intake")
        expect(login).to_have_attribute("href", "/login?redirect-to=/intake")
        assert page.locator("form").count() == 0
        assert page.url == end and page.evaluate("isSecureContext && !window.opener && !document.referrer")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.close()
        patient.bring_to_front()
        assert patient.url == practice_url
        # Check that the link can be scrolled clear of a temporary bottom bar.
        # This measures the available space, not the browser's return position.
        clearance = link.evaluate("""async link => {
            window.scrollTo(0, document.scrollingElement.scrollHeight);
            await new Promise(requestAnimationFrame);
            const box = link.getBoundingClientRect();
            return box.top >= 6 ? Math.floor(innerHeight - box.bottom) : -1;
        }""")
        assert clearance >= 96 + 6
        assert patient.locator("main").inner_text() == prior_visit
        assert confirmed_visit(patient) == before
        print("STEP original URL including practice help fragment and visit retained", flush=True)
        press(patient, "Refresh my record", touch=action == "touch")
        assert "Demo clinic" in patient.locator("main").inner_text()
        assert "Check in" in patient.locator("main").inner_text()
        assert confirmed_visit(patient) == before
        reports.append(dict(action=action, viewport=patient.viewport_size, alias=first.status,
                            landing=last.status, signed_in=False, sign_in_offered=True,
                            form=False, no_store=True, tls="1.3", opener=False, referrer=False,
                            no_authorization=True, initial_cookie_absence_checked=action == "keyboard",
                            static_get=True, returned=True, fragment_preserved=True,
                            same_visit=True, confirmed_after_refresh=True, same_desk_and_visit=True,
                            bottom_clearance=clearance))
    return reports


def visit_help(patient, *, installed=False):
    print("STEP keyboard help, neutral HealthLinc fallback and unavailable destination", flush=True)
    destination = "https://healthlinc.example.test/app"
    expect(patient.get_by_role("link", name="Open HealthLinc")).to_have_attribute("href", destination)
    seen = []
    # In two-site mode only the outage is simulated. Successful launches
    # use the companion after the synthetic route has been removed.
    responses = [503] if installed else [200, 503]
    before = confirmed_visit(patient)

    def fallback(route):
        request = route.request
        assert request.method == "GET" and request.url == destination
        assert not request.header_value("referer") and not request.header_value("cookie")
        status = responses[len(seen)]
        seen.append(status)
        route.fulfill(status=status, content_type="text/html", body=f"<title>Synthetic destination {status}</title>")

    route = "https://healthlinc.example.test/**"
    patient.context.route(route, fallback)
    try:
        practice_help(patient, link=True)
        assert not seen
        for status in responses:
            with patient.context.expect_page() as launch:
                if status == 200:
                    patient.keyboard.press("Enter")
                else:
                    patient.get_by_role("link", name="Open HealthLinc").tap()
            popup = launch.value
            expect(popup).to_have_title(f"Synthetic destination {status}")
            assert popup.url == destination and popup.evaluate("!window.opener && !document.referrer")
            popup.close()
            patient.bring_to_front()
            assert "09:00" in patient.locator("main").inner_text()
            expect(patient.get_by_role("link", name="Call scheduling")).to_be_visible()
            assert confirmed_visit(patient) == before
        assert seen == responses
    finally:
        patient.context.unroute(route, fallback)
    press(patient, "Refresh my record", touch=True)
    assert "Demo clinic" in patient.locator("main").inner_text()
    assert "Check in" in patient.locator("main").inner_text()
    assert confirmed_visit(patient) == before
    result = dict(keyboard_help=True, touch=True, synthetic_destination=seen, opener=False,
                  referrer=False, current_visit_preserved=True)
    if installed:
        result["installed"] = installed_fallback(patient)
    return result


def invitation_controls(staff):
    print("STEP Flutter search and detail invitation readback", flush=True)
    route = ORIGIN + "/api/method/open_practice.patient_portal.staff.invitation_v1"
    listing = staff.context.new_page()
    record = staff.context.new_page()
    operations = []
    for tab in (listing, record):
        tab.set_viewport_size({"width": 1440, "height": 1800})
        tab.set_default_timeout(15000)

    def check_status(page, expected):
        observe(page)
        text = re.compile("Invitation · " + expected)
        expect(page.get_by_text(text).or_(page.get_by_label(text)).first).to_be_visible()

    def action(page, label, operation, expected, status=200):
        print("STEP Flutter invitation", operation, status, flush=True)
        button = page.get_by_role("button", name=label, exact=True)
        button.click(trial=True)
        # Capture the one real response before Chromium discards the body.
        # Forward it unchanged, without redirects or a second command.
        observed = []

        def capture(request):
            actual = request.fetch(max_retries=0, max_redirects=0, timeout=12000)
            try:
                observed.append(actual.json()["message"])
                request.fulfill(response=actual)
            finally:
                actual.dispose()

        page.route(route, capture, times=1)
        with page.expect_response(route) as response:
            button.click()
        reply = response.value
        print("STEP invitation reply", reply.status, flush=True)
        assert reply.status == status
        assert reply.url == route and page.evaluate("isSecureContext")
        assert "no-store" in reply.headers["cache-control"]
        assert reply.request.method == "POST"
        body = reply.request.post_data_json["request"]
        assert body["action"] == operation and set(body) == {
            "practice_id", "office_id", "patient_id", "action", "revision"}
        message, = observed
        if status == 409:
            assert message["code"] == "stale_revision"
            expect(page.get_by_role("button", name="Refresh invitation status")).to_be_visible()
            return
        result = message["result"]
        assert "registry@example.invalid" not in repr(result)
        assert not (set(result) & {"secret", "key", "invite", "token", "actor", "patient"})
        assert result["state"] == expected
        operations.append(operation)
        check_status(page, expected)
        return result

    return route, listing, record, operations, check_status, action


def exercise_registry_invitations(staff, present, household, assert_status, before):
    route, listing, record, operations, check_status, action = invitation_controls(staff)

    def issue(page):
        result = action(page, "Invite to portal", "preview", "preview")
        assert result["masked"] == "r***@example.invalid"
        preview = re.compile(r"Confirm Synthetic Portal Guest · r\*\*\*@example\.invalid")
        expect(page.get_by_text(preview).or_(page.get_by_label(preview)).first).to_be_visible()
        action(page, "Confirm invitation", "confirm", "confirmed")
        action(page, "Dispatch invitation", "dispatch", "sent")
        return receive("email")

    desk_read(listing, before, open_patient=True, search_only=True)
    check_status(listing, "stopped")
    first = issue(listing)
    assert_status("sent")
    desk_read(record, before, open_patient=True)
    check_status(record, "sent")
    with record.expect_response(route) as readback:
        record.get_by_role("button", name="Open patient record", exact=True).click()
    assert readback.value.ok and readback.value.request.post_data_json["request"]["action"] == "status"
    check_status(record, "sent")
    replacement = issue(record)
    assert first != replacement
    present(household, first, 403)
    action(listing, "Revoke invitation", "revoke", None, 409)
    present(household, replacement)
    assert control("status")["pending"] == 1
    action(record, "Revoke invitation", "revoke", "stopped")
    present(household, replacement, 403)
    assert_status("stopped")
    print("STEP Flutter restriction and assisted alternative", flush=True)
    checkpoint = control("no-email")
    result = action(record, "Invite to portal", "preview", "stopped")
    assert result["held"] and result["assist"] and result["masked"] is None
    expect(record.get_by_role("button", name="Dispatch invitation")).to_have_count(0)
    assisted = action(record, "Assist in person", "assist", "preview")
    assert assisted["masked"] == "In person"
    action(record, "Revoke invitation", "revoke", "stopped")
    final = control("allow-email")
    assert final["inbox"] == checkpoint["inbox"] == before["inbox"] + 2
    assert final["sent_email"] == before["sent_email"] + 2
    assert final["revoked"] == before["revoked"] + 2
    assert final["access"] == final["pending"] == final["unread"] == final["waiting"] == 0
    assert final["desk"] == before["desk"] and final["issued"] == before["issued"]
    desk_read(listing, final, open_patient=True, search_only=True)
    check_status(listing, "stopped")
    print("STEP withdrawn staff authority and fresh search after restoration", flush=True)
    baseline = final
    action(listing, "Invite to portal", "preview", "preview")
    action(listing, "Confirm invitation", "confirm", "confirmed")
    # Losing assisted authority alone must not cancel an ordinary email.
    assert control("withdraw-assist")["stopped"] == baseline["stopped"]
    control("restore-assist")
    stopped = control("withdraw-invite")
    assert stopped["stopped"] == baseline["stopped"] + 1
    desk_read(record, stopped, open_patient=True, search_only=True, can_invite=False)
    control("restore-invite")
    action(listing, "Dispatch invitation", "dispatch", None, 409)
    desk_read(listing, stopped, open_patient=True, search_only=True)
    check_status(listing, "stopped")
    control("no-email")
    action(listing, "Invite to portal", "preview", "stopped")
    action(listing, "Assist in person", "assist", "preview")
    action(listing, "Confirm invitation", "confirm", "confirmed")
    control("withdraw-assist")
    control("restore-assist")
    action(listing, "Dispatch invitation", "dispatch", None, 409)
    final = control("allow-email")
    assert final["inbox"] == baseline["inbox"] and final["in_person"] == baseline["in_person"]
    assert final["waiting"] == final["pending"] == final["access"] == final["unread"] == 0
    assert final["stopped"] >= baseline["stopped"] + 3
    # Count only the two Flutter tabs. Verify each channel separately.
    expected = {"email": {"preview": 3, "confirmed": 3, "sent": 2},
                "assisted": {"preview": 2, "confirmed": 1, "sent": 0}}
    for channel, outcomes in expected.items():
        for outcome, count in outcomes.items():
            assert final["invite_audit"][channel][outcome] - before["invite_audit"][channel][outcome] == count
    assert_status("stopped")
    desk_read(record, final, open_patient=True, search_only=True)
    check_status(record, "stopped")
    listing.close()
    record.close()
    return dict(search=True, detail=True, shared_status=True, reload=True, masked=True,
                old_proof=403, revoked_proof=403, stale_revoke=409, replacement_pending=True,
                assisted=True, restricted_dispatches=0, ungranted=404, stale_dispatches=[409, 409],
                unrelated_preserved=True, grant_restored=True, operations=operations, final=final)


def exercise_invitations(browser, staff, original, patient):
    print("STEP shared email, list invitation and detail reissue", flush=True)
    assert original["sent_email"] == 1 and original["verified"] == 1
    assert original["access"] == original["pending"] == 0
    control("shared")
    household = session(browser, "synthetic.household@registry.test")
    press(patient, "Sign in with Keycloak", touch=True)
    press(household, "Sign in with Keycloak")

    def patient_row():
        return staff.locator("section").filter(has=staff.get_by_role("heading", name="Test", exact=True))

    def detail():
        home(staff)
        sibling = staff.locator("section").filter(has=staff.get_by_role("heading", name="Second guest", exact=True))
        assert "Invitation · none" in sibling.inner_text()
        press(staff, "Patient details", within=patient_row())
        assert "Second guest" not in staff.locator("main").inner_text()

    def assert_status(status):
        home(staff)
        assert "Invitation · " + status in patient_row().inner_text()
        press(staff, "Patient details", within=patient_row())
        assert "Invitation · " + status in patient_row().inner_text()

    def confirm(*, from_detail=False):
        if from_detail:
            detail()
        else:
            home(staff)
        press(staff, "Invite to portal", within=patient_row())
        view = staff.locator("main").inner_text()
        assert "Confirm Test · r***@example.invalid" in view and "registry@example.invalid" not in view
        press(staff, "Confirm invitation")

    def invite(*, from_detail=False):
        confirm(from_detail=from_detail)
        press(staff, "Dispatch invitation")
        notice(staff, "sent")
        code = receive("email")
        assert_status("sent")
        return code

    def present(page, code, status=200):
        home(page)
        page.get_by_label("Invitation", exact=True).fill(code)
        press(page, "Present invitation", status)
        if status == 200:
            notice(page, "Awaiting identity verification")
            assert "Visit share" not in page.locator("main").inner_text()
            return page.locator("output").inner_text()

    def verify(proof, status):
        detail()
        staff.get_by_label("Verification reference").fill(proof)
        staff.get_by_label("Identity verified in person").check()
        press(staff, "Activate access", status)

    first = invite()
    old = present(household, first)
    press(household, "Open my record", 403)
    before = control("status")
    assert before["pending"] == 1 and before["access"] == 0
    second = invite(from_detail=True)
    assert first != second and control("status")["pending"] == 0
    present(household, first, 403)
    verify(old, 403)
    held = present(patient, second)
    detail()
    press(staff, "Revoke invitation")
    notice(staff, "Invitation revoked")
    assert_status("stopped")
    verify(held, 403)
    present(patient, second, 403)
    state = control("status")
    assert state["pending"] == state["access"] == 0 and state["revoked"] == 1

    print("STEP invitation at 23:59:59 and 24:00:00 on the private portal clock", flush=True)
    control("freeze")
    expires = invite(from_detail=True)
    control("last-second")
    proof = present(patient, expires)
    control("expire")
    assert_status("expired")
    verify(proof, 403)
    present(patient, expires, 403)
    assert control("status")["access"] == 0

    print("STEP registry forbids email after confirmation, assisted recovery", flush=True)
    confirm()
    checkpoint = control("no-email")
    press(staff, "Dispatch invitation")
    notice(staff, "Invitation stopped. Check delivery permission or offer in-person help.")
    assert_status("stopped")
    press(staff, "Invite to portal")
    notice(staff, "Delivery held. Offer in-person help.")
    assert not staff.get_by_role("button", name="Confirm invitation").count()
    detail()
    press(staff, "Assist in person")
    assert "Confirm Test · In person" in staff.locator("main").inner_text()
    press(staff, "Confirm invitation")
    press(staff, "Dispatch invitation")
    assisted = control("status")
    assert assisted["inbox"] == checkpoint["inbox"] and assisted["unread"] == 0
    assert assisted["in_person"] == assisted["waiting"] == 1
    handoff = assisted_invitation()
    proof = present(patient, handoff)
    press(patient, "Open my record", 403, touch=True)
    assert control("status")["access"] == 0
    verify(proof, 200)
    notice(staff, "Access activated")
    assert_status("used")
    present(household, handoff, 403)
    home(household)
    press(household, "Open my record", 403)
    home(patient)
    press(patient, "Open my record", touch=True)
    assert "Visit share" in patient.locator("main").inner_text()
    recovered = control("allow-email")
    assert recovered["verified"] == 2 and recovered["waiting"] == 0 and recovered["access"] == 1

    print("STEP revoke only the new invitation and preserve active access", flush=True)
    active = invite()
    present(household, active)
    detail()
    press(staff, "Revoke invitation")
    present(household, active, 403)
    home(patient)
    assert "Visit share" in patient.locator("main").inner_text()
    kept = control("status")
    assert kept["access"] == 1 and kept["pending"] == 0 and kept["revoked"] == 2
    detail()
    press(staff, "Revoke access")
    home(patient, 403)
    result = control("status")
    assert result["pending"] == result["access"] == result["waiting"] == result["unread"] == 0
    assert result["inbox"] == original["inbox"] + 4 and result["sent_email"] == 5
    assert result["stopped"] >= original["stopped"] + 6
    assert result["desk"] == original["desk"] and result["issued"] == original["issued"]
    flutter = exercise_registry_invitations(staff, present, household, assert_status, result)
    return dict(flutter=flutter, list_and_detail=True, two_patients=True, masked=True, shared_unverified=403, reissue_invalidated=True,
                revoked_proof=403, before_expiry=86399, expired_at=86400, stopped_before_dispatch=True,
                restricted_delivery_count=0, assisted_verified=True, consumed=403,
                verified_access_preserved=True, fully_revoked=403, final=result)


def check_guest_requests(counts):
    # Mailpit delivers a static entry link as well as a code. Only these
    # deliveries open an extra read-only preview in a separate context.
    delivered = counts["inbox"]
    contexts = delivered * (2 if "mailpit" in counts else 1)
    assert delivered > 0 and guest_requests["contexts"] == contexts
    assert guest_requests["screen"] >= contexts + delivered
    assert guest_requests["other"] == 0
    return dict(guest_requests, other=0)


def open_guest_message(browser, kind, delivery, *, mobile=False):
    code, link = delivery
    if link:
        assert link == ROUTE + "#" + kind + "-code" and code not in link
        # Try both input modes on fresh contexts, keeping staff open. Only
        # the requested mode may submit, and the first visit uses real Tabs.
        preview = session(browser, mobile=not mobile, guest_link=link)
        try:
            enter_guest_code(preview, kind, code, mobile=not mobile, linked=True)
        finally:
            preview.context.close()
    page = session(browser, mobile=mobile, guest_link=link)
    enter_guest_code(page, kind, code, mobile=mobile, linked=bool(link))
    return page


def enter_guest_code(page, kind, code, *, mobile, linked):
    expect(page).to_have_title("Enter a visit or payment code · Press Tab until you reach your code field · Skip to practice help with the first link · Synthetic only")
    expect(page.get_by_role("heading", name="Enter a visit or payment code", exact=True)).to_be_visible()
    expect(page.get_by_text("Tap your code field or press Tab until you reach it.", exact=False)).to_be_visible()
    field = page.get_by_label(kind.title() + " link code", exact=True)
    if linked:
        start = page.locator("a.code-start:target")
        expect(start).to_have_attribute("id", kind + "-code")
        expect(start).to_be_focused()
        expect(start).to_be_in_viewport()
        expect(start).to_have_accessible_name(f"Enter your {kind} code")
        expect(start).to_have_attribute("href", f"#{kind}-code-input")
        expect(page.locator(".code-start:visible")).to_have_count(1)
        expect(field).to_have_attribute("id", kind + "-code-input")
        if mobile:
            field.tap()
        else:
            page.keyboard.press("Tab")
        # Check before entry. Filling a field can silently move focus.
        expect(field).to_be_focused()
        expect(field).to_be_in_viewport()
    if linked and not mobile:
        page.keyboard.type(code)
    else:
        field.fill(code)
    assert field.input_value() == code
    if linked:
        # Exercise actual Tab order before the generic activation helper runs.
        page.keyboard.press("Tab")
        label = {"visit": "See arrival instructions", "payment": "View permitted amount"}[kind]
        action = page.get_by_role("button", name=label, exact=True)
        expect(action).to_be_focused()
        expect(action).to_be_in_viewport()


def exercise_contact_window(browser, staff, original, detail, issue, arrival):
    """Keep guest links independent of assisted completion and of patient enrollment."""
    def payment():
        delivery = issue("Send payment link", "payment")
        page = open_guest_message(browser, "payment", delivery)
        press(page, "View permitted amount")
        assert "USD 12.75" in page.locator("main").inner_text()
        return page

    def no_delivery(label, purpose):
        detail()
        prior = control("status")
        press(staff, label)
        notice(staff, "Delivery held. Check contact permission or offer practice help.")
        current = control("status")
        assert current["unread"] == current["waiting"] == 0
        assert current["inbox"] == prior["inbox"]
        for outcome in ("held", "contact_changed"):
            assert current["audit_counts"][f"staff.guest_{purpose}.{outcome}"] == 1

    print("STEP links valid one second before 24 hours, expired at the boundary", flush=True)
    control("correct")
    control("window-open")
    old_visit, old_money = arrival(), payment()
    control("window-last")
    press(old_visit, "Refresh", touch=True)
    notice(old_visit, "Acknowledgment needed")
    press(old_money, "Refresh")
    notice(old_money, "Payment due")
    control("window-expired")
    press(old_visit, "Acknowledge", 403, touch=True)
    press(old_money, "Pay now", 403)
    expired = control("status")
    assert expired["acknowledgments"] == expired["checkout"] == expired["paid"] == 0

    print("STEP no email, staff assistance, no additional delivery", flush=True)
    prior_visit = arrival()
    control("no-email")
    no_delivery("Send arrival link", "visit")
    detail()
    press(staff, "Record assisted acknowledgment")
    notice(staff, "Acknowledged")
    control("allow-email")
    press(prior_visit, "Refresh", 403, touch=True)

    print("STEP no text, no checkout after permission returns", flush=True)
    prior_money = payment()
    control("hold")
    no_delivery("Send payment link", "payment")
    control("lift")
    press(prior_money, "Pay now", 403)
    prior = control("status")
    assert prior["assisted"] == prior["acknowledgments"] == 1
    assert prior["by_guest"] == prior["checkout"] == prior["paid"] == 0

    print("STEP new instructions and visit deadline independent of payment", flush=True)
    control("instructions")
    active, money = arrival(), payment()
    assert "Use main entrance" in active.locator("main").inner_text()
    control("visit-last")
    press(active, "Refresh", touch=True)
    notice(active, "Acknowledgment needed")
    detail()
    expect(staff.get_by_role("button", name="Record assisted acknowledgment", exact=True)).to_be_visible()
    control("visit-start")
    press(active, "Acknowledge", 403, touch=True)
    press(staff, "Record assisted acknowledgment", 403)
    detail()
    for label in ("Send arrival link", "Record assisted acknowledgment"):
        expect(staff.get_by_role("button", name=label, exact=True)).to_have_count(0)
    press(money, "Refresh")
    notice(money, "Payment due")
    final = control("status")
    assert final["desk"] == original["desk"] and final["history"] == final["linked"] == 1
    assert final["account_free"] and final["unread"] == 0 and final["inbox"] == 6
    assert final["acknowledgments"] == final["assisted"] == final["completed"] == 1
    assert final["by_guest"] == final["checkout"] == final["paid"] == final["receipts"] == 0
    return dict(counts=final, pages=dict(traffic), tls="1.3", contact_window=True,
                independent_guest=True, callbacks=0, external_messages=0)


def resume_before_submit(page, action, expected, *, touch=False):
    """Keep a second view of the same task open before the first submission."""
    other = page.context.new_page()
    other.set_default_timeout(8500)
    home(other)
    press(other, "Resume previous task", touch=touch)
    notice(other, expected)
    expect(other.get_by_role("button", name=action, exact=True)).to_be_visible()
    return other


def exercise_account_free(browser, *, contact_window=False):
    """No patient account, invitation or prior visit projection exists on this site."""
    print("STEP guest-only booking on the staff registry", flush=True)
    staff = session(browser, "synthetic.registrar@registry.test")
    reference = originate(staff)

    def detail():
        home(staff)
        press(staff, "Patient details")

    def issue(label, kind):
        detail()
        press(staff, label)
        notice(staff, "Link issued")
        delivery = receive(kind, with_link=True)
        assert bool(delivery[1]) == ("mailpit" in original)
        return delivery

    def arrival():
        delivery = issue("Send arrival link", "visit")
        page = open_guest_message(browser, "visit", delivery, mobile=True)
        press(page, "See arrival instructions", touch=True)
        assert "USD" not in page.locator("main").inner_text()
        return page

    detail()
    assert staff.get_by_role("button", name="Send arrival link").count() == 1
    detail()
    original = control("status")
    assert original["account_free"] and original["linked"] == original["history"] == original["visits"] == 1
    assert original["desk"][0][:4] == ["09:00", "scheduled", "confirmed", reference]
    if contact_window:
        return exercise_contact_window(browser, staff, original, detail, issue, arrival)

    print("STEP revoke the visit grant then complete with a fresh visit link", flush=True)
    first = arrival()
    assert "Check in" in first.locator("main").inner_text()
    detail()
    press(staff, "Revoke visit link")
    notice(staff, "Link revoked")
    press(first, "Refresh", 403, touch=True)
    visit = arrival()
    retry = resume_before_submit(visit, "Acknowledge", "Acknowledgment needed", touch=True)
    press(visit, "Acknowledge", touch=True)
    notice(visit, "Acknowledged")
    assert control("repeat-published-values")["by_guest"] == 1
    press(retry, "Acknowledge", touch=True)
    notice(retry, "Acknowledged")
    expect(retry.get_by_role("button", name="Acknowledge", exact=True)).to_have_count(0)
    retry.close()
    detail()
    press(staff, "Record assisted acknowledgment")
    notice(staff, "Acknowledged")
    once = control("status")
    assert once["acknowledgments"] == once["by_guest"] == 1 and once["assisted"] == 0
    assert once["audit_counts"]["guest.instructions.completed"] == 1

    print("STEP revised instructions, staff assistance and unchanged visit", flush=True)
    control("instructions")
    press(visit, "Refresh", 403, touch=True)
    revised = arrival()
    assert "Use main entrance" in revised.locator("main").inner_text()
    detail()
    press(staff, "Record assisted acknowledgment")
    notice(staff, "Acknowledged")
    # A guest with the prior page open retries the same, already completed task.
    press(revised, "Acknowledge", touch=True)
    press(revised, "Refresh", touch=True)
    notice(revised, "Already acknowledged")
    done = control("status")
    assert done["acknowledgments"] == done["completed"] == 2
    assert done["by_guest"] == done["assisted"] == 1
    assert done["desk"] == original["desk"] and done["checkout"] == done["paid"] == done["receipts"] == 0

    print("STEP payment without a patient login", flush=True)
    control("correct")
    for revoke in (True, False):
        delivery = issue("Send payment link", "payment")
        money = open_guest_message(browser, "payment", delivery)
        press(money, "View permitted amount")
        body = money.locator("main").inner_text()
        assert "USD 12.75" in body and "Visit share" in body and "Use main entrance" not in body
        if revoke:
            detail()
            press(staff, "Revoke payment link")
            notice(staff, "Link revoked")
            press(money, "Refresh", 403)
            assert control("status")["checkout"] == 0
    assert control("repeat-published-values")["checkout"] == 0
    retry = resume_before_submit(money, "Pay now", "Payment due")
    press(money, "Pay now")
    notice(money, "Payment pending processor confirmation")
    assert control("status")["checkout"] == 1
    press(retry, "Pay now")
    notice(retry, "Payment pending processor confirmation")
    pending = control("status")
    assert pending["checkout"] == 1 and pending["paid"] == pending["receipts"] == 0
    assert pending["audit_counts"]["guest.checkout.pending"] == 1
    assert control("settle") == control("settle")
    for tab in (money, retry):
        press(tab, "Refresh")
        notice(tab, "No payment due")
        expect(tab.get_by_role("button", name="Pay now", exact=True)).to_have_count(0)
    retry.close()

    print("STEP staff arrival retires pre-visit controls", flush=True)
    desk = staff.context.new_page()
    # Match the staff scheduling test viewport so the lazy session list is rendered.
    desk.set_viewport_size({"width": 1440, "height": 1600})
    desk.set_default_timeout(18000)
    desk_read(desk, done, open_patient=True, can_invite=False)
    with desk.expect_response(ORIGIN + "/api/method/open_practice.registry.api.v1.advance_session") as advanced:
        desk.get_by_role("button", name="Mark available", exact=True).click()
    assert advanced.value.status == 200
    detail()
    for label in ("Send arrival link", "Record assisted acknowledgment"):
        expect(staff.get_by_role("button", name=label, exact=True)).to_have_count(0)
    press(revised, "Refresh", 403, touch=True)
    final = control("status")
    assert final["desk"][0][1] == "available" and final["desk"][0][3:] == done["desk"][0][3:]
    assert final["linked"] == final["history"] == final["visits"] == 1
    assert final["acknowledgments"] == 2 and final["assisted"] == final["by_guest"] == 1
    assert final["checkout"] == final["paid"] == final["posted"] == final["receipts"] == 1
    assert final["unread"] == 0 and final["inbox"] == 5
    if "mailpit" in final:
        assert final["mailpit"] == dict(messages=3, reads=6)
        assert final["guest_delivery"] == dict(visit_emails=3, payment_texts=2, text_reads=4)
    assert final["account_free"] and final["anchor"] > final["initial_anchor"]
    assert "portal_patient" not in final["viewers"] and final["viewers"]["portal_guest"] == 5
    # Resuming and submitting the second form add two reads per task.
    # Each payment tab also reads the confirmed outcome.
    assert final["disclosures"]["portal_guest_visit"] == 8
    assert final["disclosures"]["portal_guest_payment"] == 7
    assert final["audit_counts"]["processor.payment.posted"] == 1
    return dict(counts=final, pages=dict(traffic), tls="1.3", independent_guest=True, callbacks=2,
                changed_instructions=True, available=True, revoked_both=True, external_messages=0,
                unchanged_publications=2, second_tab_retries=dict(acknowledgment=1, checkout=1, paid_views=2))


def facility_assignment(browser, other):
    """Use one Keycloak session across the practice's grant and withdrawal."""
    facility = session(browser, "synthetic.facility@registry.test", mobile=True, status=403)
    assert facility.get_by_role("button").count() == 0
    print("STEP facility unassigned, adding one synthetic site membership", flush=True)
    assert control("grant-facility")
    home(other, 403)
    check(facility, facility.reload())
    expect(facility.get_by_role("heading", name="North ALF roster")).to_be_visible()
    expect(facility.get_by_role("listitem")).to_have_text(["Synthetic North"])
    assert facility.locator("form,button,input").count() == 0
    content = facility.locator("body").inner_text()
    assert not any(term in content for term in ("USD", "Check in", "Receipt", "Invite to portal", "Visit share"))
    assert control("withdraw-facility")
    check(facility, facility.reload(), 403)
    expect(facility.get_by_text("Synthetic North")).to_have_count(0)
    print("STEP facility roster limited to North ALF and denied on withdrawal", flush=True)
    return dict(unassigned=403, assigned=200, residents=1, other_practice=403, withdrawn=403)


def exercise(browser, *, patient_first=False, installed=False):
    print("STEP Frappe staff, patient and other-practice sessions", flush=True)
    staff = session(browser, "synthetic.registrar@registry.test")
    patient = session(browser, "synthetic.portal@registry.test", mobile=True)
    other = session(browser, "synthetic.other-registrar@registry.test", status=403)
    assert other.get_by_role("button").count() == 0
    facility = facility_assignment(browser, other) if KEYCLOAK else None
    reference = originate(staff)
    assert control("withdraw")["access"] == 0
    home(staff, 403)
    control("restore")
    home(staff)
    print("STEP invitation, undelivered rollback and committed inbox after response loss", flush=True)
    press(staff, "Invite to portal")
    press(staff, "Confirm invitation")
    control("before")
    press(staff, "Dispatch invitation", 503)
    assert control("status")["inbox"] == 0
    home(staff)
    press(staff, "Invite to portal")
    press(staff, "Confirm invitation")
    control("after")
    press(staff, "Dispatch invitation", 503)
    state = control("status")
    assert state["inbox"] == state["unread"] == 1
    invitation = receive("email")
    home(staff)
    assert "Invitation · sent" in staff.locator("main").inner_text()
    press(patient, "Sign in with Keycloak", touch=True)
    patient.get_by_label("Invitation", exact=True).fill(invitation)
    press(patient, "Present invitation", touch=True)
    proof = patient.locator("output").inner_text()
    assert proof and control("status")["pending"] == 1
    press(patient, "Open my record", 403, touch=True)
    assert control("status")["access"] == 0
    press(staff, "Patient details")
    staff.get_by_label("Verification reference").fill(proof)
    staff.get_by_label("Identity verified in person").check()
    press(staff, "Activate access")
    notice(staff, "Access activated")
    home(patient)
    press(patient, "Open my record", touch=True)
    assert "Visit share" in patient.locator("main").inner_text()
    assert control("status")["access"] == 1

    help_checks = visit_help(patient, installed=installed)
    if installed and KEYCLOAK:
        help_checks["return_after_exit"] = revisit_after_exit(patient, touch=patient_first)
    schedule = exercise_desk(staff, patient, reference)
    with patient.expect_download() as calendar:
        patient.get_by_role("button", name="Download calendar entry").tap()
    payload = calendar.value.path().read_bytes()
    assert payload.count(b"BEGIN:VEVENT") == 1 and b"Visit share" not in payload and b"Check in" not in payload
    calendar.value.delete()

    billing = exercise_billing(browser, staff, patient)
    earlier = patient.context.new_page()
    home(earlier)
    check_visit_task(earlier, done=False)
    print("STEP held delivery, access disabled and independent guest tasks", flush=True)
    control("hold")
    press(staff, "Patient details")
    control("before")
    press(staff, "Send payment link", 503)
    state = control("status")
    assert "staff.guest_payment.held" not in state["audit_counts"]
    assert state["held"] == state["holds"] == state["unread"] == 0
    home(staff)
    press(staff, "Patient details")
    control("after")
    press(staff, "Send payment link", 503)
    held = control("status")
    assert held["audit_counts"]["staff.guest_payment.held"] == 1
    assert held["holds"] == held["held"] == 1 and held["unread"] == 0
    assert held["anchor"] > state["anchor"]
    control("lift")
    control("disable")
    home(patient, 403)
    home(staff)
    press(staff, "Patient details")
    press(staff, "Send arrival link")
    visit = receive("visit")
    press(staff, "Patient details")
    press(staff, "Send payment link")
    payment = receive("payment")
    guest = session(browser, mobile=True)
    expect(guest.get_by_role("link", name="Open HealthLinc")).to_have_count(0)
    guest.get_by_label("Visit link").fill(visit)
    press(guest, "See arrival instructions", touch=True)
    assert "Check in" in guest.locator("main").inner_text()
    assert "Visit share" not in guest.locator("body").inner_text()
    control("after")
    press(guest, "Acknowledge", 503, touch=True)
    home(guest)
    press(guest, "Resume previous task", touch=True)
    press(guest, "Refresh", touch=True)
    notice(guest, "Already acknowledged")
    assert control("status")["acknowledgments"] == 1

    print("STEP payment rollback, pending readback, duplicate event and receipt", flush=True)
    money = session(browser)
    money.get_by_label("Payment link").fill(payment)
    press(money, "View permitted amount")
    assert "USD 12.75" in money.locator("main").inner_text()
    assert "Check in" not in money.locator("body").inner_text()
    initiator = "patient" if patient_first else "guest"
    if patient_first:
        control("enable")
        home(patient)
    payer = patient if patient_first else money
    prior = control("before")["disclosures"]
    press(payer, "Pay now", 503, touch=patient_first)
    reverted = control("status")
    assert reverted["disclosures"] == prior
    assert reverted["checkout"] == 0
    assert not any(key.endswith(".checkout.pending") for key in reverted["audit_counts"])
    home(payer)
    if not patient_first:
        press(payer, "Resume previous task")
    control("after")
    press(payer, "Pay now", 503, touch=patient_first)
    home(payer)
    if not patient_first:
        press(payer, "Resume previous task")
    state = control("status")
    checkout_event = initiator + ".checkout.pending"
    assert state["audit_counts"][checkout_event] == 1
    assert "processor.payment.posted" not in state["audit_counts"]
    assert state["checkout"] == 1 and state["paid"] == state["receipts"] == 0
    if patient_first:
        control("disable")
    press(money, "Refresh")
    notice(money, "Awaiting confirmation")
    if not patient_first:
        control("enable")
        home(patient)
    view = patient.locator("main").inner_text()
    assert "Awaiting confirmation" in view and "USD 12.75" in view and "Download Receipt" not in view
    retry = money if patient_first else patient
    press(retry, "Pay now", touch=not patient_first)
    notice(retry, "Payment pending processor confirmation")
    after_retry = control("status" if patient_first else "disable")
    assert after_retry["checkout"] == 1 and after_retry["paid"] == after_retry["receipts"] == 0
    attempts = {k: n for k, n in after_retry["audit_counts"].items() if k.endswith(".checkout.pending")}
    assert attempts == {checkout_event: 1}
    billing.update(shared_checkout=True, awaiting_confirmation=True, initiated_by=initiator)
    settled = control("settle")
    assert settled == control("settle")
    assert settled["audit_counts"]["processor.payment.posted"] == 1
    assert settled["audit_counts"][checkout_event] == 1
    press(money, "Refresh")
    notice(money, "No payment due")
    assert money.get_by_role("button", name="Pay now").count() == 0
    control("enable")
    home(patient)
    view = patient.locator("main").inner_text()
    assert "USD 0.00" in view and "Balance unavailable" not in view and "Awaiting confirmation" not in view
    assert "Pay now" not in view and "USD 88.44" not in view
    statement(patient, b"Corrected USD 12.75")
    with patient.expect_download() as download:
        patient.get_by_role("button", name="Download Receipt").tap()
    assert download.value.path().read_bytes() == b"Paid USD 12.75"
    download.value.delete()
    check_visit_task(patient, done=True, touch=True)
    press(earlier, "Acknowledge arrival instructions", touch=True)
    notice(earlier, "Acknowledged")
    expect(earlier.get_by_role("status")).to_have_attribute("aria-live", "polite")
    check_visit_task(earlier, done=True)
    earlier.close()
    home(patient)
    repeated = control("status")
    assert repeated["audit_counts"]["guest.instructions.completed"] == 1
    assert repeated["acknowledgments"] == repeated["completed"] == repeated["by_guest"] == 1
    help_checks.update(acknowledgment_preserved=True, polite_status=True)
    schedule.update(compete(staff, patient))
    check_visit_task(patient, done=False, touch=True)
    help_checks.update(task_link=True, guest_completion_visible=True, moved_task_due=True)
    print("STEP moved visit retires old arrival link and requires fresh acknowledgment", flush=True)
    press(guest, "Refresh", 403, touch=True)
    assert control("status")["acknowledgments"] == 1
    press(staff, "Patient details")
    press(staff, "Send arrival link")
    with guest.expect_navigation(wait_until="domcontentloaded") as recovery:
        guest.get_by_role("link", name="Return to portal").tap()
    check(guest, recovery.value, 200)
    current = guest
    current.get_by_label("Visit link").fill(receive("visit"))
    press(current, "See arrival instructions", touch=True)
    press(current, "Refresh", touch=True)
    notice(current, "Acknowledgment needed")
    press(staff, "Patient details")
    press(staff, "Revoke access")
    home(patient, 403)
    practice_help(patient, link=False)
    with patient.expect_navigation(wait_until="domcontentloaded") as recovery:
        patient.get_by_role("link", name="Return to portal").tap()
    check(patient, recovery.value, 200)
    expect(patient.get_by_role("button", name="Sign in with Keycloak")).to_be_visible()
    help_checks.update(denied_help=True)
    press(current, "Acknowledge", touch=True)
    press(current, "Refresh", touch=True)
    notice(current, "Already acknowledged")
    schedule.update(expired_after_move=403, fresh_ack_required=True)
    final = control("status")
    assert final["anchor"] > final["initial_anchor"]
    assert final["inbox"] == 5 and final["unread"] == final["access"] == final["pending"] == 0
    assert final["completed"] == final["acknowledgments"] == 2
    assert final["checkout"] == final["paid"] == final["posted"] == final["receipts"] == 1
    assert final["documents"] == 5 and final["reads"] == 5
    assert final["issued"] == {"first": billing["original"], "corrected": billing["corrected"]}
    billing.update(authorized_zero=True, receipt_after_confirmation=True, issued_history_preserved=True)
    invitations = exercise_invitations(browser, staff, final, patient)
    invitations.update(same_browser_recovery=True)
    journal = invitations["flutter"]["final"]
    if KEYCLOAK:
        assert journal["viewers"]["portal_facility"] == journal["disclosures"]["portal_facility_roster"] == 1
    assert journal["viewers"]["portal_patient"] == 2
    assert journal["viewers"]["portal_guest"] >= 2
    for kind in ("portal_staff_list", "portal_staff_detail", "portal_invitation"):
        assert journal["disclosures"][kind] > 0
    events = journal["audit_counts"]
    assert events["staff.access.revoked"] == events["staff.identity.verified"] == 2
    assert events["staff.guest_visit.issued"] == events["guest.instructions.completed"] == 2
    assert events["patient.calendar.download"] == events["patient.document.Receipt"] == 1
    assert events["patient.document.Statement"] == 4
    assert events["patient.appointment.confirmed"] == 3
    assert events["guest.visit.read"] >= 2 and events["guest.payment.read"] >= 2
    assert sum(events.values()) == invitations["flutter"]["final"]["rows"]
    return dict(visit_help=help_checks, schedule=schedule, billing=billing, counts=final, facility=facility,
                invitations=invitations, pages=dict(traffic), delivery_replays=11, callbacks=2,
                tls="1.3", page_headers=["no-store", "same-origin", "nosniff", "DENY", "CSP"],
                normal_login=True, synthetic_healthlinc=True, mobile_touch=True,
                keyboard=True, booking_cancel_review=True, calendar=True, receipt_download=True, withheld_before_verification=True,
                other_practice_denied=True, disabled_protected_denied=True, revoked_protected_denied=True,
                independent_guest=True, pending_then_paid=True, external_messages=0)


def independent_verification(verifier, proof):
    def prepare():
        home(verifier)
        main = verifier.locator("main")
        assert main.get_by_role("heading", name="Test", exact=True).count() == 1
        assert main.get_by_role("button").all_inner_texts() == ["Activate access"]
        assert "Invitation" not in main.inner_text() and "@" not in main.inner_text()
        verifier.get_by_label("Verification reference").fill(proof)
        verifier.get_by_label("Identity verified in person").check()

    print("STEP independent verifier loses approval with a pending patient", flush=True)
    home(verifier, 403)
    assert control("grant-verifier")
    prepare()
    assert control("withdraw-verifier")
    press(verifier, "Activate access", 403)
    held = control("status")
    assert held["verified"] == held["access"] == 0 and held["pending"] == 1
    assert control("grant-verifier")
    prepare()
    press(verifier, "Activate access")
    notice(verifier, "Access activated")
    assert "No pending verifications" in verifier.locator("main").inner_text()
    assert control("withdraw-verifier")
    home(verifier, 403)
    accepted = control("status")
    assert accepted["access"] == accepted["independent_proofs"] == 1 and accepted["pending"] == 0
    assert accepted["disclosures"]["portal_verification"] == 2
    print("STEP independent verification recorded once without invitation authority", flush=True)


def verified_clinic_booking(browser, *, verifier=None):
    staff = session(browser, "synthetic.registrar@registry.test")
    patient = session(browser, "synthetic.portal@registry.test", mobile=True)
    print("STEP activate synthetic patient and book a clinic visit", flush=True)
    press(staff, "Invite to portal")
    press(staff, "Confirm invitation")
    press(staff, "Dispatch invitation")
    invitation = receive("email")
    home(staff)
    assert "Invitation · sent" in staff.locator("main").inner_text()
    press(patient, "Sign in with Keycloak", touch=True)
    patient.get_by_label("Invitation", exact=True).fill(invitation)
    press(patient, "Present invitation", touch=True)
    proof = patient.locator("output").inner_text()
    assert proof and control("status")["pending"] == 1
    press(patient, "Open my record", 403, touch=True)
    assert control("status")["access"] == 0
    if verifier is not None:
        independent_verification(verifier, proof)
    else:
        press(staff, "Patient details")
        staff.get_by_label("Verification reference").fill(proof)
        staff.get_by_label("Identity verified in person").check()
        press(staff, "Activate access")
        notice(staff, "Access activated")
    home(patient)
    press(patient, "Open my record", touch=True)
    assert "Visit share" in patient.locator("main").inner_text()
    assert control("status")["access"] == 1

    def choice():
        return patient.get_by_role("button", name=re.compile("^Book .*10:00 .*Demo clinic$")).inner_text()

    def visit(slot):
        return patient.locator("section").filter(has_text=re.compile(r"^"+r"\d{4}-\d{2}-\d{2} "+slot)).filter(has_text="Status")

    press(patient, choice(), touch=True)
    notice(patient, "Appointment confirmed")
    booked = control("status")
    original, = booked["desk"]
    assert original[:3] == ["10:00", "scheduled", "confirmed"] and original[-1]
    return staff, patient, visit, original


def move_clinic_booking(patient, visit, original):
    move = visit("10:00").get_by_role("button", name=re.compile("^Move to .*11:00 ")).inner_text()
    press(patient, move, within=visit("10:00"), touch=True)
    notice(patient, "Appointment confirmed")
    moved = control("status")
    assert moved["audit_counts"]["patient.appointment.confirmed"] == 2
    assert moved["visits"] == 1 and moved["history"] == 2
    old, new = moved["desk"]
    assert old == ["10:00", "cancelled", None, original[3], None]
    assert new[:3] == ["11:00", "scheduled", "confirmed"] and new[-1] == original[-1]
    assert new[3] != old[3]
    return moved


def exercise_delivery_timeout(browser):
    """Lose the isolated handoff after writing to the transactional inbox."""
    staff = session(browser, "synthetic.registrar@registry.test")
    print("STEP invitation timeout from patient details", flush=True)
    press(staff, "Patient details")
    press(staff, "Invite to portal")
    press(staff, "Confirm invitation")
    control("delivery-timeout")
    press(staff, "Dispatch invitation", 403)
    home(staff)
    assert "Invitation · stopped" in staff.locator("main").inner_text()
    failed = control("status")
    assert failed["stopped"] == 1 and failed["inbox"] == failed["sent_email"] == 0

    print("STEP invitation timeout from Flutter search", flush=True)
    _, listing, _, _, check_status, action = invitation_controls(staff)
    desk_read(listing, failed, open_patient=True, search_only=True)
    check_status(listing, "stopped")
    action(listing, "Invite to portal", "preview", "preview")
    action(listing, "Confirm invitation", "confirm", "confirmed")
    control("delivery-timeout")
    result = action(listing, "Dispatch invitation", "dispatch", "stopped")
    assert result["held"] and result["assist"] and not result["revoke"]
    expect(listing.get_by_role("button", name="Dispatch invitation")).to_have_count(0)
    denied = control("status")
    assert denied["stopped"] == 2 and denied["pending"] == denied["access"] == 0
    assert denied["inbox"] == denied["unread"] == denied["sent_email"] == 0
    desk_read(listing, denied, open_patient=True, search_only=True)
    check_status(listing, "stopped")

    print("STEP fresh assisted confirmation and practice verification", flush=True)
    home(staff)
    press(staff, "Patient details")
    press(staff, "Assist in person")
    press(staff, "Confirm invitation")
    press(staff, "Dispatch invitation")
    patient = session(browser, "synthetic.portal@registry.test", mobile=True)
    if KEYCLOAK:
        before = control("hold-view")
        keycloak_login(patient, touch=True, hold_view=True)
        assert control("view-count") == before
        waiting = control("status")
        assert waiting["access"] == waiting["pending"] == 0
        keycloak_login(patient, touch=True, retry=True)
        assert control("view-count") == before + 1
        assert control("status")["access"] == 0
        print("STEP patient view rolled back and fresh sign-in still needs verification", flush=True)
    else:
        press(patient, "Sign in with Keycloak", touch=True)
    patient.get_by_label("Invitation", exact=True).fill(assisted_invitation())
    press(patient, "Present invitation", touch=True)
    proof = patient.locator("output").inner_text()
    assert proof and control("status")["pending"] == 1
    press(patient, "Open my record", 403, touch=True)
    assert control("status")["access"] == 0
    home(staff)
    press(staff, "Patient details")
    staff.get_by_label("Verification reference").fill(proof)
    staff.get_by_label("Identity verified in person").check()
    press(staff, "Activate access")
    notice(staff, "Access activated")
    home(patient)
    press(patient, "Open my record", touch=True)
    assert "Visit share" in patient.locator("main").inner_text()
    final = control("status")
    assert final["inbox"] == final["sent_email"] == final["waiting"] == final["pending"] == 0
    assert final["verified"] == final["access"] == final["in_person"] == 1
    assert final["invite_audit"]["email"] == dict(preview=2, confirmed=2, stopped=2, sent=0)
    assert final["invite_audit"]["assisted"] == dict(preview=1, confirmed=1, stopped=0, sent=1)
    return dict(counts=final, pages=dict(traffic), failed_handoffs=2, recovered=True,
                view_retry=KEYCLOAK,
                tls="1.3", external_messages=0, callbacks=0)


def exercise_idle(browser, *, default_interval=False):
    """Check inactivity on a disposable site with real elapsed time."""
    from time import sleep, time

    def open_record():
        page = session(browser, "synthetic.portal@registry.test", mobile=True)
        press(page, "Sign in with Keycloak", touch=True)
        press(page, "Open my record", touch=True)
        assert "Visit share" in page.locator("main").inner_text()
        return page

    staff, patient, visit, original = verified_clinic_booking(browser)
    home(staff)
    press(staff, "Patient details")
    press(staff, "Send arrival link")
    arrival = receive("visit")
    press(staff, "Patient details")
    press(staff, "Send payment link")
    pay = receive("payment")
    guest = session(browser, mobile=True)
    guest.get_by_label("Visit link").fill(arrival)
    press(guest, "See arrival instructions", touch=True)
    money = session(browser)
    money.get_by_label("Payment link").fill(pay)
    press(money, "View permitted amount")
    assert "Check in" in guest.locator("main").inner_text()
    balance = money.locator("main").inner_text()
    assert "USD 15.40" in balance and balance.count("USD") == 1 and "88.44" not in balance

    download = open_record()
    active = open_record()
    home(staff)
    press(patient, "Refresh my record", touch=True)
    expect(staff.get_by_role("button", name="Patient details")).to_be_visible()
    expect(patient.get_by_role("button", name="Acknowledge arrival instructions")).to_be_visible()
    expect(download.get_by_role("button", name="Download calendar entry")).to_be_visible()
    received = []
    download.on("download", lambda _: received.append(True))
    duration = control("idle-seconds")
    print("STEP idle policy in seconds", duration, flush=True)
    assert duration == (900 if default_interval else 60)
    if default_interval:
        expect(guest.get_by_role("button", name="Acknowledge", exact=True)).to_be_visible()
        expect(money.get_by_role("button", name="Refresh", exact=True)).to_be_visible()
    started, wall = monotonic(), time()

    def elapsed():
        return min(monotonic() - started, time() - wall)

    def wait_until(deadline):
        while elapsed() < deadline:
            assert monotonic() - started < deadline + 20
            sleep(min(0.25, max(0, deadline - elapsed())))

    # With the standard interval, both the Frappe and the guest views expire.
    refresh_at = 540 if default_interval else 39
    print("STEP idle views waiting for active patient refresh at", refresh_at, flush=True)
    wait_until(refresh_at)
    press(active, "Refresh my record", touch=True)
    assert "Visit share" in active.locator("main").inner_text()
    refreshed = int(elapsed())
    assert refresh_at <= refreshed < duration
    print("STEP active patient refreshed after", refreshed, flush=True)
    before = control("status")
    assert before["acknowledgments"] == before["checkout"] == 0
    assert before["desk"] == [original] and before["access"] == 1
    wait_until(duration + 3)
    expired = int(elapsed())
    print("STEP idle staff read, patient acknowledgment and calendar download", flush=True)
    press(staff, "Patient details", 403)
    press(patient, "Acknowledge arrival instructions", 403, touch=True)
    press(download, "Download calendar entry", 403, touch=True)
    expired_pages = [staff, patient, download]
    if default_interval:
        press(guest, "Acknowledge", 403, touch=True)
        press(money, "Refresh", 403)
        expired_pages.extend([guest, money])
    print("STEP denied inactive actions", len(expired_pages), flush=True)
    for page in expired_pages:
        home(page)
        expect(page.get_by_role("button", name="See arrival instructions")).to_be_visible()
        expect(page.get_by_role("button", name="View permitted amount")).to_be_visible()
        assert not any(term in page.locator("main").inner_text()
                       for term in ("Check in", "Visit share", "10:00", "Patient details", "USD"))
    after = control("status")
    assert not received
    for key in ("anchor", "disclosures", "audit_counts", "desk", "history", "access", "acknowledgments",
                "checkout", "posted", "paid", "receipts", "inbox", "unread"):
        assert before[key] == after[key], key

    print("STEP active patient and independent guest tasks after the original deadline", flush=True)
    assert elapsed() - refreshed < duration
    press(active, "Refresh my record", touch=True)
    assert "10:00" in active.locator("main").inner_text()
    if default_interval:
        # An expired view and the visit or payment link have different lifetimes.
        guest.get_by_label("Visit link").fill(arrival)
        press(guest, "See arrival instructions", touch=True)
        money.get_by_label("Payment link").fill(pay)
        press(money, "View permitted amount")
        assert control("idle-seconds") == duration
    press(guest, "Refresh", touch=True)
    notice(guest, "Acknowledgment needed")
    press(guest, "Acknowledge", touch=True)
    press(money, "Refresh")
    balance = money.locator("main").inner_text()
    assert "USD 15.40" in balance and balance.count("USD") == 1 and "88.44" not in balance
    assert "Check in" not in money.locator("main").inner_text()
    assert "USD" not in guest.locator("main").inner_text()
    restored = open_record()
    assert "10:00" in restored.locator("main").inner_text()
    fresh_staff = session(browser, "synthetic.registrar@registry.test")
    press(fresh_staff, "Patient details")
    expect(fresh_staff.get_by_role("button", name="Revoke access")).to_be_visible()
    final = control("status")
    assert final["desk"] == [original] and final["access"] == 1 and final["history"] == 1
    assert final["acknowledgments"] == final["by_guest"] == 1
    assert final["checkout"] == final["paid"] == final["receipts"] == 0
    assert final["sent_email"] == 1 and final["anchor"] > after["anchor"]
    return dict(counts=final, pages=dict(traffic), idle_seconds=duration, refresh_at=refreshed, checked_at=expired,
                staff_read_denied=True, patient_write_denied=True, download_denied=True, downloads=len(received),
                protected_unchanged=True, anchor_before=before["anchor"], anchor_after=after["anchor"],
                active_continued=True, guest_acknowledged=True, guest_payment_available=True, fresh_access=True,
                inactive_denials=len(expired_pages), guest_views_expired=default_interval,
                tls="1.3", external_messages=0, callbacks=0)


def exercise_without_healthlinc(browser):
    """Missing and invalid destinations leave the practice usable."""
    staff, patient, visit, original = verified_clinic_booking(browser)
    practice_help(patient, link=False)
    press(patient, "Refresh my record", touch=True)
    assert "Check in" in patient.locator("main").inner_text()
    moved = move_clinic_booking(patient, visit, original)
    practice_help(patient, link=False)
    press(patient, "Refresh my record", touch=True)
    assert "11:00" in patient.locator("main").inner_text()
    expect(patient.get_by_role("link", name="Open HealthLinc")).to_have_count(0)
    final = control("status")
    assert final["desk"] == moved["desk"] and final["access"] == 1
    assert final["checkout"] == final["paid"] == final["receipts"] == 0
    return dict(counts=final, pages=dict(traffic), practice_help=True, healthlinc=False,
                moved_same_thread=True, tls="1.3", external_messages=0, callbacks=0)


def check_clinic_event(payload, day, slot):
    """Compare a downloaded event to the synthetic Desk schedule, independently of the renderer."""
    lines = payload.decode("utf-8").split("\r\n")
    assert lines[:2] == ["BEGIN:VCALENDAR", "VERSION:2.0"]
    assert lines[2].startswith("PRODID:") and lines[3] == "BEGIN:VEVENT"
    assert lines[-3:] == ["END:VEVENT", "END:VCALENDAR", ""]
    # All fields in the short, public clinic fixture fit on a single line.
    fields = dict(line.split(":", 1) for line in lines[4:-3])
    assert len(fields) == len(lines[4:-3])
    assert fields.keys() == {"UID", "DTSTAMP", "DTSTART", "DTEND", "SUMMARY", "DESCRIPTION", "LOCATION"}
    assert fields["SUMMARY"] == "Appointment" and fields["LOCATION"] == "Demo clinic"
    assert fields["DESCRIPTION"] == f"Appointment time {day} {slot} (America/Denver)"
    assert re.fullmatch(r"\d{8}T\d{6}Z", fields["DTSTAMP"])
    local = datetime.fromisoformat(f"{day}T{slot}").replace(tzinfo=ZoneInfo("America/Denver"))
    start = local.astimezone(timezone.utc)
    assert fields["DTSTART"] == start.strftime("%Y%m%dT%H%M%SZ")
    assert fields["DTEND"] == (start + timedelta(minutes=15)).strftime("%Y%m%dT%H%M%SZ")
    uid = UUID(fields["UID"])
    assert uid.version == 4
    return uid


def clinic_download(patient, row, day, slot, *, touch):
    button = row.get_by_role("button", name="Download calendar entry", exact=True)
    with patient.expect_download() as pending:
        if touch:
            button.tap()
        else:
            button.focus()
            button.press("Enter")
    download = pending.value
    try:
        assert download.suggested_filename == "appointment.ics"
        return check_clinic_event(download.path().read_bytes(), day, slot)
    finally:
        download.delete()


def exercise_cancellation(browser):
    """A later cancellation on the same visit must require a fresh staff decision."""
    staff, patient, visit, original = verified_clinic_booking(browser)

    day = control("status")["day"]
    print("STEP compare the clinic calendar on keyboard and touch with the Desk booking", flush=True)
    uid = clinic_download(patient, visit("10:00"), day, "10:00", touch=False)
    assert clinic_download(patient, visit("10:00"), day, "10:00", touch=True) == uid

    def detail_tab():
        tab = staff.context.new_page()
        home(tab)
        press(tab, "Patient details")
        return tab

    print("STEP keep two staff views of the first request and decline it", flush=True)
    press(patient, "Request cancellation", within=visit("10:00"), touch=True)
    notice(patient, "Cancellation pending staff review")
    stale_approve, stale_decline = detail_tab(), detail_tab()
    press(staff, "Patient details")
    press(staff, "Decline cancellation")
    notice(staff, "Cancellation reviewed")
    press(patient, "Refresh my record", touch=True)
    assert "Status · confirmed" in visit("10:00").inner_text()
    moved = move_clinic_booking(patient, visit, original)

    assert moved["day"] == day
    assert clinic_download(patient, visit("11:00"), day, "11:00", touch=True) == uid
    print("STEP request cancellation of the replacement and submit both old forms", flush=True)
    press(patient, "Request cancellation", within=visit("11:00"), touch=True)
    notice(patient, "Cancellation pending staff review")
    pending = control("status")
    assert pending["desk"][0] == moved["desk"][0]
    assert pending["desk"][1] == ["11:00", "scheduled", "pending", *moved["desk"][1][3:]]
    assert pending["audit_counts"]["patient.cancel.pending"] == 2
    assert pending["audit_counts"]["staff.cancel.declined"] == 1
    for tab, label in ((stale_approve, "Approve cancellation"), (stale_decline, "Decline cancellation")):
        press(tab, label)
        notice(tab, "This cancellation request has changed. Review the current appointment.")
        assert "11:00" in tab.locator("main").inner_text()
        current = control("status")
        assert current["desk"] == pending["desk"] and current["audit_counts"] == pending["audit_counts"]
        assert current["cancellations"] == current["no_fee"] == 0
    press(patient, "Refresh my record", touch=True)
    assert "Cancellation pending staff review" in patient.locator("main").inner_text()

    assert clinic_download(patient, visit("11:00"), day, "11:00", touch=False) == uid
    earlier = patient.context.new_page()
    home(earlier)
    expect(earlier.get_by_role("button", name="Download calendar entry")).to_be_visible()

    print("STEP interrupt current approval after commit and retry from the other current view", flush=True)
    control("after")
    press(stale_approve, "Approve cancellation", 503)
    approved = control("status")
    assert approved["cancellations"] == approved["no_fee"] == 1
    assert approved["desk"][1] == ["11:00", "cancelled", "cancelled", *pending["desk"][1][3:]]
    assert approved["audit_counts"]["staff.cancel.cancelled"] == 1
    press(stale_decline, "Approve cancellation")
    notice(stale_decline, "This cancellation request has changed. Review the current appointment.")
    assert not stale_decline.get_by_role("button", name="Approve cancellation").count()
    print("STEP check the pending view after staff approve cancellation", flush=True)
    unexpected = []
    earlier.on("download", lambda _: unexpected.append(True))
    press(earlier, "Download calendar entry", 403)
    assert not unexpected
    earlier.close()
    press(patient, "Refresh my record", touch=True)
    assert "No confirmed upcoming visit" in patient.locator("main").inner_text()
    assert "Status · cancelled" in visit("11:00").inner_text()
    assert patient.get_by_role("button", name=re.compile("^Book .*11:00 ")).count() == 1
    final = control("status")
    assert not patient.get_by_role("button", name="Download calendar entry").count()
    assert final["audit_counts"]["patient.calendar.download"] == final["disclosures"]["portal_calendar"] == 4
    assert final["desk"] == approved["desk"] and final["audit_counts"] == approved["audit_counts"]
    assert final["cancellations"] == final["no_fee"] == final["visits"] == 1 and final["history"] == 2
    assert final["checkout"] == final["paid"] == final["receipts"] == 0
    return dict(counts=final, calendar=dict(exports=4, stable_uid=True, moved=True, pending=True,
                                            refused_after_approval=True, keyboard=True, touch=True),
                old_approval_held=True, old_decline_held=True, approval_replayed=True,
                capacity_restored=True, pages=dict(traffic), tls="1.3", external_messages=0, callbacks=0)


def registry_api(desk, statuses):
    def api(method, request, expected=200, fault=None, *, key=None):
        status, cache, body = desk.evaluate("""async ([method, request, key]) => {
            const csrf = document.querySelector('meta[name="registry-csrf"]').content;
            const path = method === 'portal_invitation'
                ? '/api/method/open_practice.patient_portal.staff.invitation_v1'
                : '/api/method/open_practice.registry.api.v1.' + method;
            const response = await fetch(path, {
                method:'POST', headers:{'Content-Type':'application/json', 'X-Frappe-CSRF-Token':csrf,
                    'Cache-Control':'no-store', ...(key ? {'Idempotency-Key':key} : {})},
                body:JSON.stringify({request})
            });
            const body = await response.json().catch(() => ({}));
            return [response.status, response.headers.get('cache-control'), body.message || {}];
        }""", [method, request, key])
        if status != expected:
            print("STEP unexpected Desk status", method, status, expected, flush=True)
        assert status == expected and "no-store" in cache.lower() and body["request_id"]
        statuses[str(status)] += 1
        if fault:
            if body.get("code") != fault:
                print("STEP unexpected Desk fault", method, status, flush=True)
            assert body["code"] == fault and "result" not in body
            return
        assert body["status"] == "ok"
        return body["result"]

    return api


def check_visit_task(page, *, done, touch=False):
    link = page.get_by_role("link", name=re.compile("^View visit tasks for "))
    expect(link).to_have_attribute("href", "#visit-tasks-1")
    if touch:
        link.tap()
    else:
        link.focus()
        link.press("Enter")
    expect(page.locator("#visit-tasks-1")).to_be_focused()
    expect(page.get_by_text("Arrival instructions acknowledged", exact=True)).to_have_count(int(done))
    button = page.get_by_role("button", name="Acknowledge arrival instructions")
    expect(button).to_have_count(int(not done))
    if not done and not touch:
        page.keyboard.press("Tab")
        expect(button).to_be_focused()
        heading = page.locator("#visit-tasks-1")
        instructions = page.locator("#visit-tasks-1 + p")
        expect(button).to_have_accessible_description(heading.inner_text() + " " + instructions.inner_text())


def check_signed_out_view(page):
    # check() has already verified the two configured telephone destinations.
    expect(page.locator("#practice-help a")).to_have_text(["Call scheduling", "Call billing"])
    expect(page.get_by_role("link", name="Open HealthLinc")).to_have_count(0)
    expect(page.get_by_role("button", name="Sign out", exact=True)).to_have_count(0)
    body = page.locator("body").inner_text()
    assert not any(term in body for term in ("Next appointment", "Visits and history",
                                              "Demo clinic", "Visit share", "Balance", "USD"))


def revisit_after_exit(patient, *, touch):
    """After the companion tab closes, finish sign-out and reopen the same booking."""
    appointment = confirmed_visit(patient)
    expect(patient.get_by_role("link", name="Open HealthLinc")).to_be_visible()
    sign_out_patient(patient, touch=touch)
    keycloak_login(patient, touch=touch)
    expect(patient.get_by_role("button", name="Open my record", exact=True)).to_be_visible()
    assert "Demo clinic" not in patient.locator("main").inner_text()
    press(patient, "Open my record", touch=touch)
    assert confirmed_visit(patient) == appointment
    expect(patient.get_by_role("link", name="Open HealthLinc")).to_be_visible()
    print("STEP same visit restored after local exit, guest reopen and Keycloak exit", flush=True)
    return dict(local_exit=True, guest_reopened=True, keycloak_exit=True,
                same_appointment=True, input="touch" if touch else "keyboard")


def sign_out_patient(page, *, touch):
    """End local access first, then confirm the identity provider exit."""
    exit_button = page.get_by_role("banner").get_by_role("button", name="Sign out", exact=True)
    expect(exit_button).to_be_visible()
    press(page, "Sign out", touch=touch)
    notice(page, "Signed out of openPractice. Keycloak may still be signed in. "
                 "Sign out of Keycloak before sharing this browser.")
    check_signed_out_view(page)
    fresh = page.context.new_page()
    try:
        home(fresh)
        expect(fresh.get_by_role("heading", name="Enter a visit or payment code")).to_be_visible()
        check_signed_out_view(fresh)
    finally:
        fresh.close()
    finish = page.get_by_role("link", name="Finish signing out of Keycloak", exact=True)
    expect(finish).to_be_visible()
    if touch:
        finish.tap()
    else:
        finish.press("Enter")
    page.wait_for_url(KEYCLOAK_SITE + "/realms/portal-test/protocol/openid-connect/logout**")
    confirm = page.locator("#kc-logout")
    expect(confirm).to_be_visible()
    with page.expect_response(LOGIN + "entry") as result:
        if touch:
            confirm.tap()
        else:
            confirm.press("Enter")
    page.wait_for_url(LOGIN + "entry")
    assert result.value.status == 200 and result.value.security_details()["protocol"] == "TLS 1.3"
    expect(page.get_by_role("heading", name="Sign in to openPractice", exact=True)).to_be_visible()
    active_login.pop(page)


def exercise_household(browser):
    """Two adult patients with a shared mailbox and one verified non-self guarantor."""
    verifier = session(browser, "synthetic.concurrent-registrar@registry.test", status=403)
    staff, patient, _, booking = verified_clinic_booking(browser, verifier=verifier)
    practice, office, primary, other, _, _ = control("booking")
    # The shared-mailbox rehearsal starts with the patient acting before any helper.
    earlier = patient.context.new_page()
    home(earlier)
    check_visit_task(earlier, done=False)
    check_visit_task(patient, done=False, touch=True)
    for tab in (patient, earlier):
        press(tab, "Acknowledge arrival instructions", touch=tab is patient)
        notice(tab, "Acknowledged")
        check_visit_task(tab, done=True)
        task = control("status")
        assert task["desk"] == [booking] and task["by_guest"] == 0
        assert task["acknowledgments"] == task["completed"] == 1
        assert task["audit_counts"]["patient.instructions.completed"] == 1
    earlier.close()
    home(patient)
    check_visit_task(patient, done=True, touch=True)
    control("shared")
    statuses = Counter()
    registrar = staff.context.new_page()
    for page in (registrar, verifier):
        assert page.goto(ORIGIN + "/registry-staff").ok
    save, verify = registry_api(registrar, statuses), registry_api(verifier, statuses)
    selected = dict(practice_id=practice, patient_id=primary)
    record = save("read_patient", selected)
    spouse = verify("read_patient", dict(practice_id=practice, patient_id=other))
    assert record["party_id"] != spouse["party_id"]
    print("STEP verify the existing adult spouse and record one guarantor assignment", flush=True)
    common = dict(selected, expected_revision=record["revision"], effective_on=record["facts_as_of"])
    party = spouse["party_id"]
    contact = dict(kind="email", address="registry@example.invalid")
    proof = verify("verify_guarantor_assignment", dict(
        common, relationship="spouse", party_id=party, legal_name=spouse["legal_name"],
        birth_date=spouse["birth_date"], contact=contact, source_ref="synthetic-spouse-evidence",
    ), key="synthetic-spouse-verification")
    existing = dict(party_id=party, evidence_ref=proof["evidence_ref"], contact=contact)
    command = dict(common, action="create", fact_kind="guarantor_assignment",
                   values=dict(relationship="spouse", existing_guarantor=existing))
    saved = save("change_patient_fact", command, key="synthetic-spouse-assignment")
    replay = save("change_patient_fact", command, key="synthetic-spouse-assignment")
    assert saved["fact"]["party_id"] == party and saved["revision"] == replay["revision"]
    assigned = dict(relationship="spouse", party_id=party)
    assert save("read_patient", selected)["guarantor"] == assigned
    assert control("household-billing")["verified_assignment"]

    print("STEP withhold old statement and payment when the projection is withdrawn", flush=True)
    press(patient, "Download Statement", 403, touch=True)
    home(patient)
    view = patient.locator("main").inner_text()
    assert "Balance unavailable. Call billing for help." in view and "USD" not in view
    assert "Download Statement" not in view and "Pay now" not in view and "10:00" in view
    assert "Second guest" not in view and "Restricted" not in view
    second = session(browser, "synthetic.household@registry.test", mobile=True)
    press(second, "Sign in with Keycloak", touch=True)
    press(second, "Open my record", 403, touch=True)
    home(second)

    def second_row():
        home(staff)
        return staff.locator("section").filter(has=staff.get_by_role("heading", name="Second guest", exact=True))

    print("STEP separately verify the second portal patient at the shared address", flush=True)
    scope = dict(practice_id=practice, office_id=office, patient_id=other)

    def invitation(api, action="status", previous=None, status=200):
        payload = dict(scope, action=action)
        if previous:
            payload["revision"] = previous["revision"]
        fault = {404: "not_found", 409: "stale_revision"}.get(status)
        return api("portal_invitation", payload, status, fault)

    invitation(verify, status=404)
    assert control("grant-issuer")
    empty = invitation(verify)
    assert empty["state"] == "none"
    preview = invitation(verify, "preview", empty)
    assert preview["state"] == "preview" and preview["masked"] == "r***@example.invalid"
    assert not preview["revoke"]
    observed = invitation(save)
    assert observed["state"] == "preview" and observed["revision"] != preview["revision"]
    invitation(save, "confirm", preview, 409)
    invitation(save, "confirm", observed, 404)
    assert control("status")["sent_email"] == 1
    confirmed = invitation(verify, "confirm", preview)
    assert confirmed["confirmed"] and confirmed["state"] == "confirmed"
    sent = invitation(verify, "dispatch", confirmed)
    assert sent["state"] == "sent" and invitation(save)["state"] == "sent"
    invitation(verify, "dispatch", confirmed, 409)
    print("STEP second registrar issued once and original registrar saw the result", flush=True)
    second.get_by_label("Invitation", exact=True).fill(receive("email"))
    press(second, "Present invitation", touch=True)
    ticket = second.locator("output").inner_text()
    press(second, "Open my record", 403, touch=True)
    assert control("status")["access"] == 1
    press(staff, "Patient details", within=second_row())
    staff.get_by_label("Verification reference").fill(ticket)
    staff.get_by_label("Identity verified in person").check()
    press(staff, "Activate access")
    home(second)
    press(second, "Open my record", touch=True)
    active = control("status")
    assert active["access"] == active["verified"] == active["sent_email"] == 2
    assert active["independent_proofs"] == 2 and active["disclosures"]["portal_verification"] == 2
    assert active["second_issuer"] == dict(preview=1, confirmed=1, sent=1)
    assert active["second_views"]["issuer"] == 4 and active["second_views"]["observer"] == 2
    assert control("withdraw-issuer")
    invitation(verify, status=404)
    assert verify("read_patient", dict(practice_id=practice, patient_id=other))["party_id"] == party

    def check_second():
        view = second.locator("main").inner_text()
        assert "USD 0.00" in view and "Personal account" in view and view.count("USD") == 1
        assert "No confirmed upcoming visit" in view
        assert not any(x in view for x in ("Download Receipt", "Pay now", "Visit share", "Family statement",
                                            "Restricted", "Download calendar entry", "Awaiting confirmation"))
        statement(second, b"Own USD 0.00")

    check_second()
    print("STEP release one patient share and post the matching payment once", flush=True)
    control("patient-share")
    home(patient)
    view = patient.locator("main").inner_text()
    assert "USD 12.75" in view and view.count("USD") == 1 and "Visit share" in view
    assert "Personal account" not in view and "Family statement" not in view and "Restricted" not in view
    statement(patient, b"Corrected USD 12.75")
    press(patient, "Pay now", touch=True)
    notice(patient, "Payment pending processor confirmation")
    home(second)
    check_second()
    assert control("settle") == control("settle")
    home(second)
    check_second()
    home(patient)
    assert "USD 0.00" in patient.locator("main").inner_text()
    with patient.expect_download() as receipt:
        patient.get_by_role("button", name="Download Receipt", exact=True).tap()
    assert receipt.value.path().read_bytes() == b"Paid USD 12.75"
    receipt.value.delete()

    shared_browser = None
    if KEYCLOAK:
        print("STEP sign out both adults and return on the other browser", flush=True)
        sign_out_patient(patient, touch=True)
        sign_out_patient(second, touch=False)
        assert control("status")["access"] == 2
        patient, second = second, patient
        for page, role in ((patient, "portal"), (second, "household")):
            pending_login[page] = f"synthetic.{role}@registry.test"
            keycloak_login(page, touch=page is second)
            assert "USD" not in page.locator("main").inner_text()
            press(page, "Open my record", touch=page is second)
        expect(patient.get_by_role("button", name="Download Receipt", exact=True)).to_be_visible()
        assert "Personal account" not in patient.locator("main").inner_text()
        check_second()
        shared_browser = dict(local_exits=2, keycloak_exits=2, fresh_records=2)

    print("STEP revoke the guarantor's portal access and retain the registry relationship", flush=True)
    press(staff, "Patient details", within=second_row())
    press(staff, "Revoke access")
    home(second, 403)
    home(patient)
    assert patient.get_by_role("button", name="Download Receipt").count() == 1
    assert save("read_patient", selected)["guarantor"] == assigned
    final = control("status")
    assert final["access"] == 1 and final["desk"] == [booking]
    assert final["acknowledgments"] == final["audit_counts"]["patient.instructions.completed"] == 1
    assert final["checkout"] == final["paid"] == final["posted"] == final["receipts"] == 1
    assert final["viewers"]["portal_patient"] == final["second_views"]["portal_staff_detail"] == 2
    assert final["second_views"]["portal_statement"] == final["second_views"]["portal_record"] == (4 if KEYCLOAK else 3)
    assert final["reads"] == (6 if KEYCLOAK else 5) and final["unread"] == final["pending"] == 0
    return dict(counts=final, pages=dict(traffic), registry=dict(statuses), relationship_retained=True,
                visit_tasks=dict(keyboard=True, touch=True, retry=True, persisted=True),
                shared_browser=shared_browser,
                independent_activation=True, unavailable_and_zero=True, assignment_replayed=True,
                second_issuer=True, withdrawn_issuer_denied=True, withdrawn_verifier_denied=True,
                tls="1.3", external_messages=0, callbacks=2)


def exercise_claim(browser):
    """A portal reschedule must produce just one billable visit in the installed Desk."""
    staff, patient, visit, original = verified_clinic_booking(browser)
    moved = move_clinic_booking(patient, visit, original)
    old, new = moved["desk"]
    practice, office, _, _, day, _ = control("booking")
    print("STEP enable unsigned mock chart for the replacement appointment", flush=True)
    retired, active = control("claim-hold")
    assert [fingerprint(retired), fingerprint(active)] == [old[3], new[3]]
    scope = dict(practice_id=practice, office_id=office)
    selected = dict(scope, appointment_id=active)
    desk = staff.context.new_page()
    assert desk.goto(ORIGIN + "/registry-staff").ok
    statuses = Counter()

    api = registry_api(desk, statuses)

    def replacement():
        row, = api("list_sessions", dict(scope, day=day))["sessions"]
        assert row["appointment_id"] == active and row["stage"] == "wrapped"
        return row

    print("STEP hold cancelled and incomplete visits and require wrap confirmation", flush=True)
    api("prepare_mock_billing", dict(scope, appointment_id=retired), 409, "action_held")
    api("prepare_mock_billing", selected, 409, "action_held")
    stages = ["scheduled", "available", "ready", "started", "ended", "wrapped"]
    for before, after in zip(stages[:-1], stages[1:], strict=True):
        request = dict(selected, stage=before)
        if before == "ended":
            api("advance_session", request, 400, "chart_confirmation_required")
            request["chart_complete"] = True
        result = api("advance_session", request)
        assert result["stage"] == after and result["appointment_id"] == active
    held = replacement()
    assert not held["ready_for_billing"] and not held.get("can_prepare_mock_billing")
    assert held["documentation_hold"]["status"] == "unsigned" and not held.get("billing_case_id")
    api("prepare_mock_billing", selected, 409, "action_held")
    print("STEP finalize mock chart and compare the repeated preparation", flush=True)
    assert control("claim-final")
    ready = replacement()
    assert ready["can_prepare_mock_billing"] and "documentation_hold" not in ready
    first = api("prepare_mock_billing", selected)["billing_case_id"]
    assert first and api("prepare_mock_billing", selected)["billing_case_id"] == first
    print("STEP freeze Meds Rx test claim and replay synthetic 999 and 277CA", flush=True)
    assert control("claim-freeze") == fingerprint(first)
    ledger = control("claim-readback")
    final = control("status")
    assert final["checkout"] == final["paid"] == final["receipts"] == 0
    assert final["desk"] == [old, [new[0], "wrapped", *new[2:]]]
    assert final["audit_counts"] == moved["audit_counts"]
    assert final["anchor"] >= ledger["anchor"] > moved["anchor"]
    return dict(claim=ledger, pages=dict(traffic), registry=dict(statuses), stages=stages,
                history=final["history"], visits=final["visits"], portal_audit=final["audit_counts"],
                held=["cancelled", "scheduled", "unsigned"], duplicate_preparation=False,
                tls="1.3", external_messages=0, callbacks=0, portal_payments=final["paid"])


def native_staff_login(staff, user, path, title):
    """Use the published Work email flow and the one fixed staff callback."""
    username, password = identities[user]
    start = staff.goto(ORIGIN + "/start")
    assert start.status == 200 and start.security_details()["protocol"] == "TLS 1.3"
    assert staff.locator("#existing-password-login").count() == 0
    staff.get_by_label("Work email").fill(user)
    print("STEP native Work email and Next", flush=True)
    with staff.expect_response(KEYCLOAK_SITE + "/realms/portal-test/protocol/openid-connect/auth?**") as first:
        staff.get_by_role("button", name="Next", exact=True).click()
    assert first.value.security_details()["protocol"] == "TLS 1.3"
    if NATIVE_REGISTRARS:
        route, client = login_target(user, SPLIT)
        params = parse_qs(urlsplit(first.value.url).query, keep_blank_values=True)
        assert set(params) == {"client_id", "request_uri"} and params["client_id"] == [client]
        assert len(params["request_uri"]) == 1
        assert params["request_uri"][0].startswith("urn:ietf:params:oauth:request_uri:")
    else:
        route, client = check_destination(first.value.url, user, SPLIT)
    assert route == ORIGIN + "/api/method/open_practice.frappe_keycloak."
    staff.wait_for_url(KEYCLOAK_SITE + "/realms/portal-test/**")
    if NATIVE_REGISTRARS:
        assert staff.locator("#username").input_value() == user
        print("STEP native request reference and prefilled work email verified", flush=True)
    staff.locator("#username").fill(username)
    staff.locator("#password").fill(password)
    with staff.expect_response(lambda r: r.url.startswith(route + "callback?")) as callback:
        staff.locator("#kc-login").click()
    assert callback.value.status in (302, 303) and callback.value.security_details()["protocol"] == "TLS 1.3"
    staff.wait_for_url(ORIGIN + path)
    heading = staff.get_by_role("heading", name=title, exact=True)
    expect(heading).to_be_visible()
    logins[username] += 1
    client_returns[client] += 1


def exercise_native_staff(browser):
    """Keep practice signup and the portal separate on one disposable site."""
    assert KEYCLOAK and SPLIT
    admin = "synthetic.practice-admin@registry.test"
    staff = browser.new_page()
    native_staff_login(staff, admin, "/new-practice", "New Practice")
    heading = staff.get_by_role("heading", name="New Practice", exact=True)
    print("STEP native practice admin opened New Practice", flush=True)

    patient = session(browser, "synthetic.portal@registry.test", mobile=True)
    keycloak_login(patient, touch=True)
    expect(patient.get_by_label("Invitation", exact=True)).to_be_visible()
    press(patient, "Open my record", 403, touch=True)
    assert control("status")["access"] == 0
    print("STEP patient still needs practice verification", flush=True)

    facility = session(browser, "synthetic.facility@registry.test", status=403)
    assert control("grant-facility")
    check(facility, facility.reload())
    expect(facility.get_by_role("heading", name="North ALF roster")).to_be_visible()
    expect(facility.get_by_role("listitem")).to_have_text(["Synthetic North"])
    assert control("withdraw-facility")
    check(facility, facility.reload(), 403)
    expect(facility.get_by_text("Synthetic North")).to_have_count(0)
    assert staff.reload().status == 200 and staff.url == ORIGIN + "/new-practice"
    expect(heading).to_be_visible()
    final = control("status")
    assert final["access"] == final["pending"] == final["inbox"] == 0
    return dict(pages=dict(traffic), tls="1.3", admin_setup_reloaded=True, patient_unverified=403,
                facility=[403, 200, 403], external_messages=0, callbacks=0, counts=final)


if __name__ == "__main__":
    with sync_playwright() as driver:
        installed = sys.argv[1:2] == ["--installed-healthlinc"]
        if NATIVE_REGISTRARS:
            assert KEYCLOAK and SPLIT
            members = native_member_count(sys.argv[1:])
        args = resolver_rules(installed, NATIVE_STAFF or NATIVE_REGISTRARS)
        browser = driver.chromium.launch(executable_path="/usr/bin/chromium", args=args)
        try:
            if NATIVE_STAFF:
                result = exercise_native_staff(browser)
            elif sys.argv[1:] == ["--delivery-timeout"]:
                result = exercise_delivery_timeout(browser)
            elif sys.argv[1:] in (["--idle"], ["--idle-default"]):
                result = exercise_idle(browser, default_interval=sys.argv[1:] == ["--idle-default"])
            elif sys.argv[1:] == ["--no-healthlinc"]:
                result = exercise_without_healthlinc(browser)
            elif sys.argv[1:] == ["--household"]:
                result = exercise_household(browser)
            elif sys.argv[1:] == ["--cancellation"]:
                result = exercise_cancellation(browser)
            elif sys.argv[1:] == ["--claim-rehearsal"]:
                result = exercise_claim(browser)
            elif sys.argv[1:] in (["--account-free"], ["--contact-window"]):
                result = exercise_account_free(browser, contact_window=sys.argv[1] == "--contact-window")
                result["guest_requests"] = check_guest_requests(result["counts"])
            else:
                result = exercise(browser, patient_first="--patient-first" in sys.argv[1:], installed=installed)
            assert observations["portal"] == sum(traffic.values())
            if any(counts.values()) or any(key.startswith("matching_") for key in observations):
                print("STEP unexpected counts", dict(counts),
                      {k: v for k, v in observations.items() if k.startswith("matching_")}, flush=True)
            assert not any(counts.values()) and not any(key.startswith("matching_") for key in observations)
            result["observations"] = dict(observations=observations, peak_counts=counts, markers=len(markers),
                                          guest_deliveries=len(delivery_markers))
            if KEYCLOAK:
                result["keycloak"] = keycloak_result(sys.argv[1:], identities, logins, result)
                expected = Counter()
                for role, count in logins.items():
                    _, client = login_target(f"synthetic.{role}@registry.test", SPLIT)
                    expected[client] += count
                assert expected == client_returns
                result["sign_in_routes"] = dict(separate=SPLIT, completed=dict(client_returns))
                if NATIVE_REGISTRARS:
                    result["native_members"] = client_returns["openpractice-t026-staff"]
                    assert result["native_members"] == members
            result["chromium"] = browser.version
            print("RESULT " + json.dumps(result), flush=True)
        finally:
            browser.close()
