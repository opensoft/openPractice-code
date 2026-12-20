"""Installed fixture adapters against the isolated portal transaction and synthetic data."""

from contextlib import ExitStack
from dataclasses import replace
from importlib.util import module_from_spec, spec_from_file_location
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from open_practice.patient_portal.workflows import Held, digest, opaque
from open_practice.registry import patients, privacy, transport
from open_practice.registry.context import RegistryAccessDenied, RegistryActor
from open_practice.registry.transport import ApiFault
from synthetic_site import STAFF, Site


def load(name):
    spec = spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def acting(actor, practice="A", office="west"):
    return RegistryActor(actor, actor + "-party", "staff", practice, office)


class InstalledInvitations(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.site = Site(self.stack.enter_context(TemporaryDirectory()))
        self.db = self.stack.enter_context(self.site.connection())
        self.db.execute("CREATE TABLE handoff(invitation TEXT PRIMARY KEY, sealed TEXT NOT NULL)")
        self.people = SimpleNamespace(PatientNotFound=patients.PatientNotFound, get_patient=Mock(
            side_effect=lambda practice, key: dict(active=True, practice_id=practice, office_id="west", patient_id=key),
        ))
        fixture = Mock(A="A", OFF="west", STAFF=STAFF, patients=self.people, pid="a")
        fixture.actor.return_value = acting(STAFF)
        fixture.bench.ROLE = "staff"
        fixture.db.commit.side_effect = self.db.commit
        frappe = Mock()
        frappe.session.user = fixture.bench.REGISTRAR = "registrar"
        frappe.whitelist.side_effect = lambda **kw: lambda fn: fn
        frappe.db.sql.side_effect = self.sql
        api = Mock(ApiFault=transport.ApiFault, opaque_id=transport.opaque_id, closed_fields=transport.closed_fields)
        api.authorize_request.return_value = fixture.actor.return_value
        with patch.dict("sys.modules", {
            "frappe": frappe, "installed_recovery": fixture, "t026_store": SimpleNamespace(Connection=object),
            "cryptography.fernet": SimpleNamespace(Fernet=Mock(), InvalidToken=ValueError),
            "werkzeug.wrappers": Mock(), "open_practice.patient_portal.registry_sessions": Mock(),
            "open_practice.patient_portal.registry_email": Mock(),
            "open_practice.registry.frappe_context": Mock(), "open_practice.registry.api": SimpleNamespace(v1=api),
            "open_practice.registry": SimpleNamespace(audit=Mock(), patients=self.people, privacy=privacy, guarantors=Mock()),
        }):
            self.app = load("_t026")
            from open_practice.patient_portal import staff
            with patch.dict("sys.modules", {"t026_host": SimpleNamespace(_t026=self.app)}):
                self.control = load("t026_control")
        # The shared web module may already be loaded by a different fixture.
        self.stack.enter_context(patch.object(self.app.web, "frappe", frappe))
        self.app.RegistryInvitationConnection = lambda practice: self.db
        self.app.RegistryContacts = Mock(return_value=self.site.registry_email)
        self.app.prepared = Mock()

        def resolve(user, **options):
            if options["capability"] == privacy.RESOLVE_CAPABILITY:
                self.assertEqual((user, options), (frappe.session.user, dict(
                    practice_id="A", office_id="west", capability=privacy.RESOLVE_CAPABILITY, for_update=True,
                )))
                return fixture.actor()
            return self.app.resolve_staff_actor(user, **options)

        def prepared(actor, *, practice_id, office_id, action, subjects):
            self.assertEqual((practice_id, office_id), ("A", "west"))
            self.app.prepared(actor, action, subjects)

        self.stack.enter_context(patch.object(staff, "resolve_staff_actor", resolve))
        self.app.audit.record_portal_response.side_effect = prepared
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
        return self.app.invitation_controller().handle(payload, "A", "request")

    def preview(self, patient="a"):
        return self.request("assist", self.request("status", patient=patient), patient)

    def dispatch(self, patient="a"):
        confirmed = self.request("confirm", self.preview(patient), patient)
        return self.request("dispatch", confirmed, patient)

    def keycloak(self, *identities):
        oidc = SimpleNamespace(principal=Mock(side_effect=identities))
        self.stack.enter_context(patch.dict("sys.modules", {"t026_host": SimpleNamespace(portal_site=oidc)}))
        self.app.frappe.conf.get.return_value = 1
        return oidc

    def test_binding_client_switch_keeps_existing_invitation(self):
        sent = self.dispatch()
        person = self.app.IDP._verified_subject("first")
        self.keycloak(person, replace(person, client="other-client"))
        self.app.prepared.reset_mock()
        with self.assertRaises(ApiFault) as error:
            self.request("revoke", sent)
        self.assertEqual(error.exception.status, 404)
        self.app.prepared.assert_not_called()
        self.assertEqual(self.db.execute("SELECT state FROM invites").fetchone()[0], "sent")
        self.assertTrue(self.control.take_handoff("a"))

    def test_binding_changed_person_cannot_retire_prior_readers_confirmation(self):
        confirmed = self.attempt("dispatch", "assisted")
        self.withdraw_communication()
        self.keycloak(self.app.IDP._verified_subject("first"), self.app.IDP._verified_subject("second"))
        with self.assertRaises(ApiFault) as error:
            self.request("dispatch", confirmed)
        self.assertEqual(error.exception.status, 404)
        self.app.audit.commit_and_anchor.assert_not_called()
        self.app.prepared.assert_not_called()
        self.assertEqual(self.db.execute("SELECT state FROM invites").fetchone()[0], "confirmed")
        self.assertEqual(self.site.count("handoff"), 0)

    def test_binding_missing_person_or_wrong_office_never_opens_the_portal(self):
        sign_in = self.keycloak(None)
        with patch.object(self.app, "RegistryInvitationConnection") as connect:
            for office in ("east", "west"):
                with self.subTest(office=office), self.assertRaises(ApiFault) as error:
                    self.app.invitation_controller().handle(dict(action="status", practice_id="A", office_id=office,
                                                      patient_id="a"), "A", "request")
                self.assertEqual(error.exception.status, 404)
            connect.assert_not_called()
        sign_in.principal.assert_called_once_with("registrar")
        self.app.prepared.assert_not_called()

    def test_binding_changed_person_stops_dispatch_before_delivery(self):
        confirmed = self.attempt("dispatch", "email")
        self.app.retain = Mock()
        self.app.prepared.reset_mock()
        self.keycloak(self.app.IDP._verified_subject("first"), self.app.IDP._verified_subject("second"))
        with self.assertRaises(ApiFault) as error:
            self.request("dispatch", confirmed)
        self.assertEqual(error.exception.status, 404)
        self.app.retain.assert_not_called()
        self.app.prepared.assert_not_called()
        self.assertEqual(self.db.execute("SELECT state FROM invites").fetchone()[0], "confirmed")
        self.assertEqual(self.site.count("handoff"), 0)

    def test_binding_changed_reader_rolls_back_preview(self):
        status = self.request("status")
        self.app.prepared.reset_mock()
        self.app.v1.authorize_request.side_effect = [acting(STAFF), acting("other-west")]
        with self.assertRaises(ApiFault) as error:
            self.request("assist", status)
        self.assertEqual(error.exception.status, 404)
        self.app.prepared.assert_not_called()
        self.assertEqual(self.site.count("invites"), 0)

    def test_binding_expired_sign_in_withholds_status(self):
        self.keycloak(self.app.IDP._verified_subject("first"), Held())
        with self.assertRaises(ApiFault) as error:
            self.request("status")
        self.assertEqual(error.exception.status, 404)
        self.app.prepared.assert_not_called()

    def test_binding_unchanged_sign_in_and_reader_allow_one_status(self):
        person = self.app.IDP._verified_subject("first")
        sign_in = self.keycloak(person, person)
        self.assertEqual(self.request("status")["state"], "none")
        self.assertEqual(sign_in.principal.call_count, 2)
        self.assertEqual(self.app.v1.authorize_request.call_count, 2)
        self.app.prepared.assert_called_once_with(acting(STAFF), "invitation", ["a"])

    def test_status_uses_one_read_and_scheduling_denial_preserves_assistance(self):
        operation = self.app.registry_invitations
        with patch.object(operation, "invitation_state", wraps=operation.invitation_state) as read:
            self.assertEqual(self.request("status")["state"], "none")
            read.assert_called_once()
        self.app.resolve_staff_actor.side_effect = RegistryAccessDenied
        with self.app.WebPortal(self.db, self.app.portal_time, self.app.retain,
                                registry_email=self.site.registry_email).command() as owner:
            with self.assertRaises(Held):
                owner.staff(STAFF, "a", "schedule")
            self.assertEqual(owner.staff(STAFF, "a", "assist")["id"], "a")

    def test_stopped_delivery_refresh_offers_fresh_assistance_only_with_current_grant(self):
        self.app.retain = Mock(side_effect=TimeoutError)
        confirmed = self.attempt("dispatch", "email")
        self.request("dispatch", confirmed)  # The original reply did not reach the view.
        refreshed = self.request("status")
        self.assertEqual(refreshed["state"], "stopped")
        self.assertTrue(refreshed["assist"])
        self.assertFalse(refreshed["held"])
        self.assertIsNone(refreshed["masked"])
        self.site.change("DELETE FROM grants WHERE actor=? AND capability='assist'", STAFF)
        self.assertFalse(self.request("status")["assist"])
        with self.assertRaises(ApiFault) as denied:
            self.request("assist", refreshed)
        self.assertEqual(denied.exception.status, 404)
        self.site.change("INSERT INTO grants VALUES(?,'A','west','assist')", STAFF)
        assisted = self.request("assist", self.request("status"))
        self.assertEqual((assisted["state"], assisted["masked"]), ("preview", "In person"))
        self.assertNotEqual(assisted["revision"], refreshed["revision"])
        self.app.retain.assert_called_once()

    def test_revoked_invitation_refresh_does_not_claim_delivery_failed(self):
        self.request("revoke", self.dispatch())
        refreshed = self.request("status")
        self.assertEqual(refreshed["state"], "stopped")
        self.assertFalse(refreshed["held"])
        self.assertFalse(refreshed["revoke"])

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
        self.app.resolve_staff_actor.return_value = acting(STAFF)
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
        for field in ("role", "roster_id", "party_id"):
            different = replace(acting(STAFF), **{field: "other"})
            with patch.object(self.app, "resolve_staff_actor", return_value=different):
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
        request.is_secure = True
        request.headers = {"Origin": self.app.ORIGIN}
        request.mimetype, request.content_length = "application/x-www-form-urlencoded", 150
        request.cookies = {self.app.COOKIE: "view"}
        fields = dict(op=action, key=key, guard="prior")
        request.form.to_dict.return_value = fields
        request.form.lists.side_effect = lambda: [(k, [v]) for k, v in fields.items()]
        with patch.object(self.app.t026_store, "check_site", create=True), \
                patch.object(self.app, "WebConnection", return_value=self.db), \
                patch.object(self.app, "restore", return_value=("view", "current")), \
                patch.object(self.app.web, "unavailable", side_effect=lambda code: code):
            self.assertEqual(self.app.screen_controller().dispatch(), 403)
            fields.update(key="unrelated", guard="current")
            self.assertEqual(self.app.screen_controller().dispatch(), 403)
            self.app.audit.commit_and_anchor.assert_not_called()
            fields.update(key=key)
            self.assertEqual(self.app.screen_controller().dispatch(), 403)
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

    def test_second_registrar_uses_live_grants_and_their_own_audit_identity(self):
        user, roster = "second-registrar", "other-west"
        self.app.frappe.session.user = user
        self.app.v1.authorize_request.return_value = self.app.fixture.actor.return_value = acting(roster)
        with self.assertRaises(ApiFault) as denied:
            self.request("status")
        self.assertEqual(denied.exception.status, 404)
        self.site.change("INSERT INTO grants VALUES('other-west','A','west','invite')")
        preview = self.request("preview", self.request("status"))
        self.assertEqual(preview["masked"], "s***@example.invalid")
        self.assertFalse(preview["revoke"])
        self.app.prepared.assert_called_with(acting(roster), "invitation", ["a"])
        self.app.retain = Mock()
        self.request("dispatch", self.request("confirm", preview))
        self.app.retain.assert_called_once()
        self.assertEqual(self.app.retain.call_args.args[:2], ("email", "shared@example.invalid"))
        events = self.db.execute("SELECT actor,outcome FROM audit WHERE action='email' ORDER BY rowid")
        self.assertEqual([tuple(r) for r in events], [(roster, s) for s in ("preview", "confirmed", "sent")])
        self.site.change("DELETE FROM grants WHERE actor='other-west' AND capability='invite'")
        with self.assertRaises(ApiFault) as withdrawn:
            self.request("status")
        self.assertEqual(withdrawn.exception.status, 404)
        self.app.retain.assert_called_once()

    def test_one_issuer_cannot_continue_another_issuers_confirmation(self):
        self.site.change("INSERT INTO grants VALUES('other-west','A','west','invite')")
        self.app.retain = Mock()
        preview = self.request("preview", self.request("status"))
        self.app.frappe.session.user = "other"
        self.app.v1.authorize_request.return_value = self.app.fixture.actor.return_value = acting("other-west")
        status = self.request("status")
        self.assertEqual(status["state"], "preview")
        self.assertNotEqual(status["revision"], preview["revision"])
        for current, code in [(preview, 409), (status, 404)]:
            with self.assertRaises(ApiFault) as failure:
                self.request("confirm", current)
            self.assertEqual(failure.exception.status, code)
        self.app.retain.assert_not_called()
        self.app.frappe.session.user = "registrar"
        self.app.v1.authorize_request.return_value = self.app.fixture.actor.return_value = acting(STAFF)
        self.assertEqual(self.request("confirm", preview)["state"], "confirmed")

    def test_reader_and_communication_grants_must_resolve_to_same_human(self):
        self.app.v1.authorize_request.return_value = acting("other-west")
        with self.assertRaises(ApiFault) as mismatch:
            self.request("status")
        self.assertEqual(mismatch.exception.status, 404)
        self.app.prepared.assert_not_called()

    def test_request_is_bound_to_selected_office_even_for_multi_office_issuer(self):
        from open_practice.patient_portal.registry_invitations import InvitationRequest

        self.site.change("INSERT INTO grants VALUES(?,'A','east','invite')", STAFF)
        self.site.change("INSERT INTO grants VALUES(?,'B','west','invite')", STAFF)
        for practice, office, patient, allowed in [
            ("A", "west", "a", True), ("A", "east", "d", True), ("B", "west", "c", True),
            ("A", "east", "a", False), ("A", "west", "c", False), ("B", "west", "a", False),
        ]:
            with self.subTest(practice=practice, office=office, patient=patient):
                actor = acting(STAFF, practice, office)
                request = InvitationRequest.parse(dict(
                    practice_id=practice, office_id=office, patient_id=patient, action="status",
                ), practice)
                report = Mock()
                portal = self.app.Portal(self.db, self.app.portal_time, Mock(), registry_email=self.site.registry_email)
                if allowed:
                    answer = request.execute(portal, actor, lambda: actor, report)
                    self.assertEqual(answer["state"], "none")
                    report.assert_called_once_with(actor, "invitation", [patient])
                else:
                    with self.assertRaises(ApiFault) as held:
                        request.execute(portal, actor, lambda: actor, report)
                    self.assertEqual(held.exception.status, 404)
                    report.assert_not_called()

    def test_registry_operation_rejects_conflicting_practice_and_extra_fields(self):
        from open_practice.patient_portal.registry_invitations import InvitationRequest

        request = dict(practice_id="A", office_id="west", patient_id="a", action="status")
        for change in (dict(practice_id="B"), dict(action="unknown"), dict(actor="reader"),
                       dict(action="dispatch"), dict(revision="unexpected")):
            with self.subTest(change=change), self.assertRaises(ApiFault) as error:
                InvitationRequest.parse(request | change, "A")
            self.assertEqual(error.exception.status, 400)


class VerificationAtThePractice(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.site = Site(directory.name)
        self.staff = acting("verifier")
        self.resolve = Mock(return_value=self.staff)
        self.prepared = Mock()
        self.change = self.site.change
        self.change("INSERT INTO grants VALUES('verifier','A','west','verify')")
        self.ticket = self.pending("a", STAFF)

    def pending(self, patient, actor):
        from synthetic_site import ALICE

        key, _, _ = self.site.call("preview", actor, patient)
        self.site.call("advance", actor, key)
        self.site.call("advance", actor, key, dispatch=True)
        return self.site.call("pending", ALICE, self.site.sent[-1][2])

    def screen(self, op="home", *, patient="a", ticket=None, confirmed=True):
        from open_practice.patient_portal.registry_invitations import RegistryVerification
        from open_practice.patient_portal.views import Context, Screen

        fields = {} if op == "home" else dict(guard="check", op=op, patient=patient, ticket=ticket or self.ticket)
        if fields and confirmed:
            fields["in_person"] = "yes"
        with self.site.command() as portal:
            desk = RegistryVerification(portal, self.staff, self.resolve, self.prepared)
            return Screen(portal, Context("verifier", actor=self.staff.roster_id), "check",
                          verification=desk).handle(fields)

    def test_verifier_sees_only_current_pending_patients_in_the_selected_office(self):
        for person, issuer, practice, office in (("c", "birch-staff", "B", "west"),
                                                 ("d", "east-staff", "A", "east")):
            self.change("INSERT INTO grants VALUES('verifier',?,?,'verify')", practice, office)
            other = self.pending(person, issuer)
            with self.assertRaises(Held):
                self.screen("verify", patient=person, ticket=other)
        self.pending_again()
        page = self.screen()
        self.assertIn("Alice Test", page)
        self.assertEqual(page.count("Activate access"), 1)
        for label in ("Brett Example", "Carol Test", "Dawn Example", "@example", self.ticket,
                      "Invite to portal", "Revoke access", "Invitation ·", "Send arrival link"):
            self.assertNotIn(label, page)
        self.prepared.assert_called_once_with(self.staff, "verification", ["a"])
        self.site.now += 600
        self.assertIn("No pending verifications", self.screen())
        self.prepared.assert_called_once()

    def pending_again(self):
        from synthetic_site import ALICE

        # Another pending reference for the same invitation must not duplicate the patient.
        self.site.call("pending", ALICE, self.site.sent[0][2])

    def test_explicit_proof_is_required_and_the_audit_records_the_independent_verifier_once(self):
        with self.assertRaises(Held):
            self.screen("verify", confirmed=False)
        page = self.screen("verify")
        self.assertIn("Access activated", page)
        self.assertIn("No pending verifications", page)
        with self.assertRaises(Held):
            self.screen("verify")
        with self.site.connection() as db:
            actors = db.execute("SELECT actor,patient FROM audit WHERE action='identity' AND outcome='verified'")
            self.assertEqual([tuple(row) for row in actors], [("verifier", "a")])
        self.assertEqual(self.site.count("access"), 1)
        self.assertEqual(self.site.count("pending"), 0)

    def test_a_read_grant_alone_never_activates_a_pending_sign_in(self):
        self.screen()
        self.change("DELETE FROM grants WHERE actor='verifier'")
        for op in ("home", "verify"):
            with self.assertRaises(Held):
                self.screen(op)
        self.assertEqual(self.site.count("access"), 0)
        self.assertEqual(self.site.count("pending"), 1)

    def test_changed_reader_before_response_rolls_back_activation_and_proof(self):
        self.resolve.side_effect = [self.staff, replace(self.staff, party_id="other")]
        with self.assertRaises(Held):
            self.screen("verify")
        self.prepared.assert_not_called()
        self.assertEqual(self.site.count("access"), 0)
        self.assertEqual(self.site.count("pending"), 1)
        self.resolve.side_effect = None
        self.assertIn("Access activated", self.screen("verify"))

    def test_verifier_operations_do_not_include_invitation_or_access_management(self):
        for action in ("invite", "assist_invite", "issue", "revoke", "confirm", "dispatch", "detail"):
            with self.assertRaises(Held):
                self.screen(action)
        self.prepared.assert_not_called()
        self.assertEqual(self.site.count("pending"), 1)
        self.assertEqual(len(self.site.sent), 1)
