"""Installed fixture adapters against the isolated portal transaction and synthetic data."""

from importlib.util import module_from_spec, spec_from_file_location
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice
from open_practice.patient_portal.workflows import Held, digest, opaque
from open_practice.registry import patients, transport
from open_practice.registry.context import RegistryAccessDenied
from synthetic_site import STAFF, Site


def load(name):
    spec = spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class InstalledInvitations(TestCase):
    def setUp(self):
        self.site = Site(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(self.site.connection())
        self.db.execute("CREATE TABLE handoff(invitation TEXT PRIMARY KEY, sealed TEXT NOT NULL)")
        self.people = SimpleNamespace(PatientNotFound=patients.PatientNotFound, get_patient=Mock(
            side_effect=lambda practice, key: dict(active=True, practice_id=practice, office_id="west", patient_id=key),
        ))
        fixture = Mock(A="A", OFF="west", STAFF=STAFF, patients=self.people, pid="a")
        fixture.actor.return_value = SimpleNamespace(roster_id=STAFF)
        fixture.db.commit.side_effect = self.db.commit
        frappe = Mock()
        frappe.session.user = fixture.bench.REGISTRAR = "registrar"
        frappe.whitelist.side_effect = lambda **kw: lambda fn: fn
        frappe.db.sql.side_effect = self.sql
        api = Mock(ApiFault=transport.ApiFault, opaque_id=transport.opaque_id, closed_fields=transport.closed_fields)
        with patch.dict("sys.modules", {
            "frappe": frappe, "installed_recovery": fixture, "t026_store": SimpleNamespace(Connection=object),
            "cryptography.fernet": SimpleNamespace(Fernet=Mock(), InvalidToken=ValueError),
            "werkzeug.wrappers": Mock(), "open_practice.patient_portal.registry_sessions": Mock(),
            "open_practice.patient_portal.registry_email": Mock(),
            "open_practice.registry.frappe_context": Mock(), "open_practice.registry.api": SimpleNamespace(v1=api),
            "open_practice.registry": SimpleNamespace(audit=Mock(), patients=self.people, guarantors=Mock()),
        }):
            self.app = load("_t026")
            with patch.object(open_practice, "_t026", self.app, create=True):
                self.control = load("t026_control")
        self.app.RegistryInvitationConnection = lambda practice: self.db
        self.app.RegistryContacts = Mock(return_value=self.site.registry_email)
        self.app.prepared = Mock()
        self.app.portal_time = lambda: self.site.now
        sealed = {}
        self.app.cipher = Mock()
        self.app.cipher.return_value.encrypt.side_effect = lambda raw: sealed.setdefault(raw, opaque().encode())
        self.app.cipher.return_value.decrypt.side_effect = lambda body, ttl: next(
            raw for raw, token in sealed.items() if token == body
        )

    def sql(self, query, args=()):
        query = query.replace("t026_", "").replace(" FOR UPDATE", "").replace("%s", "?")
        return self.db.execute(query, args).fetchall()

    def request(self, action, previous=None, patient="a"):
        payload = dict(action=action, practice_id="A", office_id="west", patient_id=patient)
        if previous:
            payload["revision"] = previous["revision"]
        return self.app.registry_invitation(payload, "A", "request")

    def preview(self, patient="a"):
        return self.request("assist", self.request("status", patient=patient), patient)

    def dispatch(self, patient="a"):
        confirmed = self.request("confirm", self.preview(patient), patient)
        return self.request("dispatch", confirmed, patient)

    def test_status_uses_one_read_and_scheduling_denial_preserves_assistance(self):
        with patch.object(self.app, "invitation_state", wraps=self.app.invitation_state) as read:
            self.assertEqual(self.request("status")["state"], "none")
            read.assert_called_once()
        self.app.resolve_staff_actor.side_effect = RegistryAccessDenied
        with self.app.WebPortal(self.db, self.app.portal_time, self.app.retain,
                                registry_email=self.site.registry_email).command() as owner:
            with self.assertRaises(Held):
                owner.staff(STAFF, "a", "schedule")
            self.assertEqual(owner.staff(STAFF, "a", "assist")["id"], "a")

    def test_disabled_dispatch_retires_only_the_displayed_attempt(self):
        earlier = self.request("confirm", self.preview())
        current = self.request("confirm", self.preview())
        other = self.request("confirm", self.preview("b"), "b")
        self.site.change("UPDATE practices SET enabled=0 WHERE id='A'")
        self.app.prepared.reset_mock()
        for request in (earlier, other):
            with self.assertRaises(transport.ApiFault) as denied:
                self.request("dispatch", request)
            self.assertEqual(denied.exception.status, 404)
        self.assertEqual(self.request("dispatch", current), {"available": False})
        self.app.prepared.assert_not_called()
        self.site.change("UPDATE practices SET enabled=1 WHERE id='A'")
        self.assertEqual(self.request("status")["state"], "stopped")
        with self.assertRaises(transport.ApiFault) as stale:
            self.request("dispatch", current)
        self.assertEqual(stale.exception.status, 409)
        self.assertEqual(self.request("status", patient="b")["state"], "confirmed")
        self.assertEqual(self.site.count("handoff"), 0)

    def attempt(self, action, channel, patient="a"):
        start = "assist" if channel == "assisted" else "preview"
        current = self.request(start, self.request("status", patient=patient), patient)
        return self.request("confirm", current, patient) if action == "dispatch" else current

    def withdraw_communication(self, error=RegistryAccessDenied):
        self.app.prepared.reset_mock()
        self.app.audit.commit_and_anchor.reset_mock()
        self.app.fixture.actor.side_effect = error
        self.app.resolve_staff_actor.return_value = SimpleNamespace(
            roster_id=STAFF, role=self.app.fixture.bench.ROLE, practice_id="A", office_id="west",
        )
        self.app.audit.commit_and_anchor.side_effect = lambda practice: self.db.commit()

    def test_withdrawn_communication_stops_only_the_current_confirmation(self):
        old = self.preview()
        current = self.preview()
        other = self.preview("b")
        self.withdraw_communication()
        for previous in (old, other, current, current):
            with self.assertRaises(transport.ApiFault) as failure:
                self.request("confirm", previous)
            self.assertEqual(failure.exception.status, 404)
        self.app.audit.commit_and_anchor.assert_called_once_with("A")
        self.app.prepared.assert_not_called()
        self.app.fixture.actor.side_effect = None
        self.assertEqual(self.request("status")["state"], "stopped")
        self.assertEqual(self.request("status", patient="b")["state"], "preview")
        with self.assertRaises(transport.ApiFault):
            self.request("confirm", current)
        self.assertEqual(self.site.count("handoff"), 0)

    def test_withdrawn_communication_commits_only_matching_registry_dispatch_stop(self):
        self.assert_withdrawn_registry_stop("dispatch", "email", RegistryAccessDenied)

    def assert_withdrawn_registry_stop(self, action, channel, error):
        current = self.attempt(action, channel)
        other = self.attempt(action, channel, "b")
        baseline, = self.db.execute("SELECT MAX(rowid) FROM audit").fetchone()
        self.withdraw_communication(error)

        def denied(previous):
            with self.assertRaises(transport.ApiFault) as failure:
                self.request(action, previous)
            self.assertEqual(failure.exception.status, 404)

        denied(other)
        with patch.object(self.app.resolve_staff_actor.return_value, "role", "other"):
            denied(current)
        with patch.object(self.app.resolve_staff_actor.return_value, "roster_id", "other"):
            denied(current)
        self.app.audit.commit_and_anchor.assert_not_called()
        denied(current)
        denied(current)
        self.app.resolve_staff_actor.assert_called_with(
            "registrar", practice_id="A", office_id="west", capability="patient.read", for_update=True,
        )
        self.app.audit.commit_and_anchor.assert_called_once_with("A")
        self.app.prepared.assert_not_called()
        self.app.fixture.actor.side_effect = None
        self.assertEqual(self.request("status")["state"], "stopped")
        self.assertEqual(self.request("status", patient="b")["state"], other["state"])
        with self.assertRaises(transport.ApiFault) as stale:
            self.request(action, current)
        self.assertEqual(stale.exception.status, 409)
        self.assert_stops(baseline, channel, ["a"])

    def test_withdrawn_communication_screen_dispatch_requires_current_guard_and_key(self):
        self.assert_withdrawn_screen_stop("dispatch")

    def test_withdrawn_communication_screen_confirm_requires_current_guard_and_key(self):
        self.assert_withdrawn_screen_stop("confirm")

    def assert_withdrawn_screen_stop(self, action, channel="assisted", error=RegistryAccessDenied):
        current = self.attempt(action, channel)
        key, = self.db.execute("SELECT id FROM invites WHERE patient='a' ORDER BY rowid DESC LIMIT 1").fetchone()
        baseline, = self.db.execute("SELECT MAX(rowid) FROM audit").fetchone()
        self.withdraw_communication(error)
        request = self.app.frappe.request
        request.method, request.host, request.query_string = "POST", "127.0.0.1:8443", b""
        request.headers = {"Origin": self.app.ORIGIN}
        request.mimetype, request.content_length = "application/x-www-form-urlencoded", 150
        request.cookies = {self.app.COOKIE: "view"}
        fields = dict(op=action, key=key, guard="prior")
        request.form.to_dict.return_value = fields
        request.form.lists.side_effect = lambda: [(k, [v]) for k, v in fields.items()]
        with patch.object(self.app.t026_store, "check_site", create=True), \
                patch.object(self.app, "WebConnection", return_value=self.db), \
                patch.object(self.app, "restore", return_value=("view", "current")), \
                patch.object(self.app, "unavailable", side_effect=lambda code: code):
            self.assertEqual(self.app.screen(), 403)
            fields.update(key="unrelated", guard="current")
            self.assertEqual(self.app.screen(), 403)
            self.app.audit.commit_and_anchor.assert_not_called()
            fields.update(key=key)
            self.assertEqual(self.app.screen(), 403)
        self.app.audit.commit_and_anchor.assert_called_once_with("A")
        self.app.prepared.assert_not_called()
        self.app.fixture.actor.side_effect = None
        self.assertEqual(self.request("status")["state"], "stopped")
        with self.assertRaises(transport.ApiFault) as stale:
            self.request(action, current)
        self.assertEqual(stale.exception.status, 409)
        self.assert_stops(baseline, channel, ["a"])

    def assert_stops(self, baseline, channel, patients):
        stops = self.db.execute("SELECT patient FROM audit WHERE rowid>? AND action=? AND outcome='stopped'",
                                (baseline, channel))
        self.assertCountEqual([row["patient"] for row in stops], patients)
        self.assertEqual(self.site.count("handoff"), 0)

    def test_missing_patient_role_stays_stopped_on_both_staff_paths(self):
        self.assert_patient_read_stop("confirm", "assisted", patients.PatientNotFound)

    def test_registry_read_interruption_stays_stopped_on_both_staff_paths(self):
        checks = (self.assert_patient_read_stop, self.assert_withdrawn_registry_stop, self.assert_withdrawn_screen_stop)
        for check, action, channel, error in product(checks, ("confirm", "dispatch"), ("email", "assisted"),
                                                     (TimeoutError, ConnectionError)):
            with self.subTest(check=check.__name__, action=action, channel=channel, error=error):
                with patch.object(self.app, "retain") as deliver:
                    check(action, channel, error)
                    deliver.assert_not_called()

    def assert_patient_read_stop(self, action, channel, error):
        current = self.attempt(action, channel)
        other = self.attempt(action, channel, "b")
        key, = self.db.execute("SELECT id FROM invites WHERE patient='b' ORDER BY rowid DESC LIMIT 1").fetchone()
        baseline, = self.db.execute("SELECT MAX(rowid) FROM audit").fetchone()
        with patch.object(self.people, "get_patient", side_effect=error):
            self.assertEqual(self.request(action, current), {"available": False})
            with self.app.WebPortal(self.db, self.app.portal_time, self.app.retain,
                                    registry_email=self.site.registry_email).command() as owner:
                self.assertEqual(owner.advance(STAFF, key, dispatch=action == "dispatch"), "stopped")
        for patient, previous in (("a", current), ("b", other)):
            self.assertEqual(self.request("status", patient=patient)["state"], "stopped")
            with self.assertRaises(transport.ApiFault) as stale:
                self.request(action, previous, patient)
            self.assertEqual(stale.exception.status, 409)
        self.assert_stops(baseline, channel, ["a", "b"])

    def test_only_current_handoff_is_consumed_once_per_patient(self):
        self.dispatch()
        self.dispatch("b")
        self.assertEqual(self.site.count("handoff"), 2)
        self.dispatch()  # An unread prior attempt cannot block the next one.
        expected = self.db.execute("SELECT secret FROM invites WHERE patient='a' AND state='sent'").fetchone()[0]
        code = self.control.take_handoff("a")
        self.assertEqual(digest(code), expected)
        self.assertIsNone(self.control.take_handoff("a"))
        self.assertTrue(self.control.take_handoff("b"))
        self.assertIsNone(self.control.take_handoff("b"))

    def test_revoked_or_expired_handoff_never_returns_a_code(self):
        self.request("revoke", self.dispatch())
        self.assertIsNone(self.control.take_handoff("a"))
        self.dispatch()
        self.site.now += 86400
        self.assertIsNone(self.control.take_handoff("a"))
