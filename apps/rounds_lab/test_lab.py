"""Exercise the integration of the three independent models with fictional identities."""
from http.client import HTTPConnection
import re
from threading import Thread
import unittest
from urllib.parse import urlencode

from lab import Lab
from server import serve


class PreviewForms(unittest.TestCase):
    def test_a_stale_form_cannot_replay_and_tabs_stay_separate(self):
        with serve(port=0) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            self.addCleanup(connection.close)

            def request(**fields):
                if fields:
                    connection.request("POST", "/", urlencode(fields),
                                       {"Content-Type": "application/x-www-form-urlencoded"})
                else:
                    connection.request("GET", "/")
                response = connection.getresponse()
                return response.status, response.read().decode()

            def form(page):
                return re.search('name="token" value="([^"]+)"', page)[1]

            try:
                first = form(request()[1])
                second = form(request()[1])
                status, login = request(token=first, action="login")
                self.assertEqual(status, 200)
                status, accounts = request(token=form(login), action="signin")
                self.assertEqual(status, 200)
                self.assertIn("My Accounts", accounts)
                self.assertEqual(request(token=first, action="login")[0], 409)
                self.assertNotIn("My Accounts", request(token=second, action="planner")[1])
                self.assertIn("Plan rounds", request(token=form(accounts), action="planner")[1])
            finally:
                server.shutdown()


class Walkthrough(unittest.TestCase):
    def setUp(self):
        self.lab = Lab()
        self.act("login")
        self.act("signin")

    def act(self, name, **fields):
        self.lab.act(name, fields)

    def test_new_parent_verifies_then_signs_in_without_workplace_access(self):
        self.act("logout")
        self.act("login")
        self.act("signup")
        with self.assertRaises(PermissionError):
            self.act("signin")
        self.act("verify")
        self.assertIsNone(self.lab.session)
        self.act("signin")
        self.assertFalse(self.lab.session.my_accounts())
        for action in ("site-A", "planner", "family"):
            with self.assertRaises(PermissionError):
                self.act(action)
        self.act("add")
        self.act("register", person=["nia", "eli", "theo"])
        self.act("review")
        self.act("family")
        self.act("find", person=["nia", "theo"])
        self.act("book-0")
        self.assertEqual([a.patient for a in self.lab.booked], ["nia", "theo"])

    def test_registration_then_a_group(self):
        self.act("add")
        self.act("register", person=["maya", "nia", "eli", "theo"])
        self.assertEqual(self.lab.patients(), [])
        self.act("review")
        self.assertEqual(len(self.lab.patients()), 4)
        self.act("family")
        self.act("find", person=self.lab.patients())
        self.assertEqual(self.lab.options[0].end - self.lab.options[0].start, 90)
        self.act("book-0")
        self.assertEqual(len({a.reference for a in self.lab.booked}), 4)
        self.act("accounts")
        with self.assertRaises(PermissionError):
            self.act("book-0")

    def test_selected_patient_is_rechecked(self):
        self.act("add")
        self.act("register", person=["nia", "eli"])
        self.act("review")
        self.act("family")
        self.act("find", person=["nia", "eli"])
        self.lab.store.revoke(next(g.id for g in self.lab.session.my_accounts() if g.subject == "eli"))
        with self.assertRaises(PermissionError):
            self.act("book-0")
        self.assertFalse(self.lab.booked)

    def test_facility_changes_demand_but_not_the_schedule(self):
        self.act("site-A")
        with self.assertRaises(PermissionError):
            self.act("submit", resident=["B1"])
        self.act("submit", resident=["A4"])
        self.act("submit", resident=["A4"])
        self.assertEqual(len(self.lab.requests("A")), 4)
        with self.assertRaises(PermissionError):
            self.lab.routes()
        self.act("accounts")
        self.act("planner")
        plan = self.lab.routes().best
        self.assertEqual(len(plan.scheduled) + len(plan.pending), 8)
        self.assertTrue(plan.pending)
        self.assertFalse(self.lab.booked)

    def test_unknown_visit_duration_remains_pending_even_in_a_long_window(self):
        self.act("site-A")
        self.act("submit", resident=["A5"])
        self.act("accounts")
        self.act("planner")
        self.act("recalculate", start=["home"], end=["office"], minutes=["240"], margin=["25"])
        result = self.lab.routes()
        self.assertEqual(result.best.pending, ("A5",))
        self.assertEqual(result.reasons["A5"], "Duration needs review")
        self.assertGreater(result.best.remaining_minutes, 0)

    def test_planning_does_not_publish_or_unlock_a_site(self):
        self.act("planner")
        result = self.lab.routes()
        self.assertEqual((result.baseline.drive_minutes, result.best.drive_minutes), (65, 45))
        self.assertEqual(len(result.best.scheduled), 7)
        with self.assertRaises(PermissionError):
            self.act("submit", resident=["A4"])
        self.act("accounts")
        self.act("site-B")
        with self.assertRaises(PermissionError):
            self.lab.requests("A")
        self.assertEqual(len(self.lab.requests("B")), 2)
