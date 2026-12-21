"""PP-01. Exercise the registry delivery decision and the portal in one staff journey."""

from dataclasses import replace
import sqlite3
from unittest import TestCase
from unittest.mock import patch

import test_contact_holds as holds
from open_practice.patient_portal.views import Context, Screen
from open_practice.patient_portal.identity import Keycloak
from open_practice.patient_portal.workflows import Held, Portal, SCHEMA
from open_practice.registry import privacy
from open_practice.registry.context import RegistryGrant


STAFF = "registrar"
PATIENT = "patient-x"
EMAIL = "registry@example.invalid"


class RegistryInvitations(TestCase):
    def setUp(self):
        self.registry = holds.ContactHoldTests()
        self.registry.setUp()
        self.addCleanup(self.registry.doCleanups)
        self.registry.instructions.clear()
        self.contacts = [{"version_id": "mail-1", "values": {"address": EMAIL}}]
        self.enterContext(patch.object(privacy.contacts, "project", return_value={"emails": self.contacts}))
        self.day = holds.DAY
        self.patient = dict(holds.PATIENT)
        self.grant = RegistryGrant(
            "staff-user", STAFF, "staff-party", "clinic", "registrar", "human",
            frozenset({privacy.RESOLVE_CAPABILITY}), frozenset({"office"}), True,
        )
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA + """
            INSERT INTO practices VALUES ('clinic',1,'account');
            INSERT INTO people VALUES ('patient-x','clinic','office','Example',1,
                                       'stale@example.invalid',NULL,1,1);
            INSERT INTO grants VALUES ('registrar','clinic','office','invite');
            INSERT INTO grants VALUES ('registrar','clinic','office','assist');
            INSERT INTO grants VALUES ('registrar','clinic','office','verify');
        """)
        self.sent = []
        self.owner_calls = []

    def lookup(self, practice, patient):
        self.assertEqual((practice, patient), ("clinic", PATIENT))
        self.owner_calls.append(patient)
        return self.patient

    def service(self):
        from open_practice.patient_portal.registry_email import RegistryEmail

        owner = RegistryEmail(
            "staff-user", lambda: self.grant, self.lookup, lambda practice: self.day, self.registry.tokens,
        )
        return Portal(self.db, lambda: 1800000000, lambda *row: self.sent.append(row), registry_email=owner,
                      keycloak=Keycloak("https://identity.test/realms/test", "test-portal"))

    def call(self, method, *args, **kw):
        with self.service().command() as service:
            return getattr(service, method)(STAFF, *args, **kw)

    def confirm(self):
        key, state, mask = self.call("preview", PATIENT)
        self.assertEqual((state, mask), ("preview", "r***@example.invalid"))
        self.assertEqual(self.call("advance", key), "confirmed")
        return key

    def restrict(self, party="x", **extra):
        values = privacy.parse_instruction(dict(
            restrictions=["no_email"], source_ref="synthetic-instruction", **extra,
        ))
        self.registry.instructions[party] = [dict(
            fact_id="instruction", version_id="rule-1", sequence=1, active=True,
            effective_on=holds.DAY, effective_through=None, values=values,
        )]

    def stopped(self, key, dispatch):
        self.assertEqual(self.call("advance", key, dispatch=dispatch), "stopped")
        self.registry.instructions.clear()
        with self.assertRaises(Held):
            self.call("advance", key, dispatch=dispatch)
        self.assertEqual(self.sent, [])
        row = self.db.execute("SELECT state,secret FROM invites WHERE id=?", (key,)).fetchone()
        self.assertEqual(tuple(row), ("stopped", None))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM audit WHERE actor=? AND patient=? AND action='email' AND outcome='stopped'",
            (STAFF, PATIENT),
        ).fetchone()[0], 1)

    def test_registry_wins_over_fixture_at_all_three_decisions(self):
        key = self.confirm()
        self.assertEqual(self.call("advance", key, dispatch=True), "sent")
        self.assertEqual(self.owner_calls, [PATIENT]*3)
        self.assertEqual([i[:2] for i in self.sent], [("email", EMAIL)])
        with self.assertRaises(Held):
            self.call("advance", key, dispatch=True)
        self.assertEqual(len(self.sent), 1)
        for table in ("invites", "audit"):
            rows = [tuple(r) for r in self.db.execute("SELECT * FROM "+table)]
            self.assertNotIn(EMAIL, str(rows))
            self.assertNotIn(self.sent[0][2], str(rows))

    def test_permission_change_stops_outstanding_email_at_each_proof_step(self):
        identity = Keycloak("https://identity.test/realms/test", "test-portal")._verified_subject("patient-one")
        for stage in ("pending", "activate"):
            with self.subTest(stage=stage):
                key = self.confirm()
                self.call("advance", key, dispatch=True)
                secret = self.sent[-1][2]
                if stage == "activate":
                    with self.service().command() as service:
                        ticket = service.pending(identity, secret)
                    self.contacts[0]["version_id"] = "replacement"
                else:
                    self.restrict()
                with self.assertRaises(Held), self.service().command() as service:
                    if stage == "activate":
                        service.activate(STAFF, PATIENT, ticket, verified_in_person=True)
                    else:
                        service.pending(identity, secret)
                self.registry.instructions.clear()
                self.contacts[0]["version_id"] = "mail-1"
                with self.assertRaises(Held), self.service().command() as service:
                    service.pending(identity, secret)
                self.assertEqual(tuple(self.db.execute(
                    "SELECT state,secret FROM invites WHERE id=?", (key,)).fetchone()), ("stopped", None))
                for table in ("pending", "access"):
                    self.assertEqual(self.db.execute("SELECT count(*) FROM "+table).fetchone()[0], 0)
        self.restrict()
        key, _, _ = self.call("preview", PATIENT, assisted=True)
        self.call("advance", key)
        self.call("advance", key, dispatch=True)
        with self.service().command() as service:
            ticket = service.pending(identity, self.sent[-1][2])
        self.call("activate", PATIENT, ticket, verified_in_person=True)
        self.assertEqual(self.db.execute("SELECT count(*) FROM access").fetchone()[0], 1)

    def test_no_destination_still_allows_assisted_enrollment(self):
        self.contacts.clear()
        self.assertEqual(self.call("preview", PATIENT)[1:], ("stopped", "Contact held"))
        self.assertEqual(len(self.registry.holds), 1)
        key, state, mask = self.call("preview", PATIENT, assisted=True)
        self.assertEqual((state, mask), ("preview", "In person"))
        self.assertEqual(self.call("advance", key), "confirmed")
        self.assertEqual(self.call("advance", key, dispatch=True), "sent")
        self.assertEqual([i[:2] for i in self.sent], [("assisted", STAFF)])
        self.assertEqual(len(self.owner_calls), 1)

    def test_linked_person_hold_at_confirmation_requires_a_new_invitation(self):
        key = self.call("preview", PATIENT)[0]
        self.restrict("a")
        self.stopped(key, False)
        self.assertEqual(len(self.registry.holds), 1)
        fresh = self.confirm()
        self.assertNotEqual(key, fresh)
        self.assertEqual(self.call("advance", fresh, dispatch=True), "sent")

    def test_exception_expiry_between_confirmation_and_dispatch(self):
        self.restrict(role_exception={"role": "patient", "effective_on": holds.DAY,
                                      "effective_through": "2026-01-03"})
        self.day = "2026-01-03"
        key = self.confirm()
        self.day = "2026-01-04"
        self.stopped(key, True)
        self.assertEqual(len(self.registry.holds), 1)

    def test_new_contact_version_same_mailbox(self):
        key = self.confirm()
        self.contacts[0]["version_id"] = "mail-2"
        self.stopped(key, True)

    def test_new_permission_version_same_mailbox(self):
        key = self.confirm()
        self.restrict(role_exception={"role": "patient", "effective_on": holds.DAY,
                                      "effective_through": "2026-01-04"})
        self.stopped(key, True)

    def test_address_changed(self):
        key = self.confirm()
        self.contacts[0]["values"]["address"] = "changed@example.invalid"
        self.stopped(key, True)

    def test_owner_timeout_requires_fresh_attempt(self):
        key = self.confirm()
        with patch.object(self, "lookup", side_effect=TimeoutError):
            self.assertEqual(self.call("advance", key, dispatch=True), "stopped")
        with self.assertRaises(Held):
            self.call("advance", key, dispatch=True)
        self.assertEqual(self.sent, [])

    def test_registry_authority_withdrawn_before_dispatch(self):
        key = self.confirm()
        prior = self.grant
        self.grant = replace(prior, capabilities=frozenset())
        self.assertEqual(self.call("advance", key, dispatch=True), "stopped")
        self.grant = prior
        with self.assertRaises(Held):
            self.call("advance", key, dispatch=True)
        self.assertEqual(len(self.owner_calls), 2)
        self.assertEqual(self.sent, [])

    def test_scope_and_identity_must_match_both_owners(self):
        grant = self.grant
        for change in (dict(office_ids=frozenset({"other"})), dict(roster_id="other"),
                       dict(practice_id="other"), dict(user_id="other"), dict(active=False)):
            self.grant = replace(grant, **change)
            self.assertEqual(self.call("preview", PATIENT)[1], "stopped")
        self.assertEqual(self.owner_calls, [])
        self.grant = grant
        for field in ("office_id", "patient_id", "practice_id", "active"):
            self.patient = dict(holds.PATIENT, **{field: False if field == "active" else "other"})
            self.assertEqual(self.call("preview", PATIENT)[1], "stopped")
        self.assertEqual(self.sent, [])

    def test_staff_receives_help_when_delivery_stops(self):
        key = self.confirm()
        self.restrict()
        with self.service().command() as service:
            staff = Screen(service, Context("staff", actor=STAFF), "fixture")
            page = staff.handle(dict(op="dispatch", key=key, guard="fixture"))
        self.assertIn("Invitation stopped. Check delivery permission or offer in-person help.", page)
        self.assertIn("Invitation · stopped", page)
        self.assertNotIn("Dispatch invitation", page)
        self.assertNotIn(EMAIL, page)
        self.assertEqual(self.sent, [])

    def test_registry_delivery_projection_keeps_its_existing_shape(self):
        result = privacy.resolve(
            self.patient, self.registry.actor, role="patient", channel="email",
            contact_ref="ordinary", day=self.day, request_id="read", tokens=self.registry.tokens,
        )
        self.assertEqual(result, dict(status="permitted", channel="email", destination=dict(address=EMAIL)))

    def test_missing_registry_patient_cannot_resume_after_restoration(self):
        from open_practice.registry.patients import get_patient

        key = self.confirm()
        with patch.object(self.registry.split.frappe.db, "sql", return_value=[]), patch.object(
            self, "lookup", side_effect=get_patient,
        ):
            self.assertEqual(self.call("advance", key, dispatch=True), "stopped")
        with self.assertRaises(Held):
            self.call("advance", key, dispatch=True)
        self.assertEqual(self.sent, [])
