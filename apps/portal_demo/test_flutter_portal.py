"""End-to-end contract checks using the local API and temporary synthetic records."""

from http.cookiejar import CookieJar
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, ProxyHandler, build_opener

from server import serve


class PortalApiTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        web = root / "build"
        web.mkdir()
        for name in ("main.dart.js", "index.html"):
            (web / name).write_text("fixture")
        server = serve(root, port=0, web=web)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, args=(0.03,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.client = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
        self.page = self.read()

    def read(self, post=None):
        with self.client.open(self.url + "/api/portal", data=post, timeout=5) as response:
            self.assertEqual(response.headers.get_content_type(), "application/json")
            result = json.load(response)
        self.assertEqual(result["version"], 1)
        return result

    def action(self, label):
        actions = self.page["navigation"] + [a for s in self.page["sections"] for a in s["actions"]]
        return next(a["key"] for a in actions if a["label"] == label)

    def submit(self, label, *refs):
        body = urlencode({"action": self.action(label), "ref": refs}, doseq=True).encode()
        self.page = self.read(body)
        return body

    def test_one_use_forms_and_separate_clients(self):
        body = self.submit("Sign in as Maya")
        with self.assertRaises(HTTPError) as stale:
            self.read(body)
        stale.exception.close()
        self.assertEqual(stale.exception.code, 409)
        with self.client.open(self.url + "/", timeout=5) as response:
            self.assertIn(b"Sign in as Maya", response.read())
        self.submit("Add Login")
        self.assertEqual(self.page["heading"], "Register family")

    def test_household_and_calendar(self):
        self.submit("Register")
        self.submit("Simulate email verification")
        self.submit("Sign in as Lea")
        self.assertNotIn("Plan rounds", str(self.page))
        self.submit("Add Login")
        refs = ("lea", "jo", "liv", "finn")
        for label in ("Register selected", "Simulate registry match", "Simulate practice approval"):
            self.submit(label, *refs)
        self.submit("Schedule family")
        self.submit("Find appointments", "jo", "liv")
        self.assertNotIn("grant", str(self.page))
        self.submit("Confirm appointments")
        self.assertEqual(len(self.page["sections"][-1]["lines"]), 2)
        # An HTML login in the same browser sees the same records, without
        # invalidating the active Flutter account or its logout action.
        with self.client.open(self.url + "/", timeout=5) as reply:
            login = reply.read().decode()
        self.assertIn('href="/flutter/"', login)
        match = re.search(r'name="action" value="([^"]+)"><button type="submit">Sign in as Lea', login)
        self.assertIsNotNone(match)
        post = urlencode({"action": match.group(1)}).encode()
        with self.client.open(self.url + "/", data=post, timeout=5) as reply:
            home = reply.read().decode()
        self.assertIn("Jo · Dr. Aspen", home)
        self.assertIn("Liv · Dr. Aspen", home)
        self.submit("Sign out")
        self.submit("Sign in as Maya")
        self.assertNotIn("Confirmed appointments", str(self.page))

    def test_conflict_keeps_the_filtered_children_and_clears_offers(self):
        def search(who, household):
            self.submit("Sign in as " + who)
            self.submit("Add Login")
            for step in ("Register selected", "Simulate registry match", "Simulate practice approval"):
                self.submit(step, *household)
            self.submit("Schedule family")
            self.submit("Dr. Lake", *household[1:3])
            self.submit("Fri, Jan 8", *household[1:3])

        search("Maya", ("maya", "nia", "theo", "eli"))
        waiting = self.client, self.page
        self.client = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
        self.page = self.read()
        self.submit("Register")
        self.submit("Simulate email verification")
        search("Lea", ("lea", "jo", "liv", "finn"))
        self.submit("Confirm appointments")
        self.client, self.page = waiting
        self.submit("Confirm appointments")
        self.assertIn("That time was taken", self.page["message"])
        self.assertNotIn("Confirm appointments", str(self.page))
        calendar = self.page["sections"][0]
        self.assertIn("Fri, Jan 8 · Dr. Lake", calendar["lines"])
        self.assertEqual({c["ref"] for c in calendar["choices"] if c["checked"]}, {"nia", "theo"})

    def test_roster_through_review(self):
        self.submit("Sign in as Maya")
        self.submit("Willow Court")
        self.submit("Add to rounds", "N1-2", "N1-3")
        self.submit("My Accounts")
        self.submit("Plan rounds")
        self.assertIn("90 patient minutes", str(self.page))
        for minutes in (18, 19, 17):
            self.assertIn(f"{minutes} min drive back", str(self.page))
            self.submit("Confirm Willow Court closeout")
        self.assertIn("12 min drive in · 8 min setup · 18 min drive back", str(self.page))
        self.assertIn("111 patient minutes", str(self.page))
        self.submit("Rebalance week")
        self.submit("Approve proposal")
        self.assertIn("Weekly proposal · Approved", str(self.page))
