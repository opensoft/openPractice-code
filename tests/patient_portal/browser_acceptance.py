"""Run against the new handlers with synthetic owner services and a loopback-only HTTP adapter."""

if not __debug__:
    raise SystemExit("Portal browser checks require Python assertions.")

from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from playwright.sync_api import expect, sync_playwright

from open_practice.patient_portal.views import Context, Screen
from open_practice.patient_portal.workflows import Held, opaque
from synthetic_site import ALICE, STAFF, Site


PHONES = dict(scheduling_phone="+1 (720) 555-0130", billing_phone="720.555.0131")


@contextmanager
def page_for(browser, site, identity, metrics, touch, *, fragment=""):
    guard, handle = opaque(), opaque()

    class Adapter(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            self._serve(False)

        def do_POST(self):
            self._serve(True)

        def _serve(self, post):
            if (self.path != "/" or self.headers.get("Host") != address
                    or self.headers.get("X-Synthetic-Context") != handle
                    or (post and self.headers.get("Origin") != origin)):
                self.send_error(404)
                return
            try:
                data = {}
                if post:
                    size = int(self.headers["Content-Length"])
                    if not 0 < size <= 2048 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                        raise Held()
                    fields = parse_qs(self.rfile.read(size).decode(), keep_blank_values=True, max_num_fields=12)
                    if not fields or any(len(v) != 1 for v in fields.values()):
                        raise Held()
                    data = {k: v[0] for k, v in fields.items()}
                with site.command() as api:
                    companion = "https://healthlinc.example.test/app" if identity.role == "patient" else None
                    screen = Screen(api, identity, guard, healthlinc_url=companion, **PHONES)
                    response = screen.handle(data)
                status = 200
            except (Held, KeyError, ValueError, TypeError):
                status = 403
                response = Screen(None, identity, guard, **PHONES).page(
                    '<a href="/">Return to practice</a>', "Unavailable. Contact the practice.")
            self.send_response(status)
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")
            if isinstance(response, tuple):
                name, mime, body = response
                self.send_header("Content-Disposition", 'attachment; filename="'+name+'"')
            else:
                body = response.encode()
                mime = "text/html; charset=utf-8"
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            metrics["approved" if status == 200 else "refused"] += 1

    with ThreadingHTTPServer(("127.0.0.1", 0), Adapter) as server:
        address = "127.0.0.1:"+str(server.server_port)
        origin = "http://"+address
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        context = browser.new_context(viewport={"width": 320, "height": 740}, has_touch=touch,
                                      accept_downloads=True, service_workers="block")
        forbidden = []
        def route(req):
            if req.request.url != origin+"/":
                forbidden.append(True)
                req.abort()
                return
            req.continue_(headers={**req.request.headers, "x-synthetic-context": handle})
        context.route("**/*", route)
        try:
            page = context.new_page()
            page.set_default_timeout(8000)
            assert page.goto(origin + "/" + fragment).ok
            yield page
            assert not forbidden and not context.cookies()
            assert page.url == origin+"/"
            assert not page.evaluate("document.documentElement.scrollWidth>window.innerWidth")
        finally:
            context.close()
            server.shutdown()
            thread.join()
    assert not thread.is_alive() and server.fileno() == -1
    metrics["closed"] += 1


def check_practice_help(page, touch):
    """A browser notification must leave room to reveal the entire last link."""
    skip = page.get_by_role("link", name="Skip to practice help")
    if touch:
        skip.tap()
    else:
        expect(skip).to_be_focused()
        page.keyboard.press("Enter")
    expect(page.locator("#practice-help")).to_be_focused()
    for label in ("Call scheduling", "Call billing", "Open HealthLinc"):
        page.keyboard.press("Tab")
        link = page.get_by_role("link", name=label)
        expect(link).to_be_focused()
        check_focus_ring(page)
    # Model a 96px bottom bar plus the outline and a small safety margin.
    page.wait_for_function("""() => {
        const box = document.activeElement.getBoundingClientRect();
        return box.height >= 44 && box.bottom + 6 <= innerHeight - 96;
    }""")
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    page.wait_for_function("""() => {
        const box = document.activeElement.getBoundingClientRect();
        return box.top >= 6 && box.bottom + 6 <= innerHeight - 96;
    }""")
    if not touch:
        # Return from the footer without cycling through browser chrome. Firefox
        # may start at the active fragment again after the last page control.
        for label in ("Call billing", "Call scheduling"):
            page.keyboard.press("Shift+Tab")
            expect(page.get_by_role("link", name=label)).to_be_focused()
        page.keyboard.press("Shift+Tab")
        expect(page.get_by_role("button", name="Refresh my record")).to_be_focused()
        check_focus_ring(page)


def check_visit_focus(page, *, has_task):
    """Allow room for the focus outline even when a long slot wraps at 320px."""
    expect(page.locator('a[href="#practice-help"]')).to_be_focused()
    # Confirm the task link is present only after booking. Include it in
    # the tab order without skipping the checks on the surrounding buttons.
    task = page.get_by_role("link", name="View visit tasks")
    expect(task).to_have_count(int(has_task))
    if has_task:
        expect(task).to_have_attribute("href", "#visit-tasks-1")
        expect(page.locator("#visit-tasks-1")).to_be_visible()
    controls = page.locator('main button, main a[href^="#visit-tasks-"]')
    expect(controls).to_have_count(page.get_by_role("button").count() + int(has_task))
    for index in range(controls.count()):
        page.keyboard.press("Tab")
        current = controls.nth(index)
        expect(current).to_be_focused()
        check_focus_ring(page)


def check_focus_ring(page):
    # Firefox may still be scrolling when focus changes.
    page.wait_for_function("""() => {
        const control = document.activeElement;
        const rect = control.getBoundingClientRect();
        const style = getComputedStyle(control);
        const width = parseFloat(style.outlineWidth);
        if (!(width > 0) || ["none", "hidden"].includes(style.outlineStyle)) return false;
        const ring = width + parseFloat(style.outlineOffset);
        return control.matches(":focus-visible") && ring > 0 && rect.top >= ring && rect.bottom <= innerHeight - ring
            && rect.left >= ring && rect.right <= document.documentElement.clientWidth - ring;
    }""", timeout=2500)


def check(browser, site, touch):
    metrics = dict(approved=0, refused=0, closed=0)

    def activate(page, control, *, key="Enter"):
        if touch:
            control.tap()
            return
        # Follow the real tab order, including when returning from a download.
        stops = page.locator("a[href], button, input:not([type=hidden])")
        limit = stops.count() + 2  # Allow a trip through the browser chrome.
        for _ in range(limit):
            if control.evaluate("el => el === document.activeElement"):
                break
            page.keyboard.press("Tab")
        expect(control).to_be_focused()
        check_focus_ring(page)
        if key:
            page.keyboard.press(key)

    def enter(page, label, value):
        field = page.get_by_label(label)
        activate(page, field, key=None)
        expect(field).to_be_focused()
        if touch:
            page.keyboard.insert_text(value)
        else:
            page.keyboard.type(value)
        assert field.input_value() == value

    def click(page, label, scope=None, *, expected=200):
        btn = (scope or page).get_by_role("button", name=label, exact=True)
        with page.expect_navigation(wait_until="domcontentloaded") as nav:
            activate(page, btn)
        assert nav.value.status == expected, (label, nav.value.status)
        assert nav.value.headers.get("cache-control") == "private, no-store"
        assert nav.value.headers.get("referrer-policy") == "same-origin"

    def alice():
        return staff.locator("section").filter(has_text="Alice Test")

    def status(page, expected):
        expect(page.get_by_role("status").first).to_have_text(expected)

    def download(label, expected):
        with patient.expect_download() as result:
            activate(patient, patient.get_by_role("button", name=label, exact=True))
        attachment = result.value
        assert attachment.suggested_filename in ("document.txt", "appointment.ics")
        content = Path(attachment.path()).read_bytes()
        assert expected in content
        assert b"Alice" not in content and b"Restricted" not in content
        metrics["downloads"] = metrics.get("downloads", 0)+1

    with ExitStack() as stack:
        def open_as(ctx):
            return stack.enter_context(page_for(browser, site, ctx, metrics, touch))
        staff = open_as(Context("staff", actor=STAFF))
        patient = open_as(Context("patient", identity=ALICE))
        expect(staff.get_by_text("Carol Test")).to_have_count(0)
        click(staff, "Invite to portal", alice())
        click(staff, "Confirm invitation")
        click(staff, "Dispatch invitation")
        old = site.sent[-1][2]
        expect(alice()).to_contain_text("Invitation · sent")
        click(staff, "Patient details", alice())
        expect(alice()).to_contain_text("Invitation · sent")
        click(staff, "Invite to portal", alice())
        click(staff, "Confirm invitation")
        click(staff, "Dispatch invitation")
        secret = site.sent[-1][2]
        assert old != secret
        click(patient, "Sign in with Keycloak")
        enter(patient, "Invitation", old)
        click(patient, "Present invitation", expected=403)
        patient.goto(patient.url)
        enter(patient, "Invitation", secret)
        click(patient, "Present invitation")
        status(patient, "Awaiting identity verification")
        expect(patient.get_by_text("My balance")).to_have_count(0)
        ticket = patient.locator("output").inner_text()
        click(staff, "Patient details", alice())
        enter(staff, "Verification reference", ticket)
        verified = staff.get_by_label("Identity verified in person")
        activate(staff, verified, key="Space")
        expect(verified).to_be_checked()
        click(staff, "Activate access")
        status(staff, "Access activated")
        click(patient, "Open my record")
        expect(patient.get_by_text("No confirmed upcoming visit", exact=False)).to_be_visible()
        expect(patient.get_by_text("Status · completed")).to_be_visible()
        expect(patient.get_by_text("USD 12.75", exact=False)).to_be_visible()
        expect(patient.get_by_text("Restricted", exact=False)).to_have_count(0)
        if not touch:
            check_visit_focus(patient, has_task=False)
        download("Download Statement", b"Statement USD 12.75")
        labels = patient.get_by_role("button").all_text_contents()
        click(patient, next(x for x in labels if x.startswith("Book ") and "West clinic" in x))
        status(patient, "Appointment confirmed")
        expect(patient.get_by_text("Bring your ID", exact=False)).to_be_visible()
        check_practice_help(patient, touch)
        click(patient, "Refresh my record")
        expect(patient.get_by_text("Status · confirmed")).to_be_visible()
        if not touch:
            check_visit_focus(patient, has_task=True)
        download("Download calendar entry", b"SUMMARY:Appointment")
        labels = patient.get_by_role("button").all_text_contents()
        click(patient, next(x for x in labels if x.startswith("Move to") and "Remote consultation" in x))
        status(patient, "Appointment confirmed")
        labels = patient.get_by_role("button").all_text_contents()
        click(patient, next(x for x in labels if x.startswith("Move to") and "West clinic" in x))
        click(patient, "Request cancellation")
        status(patient, "Cancellation pending staff review")
        click(staff, "Patient details", alice())
        click(staff, "Decline cancellation")
        click(patient, "Refresh my record")
        expect(patient.get_by_text("Status · confirmed")).to_be_visible()
        click(patient, "Pay now")
        status(patient, "Payment pending processor confirmation")
        click(patient, "Refresh my record")
        expect(patient.get_by_text("Awaiting confirmation")).to_be_visible()
        skip = patient.get_by_role("link", name="Skip to practice help")
        expect(skip).to_be_focused()
        expect(skip).to_have_accessible_description("Payment pending processor confirmation.")
        assert site.count("paid") == 0 and site.count("checkout") == 1
        click(staff, "Patient details", alice())
        click(staff, "Send arrival link")
        visit_code = site.sent[-1][2]
        click(staff, "Patient details", alice())
        click(staff, "Send payment link")
        payment_code = site.sent[-1][2]
        site.change("UPDATE practices SET enabled=0 WHERE id='A'")
        click(patient, "Refresh my record", expected=403)
        expect(patient.get_by_text("USD 12.75", exact=False)).to_have_count(0)
        visit_ctx, pay_ctx = Context("guest"), Context("guest")
        visit = open_as(visit_ctx)
        pay = open_as(pay_ctx)
        enter(visit, "Visit link", payment_code)
        click(visit, "See arrival instructions", expected=403)
        visit.goto(visit.url)
        enter(visit, "Visit link", visit_code)
        click(visit, "See arrival instructions")
        expect(visit.get_by_text("USD", exact=False)).to_have_count(0)
        click(visit, "Acknowledge")
        status(visit, "Acknowledged")
        click(staff, "Patient details", alice())
        click(staff, "Record assisted acknowledgment")
        status(staff, "Acknowledged")
        assert site.count("acknowledgments") == 1
        site.change("UPDATE practices SET account=NULL WHERE id='A'")
        enter(pay, "Payment link", payment_code)
        click(pay, "View permitted amount")
        skip = pay.get_by_role("link", name="Skip to practice help")
        expect(skip).to_be_focused()
        expect(skip).to_have_accessible_description(
            "Awaiting confirmation. Online payment unavailable. Contact billing for help."
        )
        expect(pay.get_by_role("button", name="Pay now")).to_have_count(0)
        site.change("UPDATE practices SET account='merchant-A' WHERE id='A'")
        click(pay, "Use another link")
        enter(pay, "Payment link", payment_code)
        click(pay, "View permitted amount")
        expect(pay.get_by_text("USD 12.75", exact=False)).to_be_visible()
        expect(pay.get_by_text("Bring your ID", exact=False)).to_have_count(0)
        expect(pay.get_by_text("Awaiting confirmation")).to_be_visible()
        click(pay, "Pay now")
        status(pay, "Payment pending processor confirmation")
        click(pay, "Refresh")
        expect(pay.get_by_text("Awaiting confirmation")).to_be_visible()
        assert site.count("checkout") == 1
        with site.connection() as db:
            ref = db.execute("SELECT id FROM checkout").fetchone()[0]
        for _ in range(2):
            site.call("confirm_processor", checkout=ref, account="merchant-A", currency="USD",
                      amount=1275, event="verified-event")
        click(pay, "Refresh")
        expect(pay.get_by_text("USD 0.00", exact=False)).to_be_visible()
        assert not pay_ctx.epoch and not visit_ctx.epoch and site.count("access") == 1
        click(staff, "Patient details", alice())
        click(staff, "Revoke visit link")
        click(visit, "Refresh", expected=403)
        site.change("UPDATE practices SET enabled=1 WHERE id='A'")
        assert patient.goto(patient.url).ok
        click(patient, "Refresh my record")
        skip = patient.get_by_role("link", name="Skip to practice help")
        expect(skip).to_be_focused()
        expect(skip).to_have_accessible_description("No payment due.")
        download("Download Receipt", b"Paid USD 12.75")
        click(staff, "Patient details", alice())
        click(staff, "Revoke access")
        click(patient, "Refresh my record", expected=403)
        assert site.count("access") == 0
        metrics.update(posted=site.count("paid"), receipts=site.count("documents")-3,
                       completed=site.count("acknowledgments"), audits=site.count("audit"))
        with site.connection() as db:
            audit = repr([tuple(row) for row in db.execute("SELECT * FROM audit")])
            assert all(x not in audit for x in (old, secret, visit_code, payment_code, ticket, "shared@example"))
    assert metrics["closed"] == 4 and metrics["downloads"] == 3 and metrics["refused"] == 5
    assert metrics["posted"] == metrics["receipts"] == metrics["completed"] == 1
    return metrics



def guest_only(browser, site, touch, *, same_tab_first=None):
    """Two guest journeys for an unregistered patient in a disabled practice."""
    metrics = dict(approved=0, refused=0, closed=0)
    thread = site.call("staff_book", STAFF, "a", "booking", "first")[1]
    site.change("UPDATE practices SET enabled=0")
    site.call("issue", STAFF, "a", "visit", thread)
    site.call("issue", STAFF, "a", "payment", "a1")

    def enter_code(page, kind, code):
        expect(page).to_have_title("Enter a visit or payment code · Press Tab until you reach your code field · Skip to practice help with the first link · Synthetic only")
        expect(page.get_by_role("heading", name="Enter a visit or payment code", exact=True)).to_be_visible()
        expect(page.get_by_text("Tap your code field or press Tab until you reach it.", exact=False)).to_be_visible()
        field = page.get_by_role("textbox", name=kind.title() + " link code", exact=True)
        start = page.locator("a.code-start:target")
        expect(start).to_have_attribute("id", kind + "-code")
        expect(start).to_be_focused()
        expect(start).to_be_in_viewport()
        expect(start).to_have_accessible_name(f"Enter your {kind} code")
        expect(start).to_have_attribute("href", f"#{kind}-code-input")
        expect(page.locator(".code-start:visible")).to_have_count(1)
        expect(field).to_have_attribute("id", kind + "-code-input")
        if touch:
            field.tap()
        else:
            page.keyboard.press("Tab")
        # Check before entry. Filling a field can silently move focus.
        expect(field).to_be_focused()
        expect(field).to_be_in_viewport()
        if not touch:
            check_focus_ring(page)
        if touch:
            page.keyboard.insert_text(code)
        else:
            page.keyboard.type(code)
        assert field.input_value() == code

    def press(page, title, *, tabs=1):
        button = page.get_by_role("button", name=title, exact=True)
        if not touch:
            for _ in range(tabs):
                page.keyboard.press("Tab")
            expect(button).to_be_focused()
            expect(button).to_be_in_viewport()
            check_focus_ring(page)
        with page.expect_navigation(wait_until="domcontentloaded") as response:
            if touch:
                button.tap()
            else:
                page.keyboard.press("Enter")
        # DOMContentLoaded can precede focus settling on the new page.
        if not touch and response.value.status == 200:
            expect(page.get_by_role("link", name="Skip to practice help", exact=True)).to_be_focused()
        return response.value.status

    if same_tab_first is not None:
        context = Context("guest")
        with page_for(browser, site, context, metrics, touch, fragment=f"#{same_tab_first}-code") as guest:
            check_task_switches(guest, site, context, touch, same_tab_first, enter_code, press)
        metrics.update(first=same_tab_first, switches=3, acknowledgment=1, posted=1, receipts=1, accounts=0)
        return metrics

    def check_both_fields(page):
        expect(page.locator(".code-start:visible")).to_have_count(0)
        expect(page.get_by_role("link", name="Skip to practice help", exact=True)).to_be_focused()
        for kind in ("Visit", "Payment"):
            page.keyboard.press("Tab")
            field = page.get_by_role("textbox", name=kind + " link code", exact=True)
            expect(field).to_be_focused()
            check_focus_ring(page)
            expect(field).to_have_value("")
            if kind == "Visit":
                page.keyboard.press("Tab")
                expect(page.get_by_role("button", name="See arrival instructions")).to_be_focused()

    if not touch:
        with page_for(browser, site, Context("guest"), metrics, touch) as guest:
            check_both_fields(guest)

    # Following the entry link only moves focus. It never submits a code.
    for kind in ("visit", "payment"):
        with page_for(browser, site, Context("guest"), metrics, touch, fragment=f"#{kind}-code") as guest:
            start = guest.get_by_role("link", name=f"Enter your {kind} code", exact=True)
            expect(start).to_be_focused()
            if touch:
                start.tap()
            else:
                guest.keyboard.press("Enter")
            field = guest.get_by_role("textbox", name=kind.title() + " link code", exact=True)
            expect(field).to_be_focused()
            expect(field).to_be_in_viewport()
            if not touch:
                check_focus_ring(guest)
            expect(field).to_have_value("")
            expect(guest.locator(".code-start:visible")).to_have_count(0)
            assert guest.url.endswith(f"#{kind}-code-input")
            guest.goto(guest.url.split("#")[0])

    with page_for(browser, site, Context("guest"), metrics, touch, fragment="#visit-code") as guest:
        enter_code(guest, "visit", site.sent[0][2])
        assert press(guest, "See arrival instructions") == 200
        assert press(guest, "Acknowledge") == 200
        assert press(guest, "Refresh") == 200
        expect(guest.get_by_text("Already acknowledged")).to_be_visible()
        if not touch:
            assert press(guest, "Use another link", tabs=2) == 200
            check_both_fields(guest)
    with page_for(browser, site, Context("guest"), metrics, touch, fragment="#payment-code") as guest:
        enter_code(guest, "payment", site.sent[1][2])
        assert press(guest, "View permitted amount") == 200
        assert press(guest, "Pay now") == 200
        # The pending view keeps Pay now before Refresh until settlement is visible.
        assert press(guest, "Refresh", tabs=2) == 200
        expect(guest.get_by_text("Awaiting confirmation")).to_be_visible()
        assert site.count("paid") == 0
        with site.connection() as db:
            code = db.execute("SELECT id FROM checkout").fetchone()[0]
        site.call("confirm_processor", checkout=code, account="merchant-A", amount=1275,
                  currency="USD", event="anonymous-event")
        assert press(guest, "Refresh", tabs=2) == 200
        expect(guest.get_by_text("USD 0.00", exact=False)).to_be_visible()
        site.now += 86400
        assert press(guest, "Refresh") == 403
    assert site.count("access") == site.count("invites") == site.count("pending") == 0
    assert site.count("paid") == site.count("acknowledgments") == 1
    metrics.update(accounts=0, invitations=0, disabled=True, posted=1, acknowledgment=1)
    return metrics


def check_task_switches(page, site, context, touch, first, enter_code, press):
    """Finish both guest tasks in one tab, then reopen each before settlement."""
    assert first in ("visit", "payment")
    codes = {"visit": site.sent[0][2], "payment": site.sent[1][2]}
    order = (first, "payment" if first == "visit" else "visit")
    for index, task in enumerate(order * 2):
        if not index:
            enter_code(page, task, codes[task])
        else:
            # A switch returns to plain entry with neither task selected.
            assert not context.kind and not context.guest and not context.generation
            expect(page.get_by_role("button", name="Resume previous task")).to_have_count(0)
            fields = page.get_by_role("textbox")
            expect(fields).to_have_count(2)
            for field in fields.all():
                expect(field).to_have_value("")
            field = page.get_by_role("textbox", name=task.title() + " link code", exact=True)
            if touch:
                field.tap()
            else:
                for _ in range(1 if task == "visit" else 3):
                    page.keyboard.press("Tab")
                check_focus_ring(page)
            expect(field).to_be_focused()
            page.keyboard.type(codes[task])
            assert field.input_value() == codes[task]

        if task == "visit":
            assert press(page, "See arrival instructions") == 200
            expect(page.locator("main")).not_to_contain_text("USD")
            expect(page.get_by_role("button", name="Pay now")).to_have_count(0)
            if index < 2:
                assert press(page, "Acknowledge") == 200
                expect(page.get_by_role("status")).to_have_text("Acknowledged")
            else:
                expect(page.get_by_text("Already acknowledged")).to_be_visible()
            expect(page.get_by_role("button", name="Acknowledge", exact=True)).to_have_count(0)
            assert site.count("acknowledgments") == 1
        else:
            assert press(page, "View permitted amount") == 200
            expect(page.locator("main")).not_to_contain_text("Arrival instructions")
            expect(page.locator("main")).to_contain_text("USD 12.75")
            if index >= 2:
                expect(page.get_by_text("Awaiting confirmation")).to_be_visible()
            assert press(page, "Pay now") == 200
            expect(page.get_by_role("status")).to_have_text("Payment pending processor confirmation")
            assert site.count("checkout") == 1
        assert context.kind == task and not context.signed_in and not context.epoch
        assert site.count("paid") == 0
        if index < 3:
            assert press(page, "Use another link", tabs=2 if task == "visit" else 3) == 200

    with site.connection() as db:
        checkout = db.execute("SELECT id FROM checkout").fetchone()[0]
        assert not db.execute("SELECT 1 FROM documents WHERE kind='Receipt'").fetchone()
    for _ in range(2):
        site.call("confirm_processor", checkout=checkout, account="merchant-A", currency="USD",
                  amount=1275, event="switch-confirmation")
    assert site.count("acknowledgments") == site.count("checkout") == site.count("paid") == 1
    assert site.count("invites") == site.count("pending") == site.count("access") == 0
    with site.connection() as db:
        assert db.execute("SELECT count(*) FROM documents WHERE kind='Receipt'").fetchone()[0] == 1
    assert press(page, "Refresh", tabs=2 if context.kind == "payment" else 1) == 200
    if context.kind == "payment":
        expect(page.locator("main")).to_contain_text("USD 0.00")
        expect(page.get_by_role("button", name="Pay now")).to_have_count(0)
    else:
        expect(page.get_by_role("status")).to_have_text("Already acknowledged")
        expect(page.locator("main")).not_to_contain_text("USD")


if __name__ == "__main__":
    # Missing zone data would otherwise look like a refused appointment read.
    try:
        for zone in ("America/Denver", "UTC"):
            ZoneInfo(zone)
    except ZoneInfoNotFoundError as exc:
        raise SystemExit("The portal browser tests require IANA time zones. Install tzdata.") from exc

    results = {}
    with sync_playwright() as engine:
        for name in ("chromium", "firefox"):
            browser = getattr(engine, name).launch()
            try:
                for mode in ("keyboard", "touch"):
                    with TemporaryDirectory() as home:
                        metrics = check(browser, Site(home), mode == "touch")
                        results[name+"_"+mode] = dict(metrics, version=browser.version)
                    assert not Path(home).exists()
                    with TemporaryDirectory() as separate:
                        metrics["without_account"] = guest_only(browser, Site(separate), mode == "touch")
                        results[name+"_"+mode]["without_account"] = metrics["without_account"]
                    assert not Path(separate).exists()
                    switches = results[name+"_"+mode]["same_tab"] = {}
                    for first in ("visit", "payment"):
                        with TemporaryDirectory() as directory:
                            switches[first] = guest_only(browser, Site(directory), mode == "touch", same_tab_first=first)
                        assert not Path(directory).exists()
            finally:
                browser.close()
    print("RESULT "+json.dumps(results))
