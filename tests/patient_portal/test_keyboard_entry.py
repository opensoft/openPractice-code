"""T026. Check keyboard entry and announcements after an explicit guest refresh."""
from html.parser import HTMLParser
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.views import Context, Screen
from synthetic_site import ALICE, STAFF, Site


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
            markup = Screen(api, context or self.guest, "test").handle(dict(op=op, guard="test", **values))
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
                page = Page(Screen(api, patient, "test", healthlinc_url=value).handle({}))
                self.assertNotIn("Open HealthLinc", page.words)
                self.assertIn("Call scheduling", page.words)
                self.assertIn("Call billing", page.words)
                self.assertTrue(any(label.startswith("Book ") for label in page.words))

    def test_title_announces_help_when_focus_is_silent(self):
        for context in (self.guest, Context("patient", identity=ALICE), Context("staff", actor=STAFF)):
            page = self.page(context=context)
            self.assertEqual(page.title, [
                "Practice visits · Skip to practice help with the first link · Synthetic only"
            ])
            self.assertEqual(page.links[0], "#practice-help")
            self.assertEqual(page.focus, [("a", "#practice-help")])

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
            self.assertEqual([key for key, _ in page.targets].count(kind + "-code"), 1)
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
            self.assertEqual(link, "https://127.0.0.1:8443/api/method/open_practice._t026.screen#"+kind+"-code")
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
