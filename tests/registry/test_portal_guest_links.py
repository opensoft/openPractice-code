"""PP-08. Registry decisions for signed-out visit email and Patient Money View texts."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

import test_portal_invitations as invitations
from open_practice.patient_portal.views import Context, Screen
from open_practice.patient_portal.workflows import Held
from open_practice.registry import privacy
from open_practice.registry.patients import PatientNotFound


STAFF, PATIENT = invitations.STAFF, invitations.PATIENT
SMS = "+13035550164"


class GuestContacts(TestCase):
    def setUp(self):
        self.site = invitations.RegistryInvitations()
        self.addCleanup(self.site.doCleanups)
        self.site.setUp()
        self.phone = {"version_id": "phone-v1", "values": {"number": SMS, "use": "mobile", "preferred": True}}
        self.enterContext(patch.object(privacy.contacts, "project", return_value={
            "emails": self.site.contacts, "phones": [self.phone],
        }))
        self.db = self.site.db
        self.db.executescript("""
            UPDATE practices SET enabled=0;
            UPDATE people SET sms='+13035550150';
            INSERT INTO grants VALUES ('registrar','clinic','office','issue_visit');
            INSERT INTO grants VALUES ('registrar','clinic','office','issue_payment');
            INSERT INTO slots VALUES('s','clinic','office','Example','West',1800003600,1800004200,
                                     'America/Denver',1,0,0,'Bring your ID',1);
            INSERT INTO visits VALUES('v','patient-x','s','confirmed',1,'fixture',1);
            INSERT INTO money VALUES('m','patient-x',1275,'Visit share',1,1,1,1);
        """)

    def invoke(self, method, *args):
        with self.site.service().command() as service:
            return getattr(service, method)(*args)

    def issue(self, purpose):
        return self.invoke("issue", STAFF, PATIENT, purpose, "v" if purpose == "visit" else "m")

    def send(self, purpose):
        self.assertTrue(self.issue(purpose))
        return self.site.sent[-1][2]

    def restrict(self, channel, party="x", **extra):
        rule = privacy.parse_instruction(dict(restrictions=[channel], source_ref="fixture", **extra))
        self.site.registry.instructions[party] = [dict(
            fact_id="policy", version_id="policy-v1", sequence=1, active=True, values=rule,
            effective_on=invitations.holds.DAY, effective_through=None,
        )]

    def refused(self, method, *args):
        with self.assertRaises(Held):
            self.invoke(method, *args)

    def test_registry_destinations_and_patient_only_scope_without_portal(self):
        visit, payment = self.send("visit"), self.send("payment")
        self.assertEqual([row[:2] for row in self.site.sent], [
            ("visit", invitations.EMAIL), ("payment", SMS),
        ])
        self.refused("guest", visit, "payment")
        self.refused("guest", payment, "visit")
        self.site.grant = None  # A guest does not need the sending staff user's session.
        self.assertEqual(self.invoke("guest", visit, "visit"), {"instructions": "Bring your ID", "done": False})
        self.assertEqual(self.invoke("guest", payment, "payment"),
                         {"amount": 1275, "explanation": "Visit share", "pending": False, "can_retry": True})
        self.assertEqual(self.invoke("guest_ack", visit), "Acknowledged")
        checkout = self.invoke("guest_checkout", payment)
        self.assertEqual(self.invoke("guest_checkout", payment), checkout)
        self.assertEqual(self.db.execute("SELECT count(*) FROM checkout").fetchone()[0], 1)
        for table in ("access", "invites", "pending", "paid"):
            self.assertEqual(self.db.execute("SELECT count(*) FROM "+table).fetchone()[0], 0)
        for table in ("audit", "links"):
            saved = repr([tuple(row) for row in self.db.execute("SELECT * FROM "+table)])
            for value in (SMS, invitations.EMAIL, visit, payment):
                self.assertNotIn(value, saved)

    def test_staff_scope_and_registry_contact_permission_both_required(self):
        self.site.grant = replace(self.site.grant, office_ids=frozenset({"another"}))
        self.assertIsNone(self.issue("payment"))
        self.assertIsNone(self.issue("visit"))
        self.assertEqual(self.site.owner_calls, [])
        self.assertEqual(self.site.sent, [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM links").fetchone()[0], 0)

    def test_no_payment_to_a_guarantor_when_patient_texts_are_blocked(self):
        self.restrict("no_text_messages", role_exception={
            "role": "guarantor", "effective_on": invitations.holds.DAY, "effective_through": "2026-01-10",
        })
        self.assertIsNone(self.issue("payment"))
        self.assertEqual(self.site.sent, [])
        self.assertEqual(len(self.site.registry.holds), 1)
        self.send("visit")

    def test_visit_hold_shows_assistance_and_does_not_send(self):
        self.restrict("no_email", "a")
        with self.site.service().command() as service:
            page = Screen(service, Context("staff", actor=STAFF), "fixture").handle(
                dict(op="issue", patient=PATIENT, target="v", purpose="visit", guard="fixture",
                     version="1/1", nonce="first"))
        self.assertIn("Delivery held", page)
        self.assertNotIn("Link issued", page)
        self.assertEqual(self.site.sent, [])
        self.assertEqual(self.invoke("assist", STAFF, PATIENT, "v", "1/1"), "Acknowledged")

    def test_email_hold_stops_acknowledgment_only_and_cannot_revive(self):
        visit, payment = self.send("visit"), self.send("payment")
        self.restrict("no_email", "a")
        self.refused("guest_ack", visit)
        self.assertEqual(self.db.execute("SELECT count(*) FROM acknowledgments").fetchone()[0], 0)
        self.assertTrue(self.invoke("guest_checkout", payment))
        self.site.registry.instructions.clear()
        self.refused("guest", visit, "visit")
        self.assertEqual(self.invoke("guest_ack", self.send("visit")), "Acknowledged")

    def test_text_hold_stops_checkout_only_and_cannot_revive(self):
        visit, payment = self.send("visit"), self.send("payment")
        self.restrict("no_text_messages")
        self.refused("guest_checkout", payment)
        self.assertEqual(self.db.execute("SELECT count(*) FROM checkout").fetchone()[0], 0)
        self.assertEqual(self.invoke("guest_ack", visit), "Acknowledged")
        self.site.registry.instructions.clear()
        self.refused("guest", payment, "payment")
        self.assertTrue(self.invoke("guest_checkout", self.send("payment")))

    def test_contact_revisions_and_registry_patient_scope(self):
        visit, payment = self.send("visit"), self.send("payment")
        self.site.contacts[0]["version_id"] = "mail-2"
        self.refused("guest", visit, "visit")
        self.assertEqual(self.invoke("guest", payment, "payment")["amount"], 1275)
        self.phone["version_id"] = "phone-v2"
        self.refused("guest_checkout", payment)
        visit = self.send("visit")
        self.site.patient["office_id"] = "other"
        self.refused("guest_ack", visit)
        self.site.patient["office_id"] = "office"
        self.refused("guest", visit, "visit")
        self.assertEqual(self.db.execute("SELECT sum(revoked) FROM links").fetchone()[0], 3)

    def test_outage_holds_without_replaying_and_missing_role_revokes(self):
        payment = self.send("payment")
        with patch.object(self.site, "lookup", side_effect=TimeoutError):
            self.refused("guest_checkout", payment)
            self.assertIsNone(self.issue("visit"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM checkout").fetchone()[0], 0)
        self.assertFalse(self.invoke("guest", payment, "payment")["pending"])
        with patch.object(self.site, "lookup", side_effect=PatientNotFound):
            self.refused("guest", payment, "payment")
        self.refused("guest_checkout", payment)

    def test_denied_command_persists_only_contact_revocation(self):
        visit, payment = self.send("visit"), self.send("payment")
        self.restrict("no_text_messages")
        with self.assertRaises(Held), self.site.service().command() as service:
            service.guest_ack(visit)
            service.guest_checkout(payment)
        self.assertEqual(self.db.execute("SELECT count(*) FROM acknowledgments").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM checkout").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT sum(revoked) FROM links").fetchone()[0], 1)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM audit WHERE action='guest_payment' AND outcome='contact_changed'"
        ).fetchone()[0], 1)

    def test_guest_pages_keep_practice_help_without_app_branding(self):
        for purpose in ("payment", "visit"):
            secret = self.send(purpose)
            with self.site.service().command() as service:
                screen = Screen(service, Context("guest"), "fixture",
                                scheduling_phone="+1 (720) 555-0130", billing_phone="720.555.0131")
                page = screen.handle(dict(op=purpose, secret=secret, guard="fixture"))
            self.assertIn('href="tel:+17205550130">Call scheduling</a>', page)
            self.assertIn('href="tel:7205550131">Call billing</a>', page)
            self.assertNotIn("HealthLinc", page)
            self.assertNotIn(secret, page)

    def extra_bill(self):
        self.db.execute("INSERT INTO money VALUES('second','patient-x',875,'Second',1,1,1,1)")
        self.db.commit()
        self.assertTrue(self.invoke("issue", STAFF, PATIENT, "payment", "second"))
        return self.site.sent[-1][2]

    def test_staff_observed_contact_hold_cannot_revive_prior_grants(self):
        visit, first, second = self.send("visit"), self.send("payment"), self.extra_bill()
        self.restrict("no_text_messages", "a")
        self.assertIsNone(self.issue("payment"))
        self.site.registry.instructions.clear()
        self.refused("guest", first, "payment")
        self.refused("guest_checkout", second)
        self.assertEqual(self.invoke("guest_ack", visit), "Acknowledged")
        self.assertEqual(len(self.site.sent), 3)

    def test_guest_observed_contact_hold_stops_other_bills_for_same_contact(self):
        first, second = self.send("payment"), self.extra_bill()
        self.restrict("no_text_messages")
        self.refused("guest_checkout", first)
        self.site.registry.instructions.clear()
        self.refused("guest_checkout", second)
        self.assertEqual(self.db.execute("SELECT count(*) FROM checkout").fetchone()[0], 0)

    def test_changed_phone_does_not_cancel_a_fresh_link_to_the_new_phone(self):
        first = self.send("payment")
        self.phone["values"]["number"] = "+13035550163"
        self.phone["version_id"] = "new"
        second = self.extra_bill()
        self.refused("guest", first, "payment")
        self.assertEqual(self.invoke("guest", second, "payment")["amount"], 875)

    def test_staff_outage_does_not_revoke_valid_guest_links(self):
        payment = self.send("payment")
        with patch.object(self.site, "lookup", side_effect=ConnectionError):
            self.assertIsNone(self.issue("payment"))
        self.site.grant = None
        self.assertIsNone(self.issue("payment"))
        self.assertEqual(self.invoke("guest", payment, "payment")["amount"], 1275)
        self.assertEqual(len(self.site.sent), 1)

    def cycle_policy(self, restriction, party="x"):
        """The registry keeps all versions when staff lift a restriction."""
        self.restrict(restriction, party)
        rows = self.site.registry.instructions[party]
        rows.append(dict(rows[0], active=False, sequence=2, version_id="released-" + party))

    def test_lifted_email_hold_between_reads_retires_open_visit_only(self):
        visit, payment = self.send("visit"), self.send("payment")
        self.cycle_policy("no_email")
        self.refused("guest_ack", visit)
        self.assertEqual(self.invoke("guest", payment, "payment")["amount"], 1275)
        self.assertEqual(self.invoke("guest_ack", self.send("visit")), "Acknowledged")

    def test_lifted_linked_text_hold_between_reads_stops_both_bills_only(self):
        visit, first, second = self.send("visit"), self.send("payment"), self.extra_bill()
        self.cycle_policy("no_text_messages", "a")
        self.refused("guest_checkout", first)
        self.refused("guest", second, "payment")
        self.assertEqual(self.invoke("guest_ack", visit), "Acknowledged")
        self.assertTrue(self.invoke("guest_checkout", self.send("payment")))

    def test_future_text_hold_does_not_stop_current_guest(self):
        payment = self.send("payment")
        self.restrict("no_text_messages")
        row = self.site.registry.instructions["x"][0]
        row["effective_on"] = "2099-01-01"
        self.assertEqual(self.invoke("guest", payment, "payment")["amount"], 1275)

    def test_same_day_release_after_confirmation_requires_new_invitation(self):
        self.db.execute("UPDATE practices SET enabled=1")
        self.db.commit()
        key = self.site.confirm()
        self.cycle_policy("no_email")
        self.assertEqual(self.site.call("advance", key, dispatch=True), "stopped")
        self.assertEqual(self.site.sent, [])
        fresh = self.site.confirm()
        self.assertEqual(self.site.call("advance", fresh, dispatch=True), "sent")
        self.assertEqual(len(self.site.sent), 1)

    def test_completed_text_hold_between_reads_does_not_stop_invitation(self):
        self.db.execute("UPDATE practices SET enabled=1")
        self.db.commit()
        key = self.site.confirm()
        self.cycle_policy("no_text_messages")
        self.assertEqual(self.site.call("advance", key, dispatch=True), "sent")

    def test_intervening_dated_contact_removal_is_channel_specific(self):
        visit, payment = self.send("visit"), self.send("payment")
        history = [dict(fact_kind="phone", version_id="revoked", effective_on=invitations.holds.DAY,
                        effective_through=None, active=False)]
        with patch.object(privacy.contacts, "project", return_value={
            "emails": self.site.contacts, "phones": [self.phone], "history": history,
        }):
            self.refused("guest_checkout", payment)
            self.assertEqual(self.invoke("guest_ack", visit), "Acknowledged")
            fresh = self.send("payment")
            self.assertTrue(self.invoke("guest_checkout", fresh))
