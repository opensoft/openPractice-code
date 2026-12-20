"""T026. Check keyboard entry and announcements after an explicit guest refresh."""
from html.parser import HTMLParser
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.views import Context, Screen
from synthetic_site import ALICE, STAFF, Site


PHONES = dict(scheduling_phone="+1 (720) 555-0130", billing_phone="720.555.0131")


class Page(HTMLParser):
    def __init__(self, markup):
        super().__init__()
        self.focus = []
        self.targets = []
        self.links = []
        self.status = []
        self.words = []
        self.reading_status = False
        self.reading_title = False
        self.title = []
        self.feed(markup)

    def handle_starttag(self, name, attrs):
        self.reading_title = name == "title"
        attrs = dict(attrs)
        if name == "a" and "href" in attrs:
            self.links.append(attrs["href"])
        if "autofocus" in attrs:
            self.focus.append((name, attrs.get("href")))
        if "id" in attrs:
            self.targets.append((attrs["id"], attrs.get("tabindex")))
        if attrs.get("role") == "status":
            self.reading_status = True

    def handle_endtag(self, name):
        if name == "title":
            self.reading_title = False
        if name == "div":
            self.reading_status = False

    def handle_data(self, text):
        if self.reading_title:
            self.title.append(text.strip())
        self.words.append(text.strip())
        if self.reading_status:
            self.status.append(text.strip())


class KeyboardEntry(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.site = Site(directory.name)
        self.guest = Context("guest")

    def page(self, op="home", context=None, **values):
        with self.site.command() as api:
            screen = Screen(api, context or self.guest, "test", **PHONES)
            markup = screen.handle(dict(op=op, guard="test", **values))
        return Page(markup)

    def open_link(self, kind):
        target = "a1" if kind == "payment" else self.site.call("staff_book", STAFF, "a", "visit", "first")[1]
        self.site.change("UPDATE practices SET enabled=0 WHERE id='A'")
        self.site.call("issue", STAFF, "a", kind, target)
        self.page(kind, secret=self.site.sent[-1][2])

    def refresh(self, expected):
        page = self.page("refresh", generation=self.guest.generation)
        self.assertEqual(page.status, [expected])
        self.assertEqual(page.words.count(expected), 1)
        self.assertEqual(self.site.count("access"), 0)

    def test_unconfigured_healthlinc_keeps_visit_actions(self):
        patient = Context("patient", identity=ALICE, signed_in=True, epoch=self.site.enroll())
        page = self.page(context=patient)
        self.assertNotIn("Open HealthLinc", page.words)
        self.assertIn("Call scheduling", page.words)
        self.assertIn("Call billing", page.words)
        self.assertTrue(any(label.startswith("Book ") for label in page.words))

    def test_healthlinc_uses_only_the_site_destination(self):
        patient = Context("patient", identity=ALICE, signed_in=True, epoch=self.site.enroll())
        destination = "https://healthlinc.example.test/intake"
        with self.site.command() as api:
            screen = Screen(api, patient, "test", healthlinc_url=destination)
            markup = screen.handle(dict(guard="test", op="home", healthlinc_url="https://other.example.test"))
        self.assertEqual([url for url in Page(markup).links if url.startswith("https:")], [destination])
        self.assertIn('rel="noopener noreferrer"', markup)
        self.assertIn('target="_blank"', markup)
        guest = Screen(None, self.guest, "", healthlinc_url=destination)
        self.assertNotIn(destination, guest.page(""))

    def test_invalid_healthlinc_destination_preserves_help(self):
        patient = Context("patient", identity=ALICE, signed_in=True, epoch=self.site.enroll())
        for value in ("", False, [], "http://example.test", "/app", "https:///app", "https://[",
                      "https://.", "https://bad..name/app", "https://-bad.example.test",
                      "https://example.test:bad/app", "https://example.test/app?x=1", "https://example.test/?",
                      "https://example.test/app#help", "https://user@example.test", "https://example.test/a b",
                      "https://example.test/app\\link"):
            with self.subTest(value=value), self.site.command() as api:
                page = Page(Screen(api, patient, "test", healthlinc_url=value, **PHONES).handle({}))
                self.assertNotIn("Open HealthLinc", page.words)
                self.assertIn("Call scheduling", page.words)
                self.assertIn("Call billing", page.words)
                self.assertTrue(any(label.startswith("Book ") for label in page.words))

    def test_title_announces_help_when_focus_is_silent(self):
        for context in (self.guest, Context("patient", identity=ALICE), Context("staff", actor=STAFF)):
            page = self.page(context=context)
            topic = "Enter a visit or payment code · Press Tab until you reach your code field" if context is self.guest else "Practice visits"
            self.assertEqual(page.title, [topic + " · Skip to practice help with the first link · Synthetic only"])
            self.assertEqual(page.links[0], "#practice-help")
            self.assertEqual(page.focus, [("a", "#practice-help")])

    def test_guest_entry_title_and_heading_do_not_reveal_the_current_task(self):
        title = "Enter a visit or payment code"
        expected = [title + " · Press Tab until you reach your code field · Skip to practice help with the first link · Synthetic only"]
        for kind in ("", "visit", "payment"):
            with self.subTest(kind=kind):
                ctx = Context("guest", kind=kind, guest="code-to-keep-private" if kind else "")
                markup = Screen(None, ctx, "test", **PHONES).handle({})
                self.assertEqual(Page(markup).title, expected)
                self.assertIn(f"<h1>{title}</h1>", markup)
                self.assertNotIn("code-to-keep-private", markup)
        status = Page(Screen(None, self.guest, "test", **PHONES).page("", "Request unavailable"))
        self.assertEqual(status.title, ["Practice visits · Skip to practice help with the first link · Synthetic only"])

    def test_guest_entry_names_the_keyboard_step_even_if_the_link_is_silent(self):
        page = self.page()
        self.assertIn("Press Tab until you reach your code field", page.title[0])
        cue = "Tap your code field or press Tab until you reach it."
        self.assertIn(cue, " ".join(page.words))
        self.assertIn("No account is needed.", " ".join(page.words))
        self.assertEqual(page.links[:3], ["#practice-help", "#visit-code-input", "#payment-code-input"])
        for kind in ("visit", "payment"):
            with self.subTest(kind=kind):
                self.open_link(kind)
                result = self.page("refresh", generation=self.guest.generation)
                self.assertNotIn("Press Tab until you reach your code field", result.title[0])
                self.assertNotIn(cue, " ".join(result.words))

    def test_entry_link_goes_to_practice_help(self):
        for context in (self.guest, Context("patient", identity=ALICE, signed_in=True)):
            page = self.page(context=context)
            self.assertEqual(page.focus, [("a", "#practice-help")])
            self.assertIn(("practice-help", "-1"), page.targets)
            self.assertIn("Skip to practice help", page.words)

    def test_visit_refresh_reads_saved_state_without_another_ack(self):
        self.open_link("visit")
        self.refresh("Acknowledgment needed")
        self.assertEqual(self.site.count("acknowledgments"), 0)
        self.assertEqual(self.page("ack", generation=self.guest.generation).status, ["Acknowledged"])
        self.refresh("Already acknowledged")
        self.assertEqual(self.site.count("acknowledgments"), 1)

    def test_checkout_outage_describes_the_focused_link_without_repeating_bill_details(self):
        patient = Context("patient", identity=ALICE, signed_in=True, epoch=self.site.enroll())
        self.site.call("issue", STAFF, "a", "payment", "a1")
        secret = self.site.sent[-1][2]
        self.site.change("UPDATE practices SET account=NULL WHERE id='A'")
        unavailable = "Online payment unavailable. Contact billing for help."
        for page in (self.page("payment", secret=secret), self.page(context=patient)):
            self.assertEqual(page.focus, [("a", "#practice-help")])
            self.assertEqual(page.status, [unavailable])
            self.assertNotIn("Pay now", page.words)
        self.assertEqual(self.page("refresh", generation=self.guest.generation).status, [unavailable])
        self.assertFalse(self.page("switch", generation=self.guest.generation).status)
        self.assertFalse(self.page(context=Context("patient")).status)
        self.site.change("UPDATE practices SET account='merchant-A' WHERE id='A'")
        checkout = self.site.call("checkout", patient.epoch, "a1", 1)
        self.site.change("UPDATE practices SET account=NULL WHERE id='A'")
        self.assertEqual(self.page("payment", secret=secret).status, ["Awaiting confirmation. " + unavailable])
        self.assertEqual(self.page(context=patient).status, ["Payment pending processor confirmation. " + unavailable])
        self.site.change("UPDATE practices SET account='merchant-A' WHERE id='A'")
        self.site.call("confirm_processor", checkout=checkout, account="merchant-A",
                       amount=1275, currency="USD", event="synthetic")
        self.assertEqual(self.page(context=patient).status, ["No payment due."])
        self.site.change("UPDATE money SET readable=0 WHERE id='a1'")
        self.assertEqual(self.page(context=patient).status, ["Balance unavailable."])

    def test_checkout_refresh_distinguishes_pending_and_settled(self):
        self.open_link("payment")
        self.refresh("Payment due")
        self.assertEqual(self.site.count("checkout"), 0)
        self.assertEqual(self.page("checkout", generation=self.guest.generation).status,
                         ["Payment pending processor confirmation"])
        self.refresh("Awaiting confirmation")
        self.assertEqual(self.site.count("checkout"), 1)
        self.assertEqual(self.site.count("paid"), 0)
        with self.site.connection() as db:
            checkout = db.execute("SELECT id FROM checkout").fetchone()[0]
        self.site.call("confirm_processor", checkout=checkout, account="merchant-A",
                       amount=1275, currency="USD", event="synthetic")
        self.refresh("No payment due")
        self.assertEqual(self.site.count("paid"), 1)

    def test_guest_message_links_have_distinct_code_targets_without_access(self):
        self.site.change("UPDATE practices SET enabled=0 WHERE id='A'")
        page = self.page()
        for kind in ("visit", "payment"):
            anchor = kind + "-code"
            self.assertEqual([key for key, _ in page.targets].count(anchor), 1)
            self.assertIn("#" + anchor + "-input", page.links)
            self.assertIn("Enter your " + kind + " code", page.words)
            self.assertIn((anchor + "-input", None), page.targets)
            self.assertLess(page.targets.index((anchor, None)), page.targets.index((anchor + "-input", None)))
        self.assertFalse(self.guest.guest)
        self.assertEqual(self.site.count("access"), 0)
        self.assertNotIn("USD", " ".join(page.words))
        self.assertNotIn("Arrive ten minutes early", " ".join(page.words))

    def test_guest_delivery_keeps_the_code_out_of_the_link_and_matches_its_purpose(self):
        from t026_mail import guest_message, read_guest_message

        code = "Q2-x" * 8
        for kind, other in (("visit", "payment"), ("payment", "visit")):
            body = guest_message(kind, code)
            link, received = read_guest_message(kind, body)
            self.assertEqual(received, code)
            self.assertEqual(read_guest_message(kind, body.replace("\n", "\r\n")), (link, code))
            self.assertEqual(link, "https://127.0.0.1:8443/api/method/open_practice.patient_portal.web.screen#"+kind+"-code")
            self.assertNotIn(code, link)
            self.assertEqual(body.count(code), 1)
            if kind == "payment":
                self.assertLessEqual(len(body), 160)
                self.assertTrue(body.isascii())
            with self.assertRaises(ValueError):
                read_guest_message(other, body)

    def test_guest_delivery_accepts_only_the_two_local_templates(self):
        from t026_mail import guest_message, read_guest_message

        code = "Y" * 32
        for kind in ("email", "assisted", "other"):
            with self.assertRaises(ValueError):
                guest_message(kind, code)
        for invalid in ("", code[:-1], code+" ", code[:-1]+"\n"):
            with self.assertRaises(ValueError):
                guest_message("visit", invalid)
        body = guest_message("visit", code)
        for changed in (body.replace("127.0.0.1", "example.invalid"),
                        body.replace("#", "?value="+code+"#"), body+"Extra", body.replace(code, "")):
            with self.assertRaises(ValueError):
                read_guest_message("visit", changed)

    def test_practice_help_without_contacts_never_dials_another_practice(self):
        screen = Screen(None, self.guest, "test")
        page = Page(screen.page("", "Request unavailable."))
        self.assertFalse(any(link.startswith("tel:") for link in page.links))
        self.assertIn("The scheduling phone number is unavailable.", page.words)
        self.assertIn("The billing phone number is unavailable.", page.words)

    def test_practice_help_uses_only_the_configured_phone_actions(self):
        patient = Context("patient", identity=ALICE, signed_in=True, epoch=self.site.enroll())
        for identity in (self.guest, patient, Context("staff", actor=STAFF)):
            page = self.page(context=identity, scheduling_phone="5550101", billing_phone="5550102")
            self.assertEqual([url for url in page.links if url.startswith("tel:")],
                             ["tel:+17205550130", "tel:7205550131"])
            for number in PHONES.values():
                self.assertIn(number, page.words)
        other = Screen(None, self.guest, "", scheduling_phone="303 555 0142", billing_phone="303 555 0143")
        self.assertEqual(Page(other.page("")).links, ["#practice-help", "tel:3035550142", "tel:3035550143"])

    def test_invalid_scheduling_contact_keeps_billing_and_booking_available(self):
        patient = Context("patient", identity=ALICE, signed_in=True, epoch=self.site.enroll())
        for invalid in (None, False, 1234, "", [], "12", "1" * 16, "tel:7205550123", "303-555-0123 ext 1"):
            with self.subTest(invalid=invalid), self.site.command() as api:
                page = Page(Screen(api, patient, "", scheduling_phone=invalid,
                                   billing_phone=PHONES["billing_phone"]).handle({}))
                self.assertIn("The scheduling phone number is unavailable.", page.words)
                self.assertIn("Call billing", page.words)
                self.assertEqual([u for u in page.links if u.startswith("tel:")], ["tel:7205550131"])
                self.assertTrue(any(label.startswith("Book ") for label in page.words))

    def test_balance_unavailable_with_no_billing_phone_keeps_scheduling(self):
        patient = Context("patient", identity=ALICE, signed_in=True, epoch=self.site.enroll())
        self.site.change("UPDATE money SET readable=0, version=2 WHERE patient='a'")
        with self.site.command() as api:
            page = Page(Screen(api, patient, "", scheduling_phone=PHONES["scheduling_phone"]).handle({}))
        self.assertIn("Balance unavailable.", page.words)
        self.assertIn("The billing phone number is unavailable.", page.words)
        self.assertNotIn("Call billing", " ".join(page.words))
        self.assertIn("tel:+17205550130", page.links)
