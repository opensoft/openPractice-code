"""Patient and guest service contract tests with real SQL commits across connections."""

from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from unittest import TestCase
from threading import Barrier

from open_practice.patient_portal.workflows import Held
from synthetic_site import ALICE, BOB, START, STAFF, Site


class Journeys(TestCase):
    def setUp(self):
        path = TemporaryDirectory()
        self.addCleanup(path.cleanup)
        self.s = Site(path.name)
        self.call = self.s.call

    def deny(self, *args, **kwargs):
        with self.assertRaises(Held):
            self.call(*args, **kwargs)

    def race(self, first, second):
        barrier = Barrier(2)

        def run(fn):
            barrier.wait(timeout=8)
            try:
                return fn()
            except Held:
                return "held"
        with ThreadPoolExecutor(2) as pool:
            return list(pool.map(run, [first, second]))

    def sent(self):
        key, _, _ = self.call("preview", STAFF, "a")
        self.call("advance", STAFF, key)
        self.call("advance", STAFF, key, dispatch=True)
        return self.s.sent[-1][2]

    def issue(self, purpose, target):
        ref = self.call("issue", STAFF, "a", purpose, target)
        return ref, self.s.sent[-1][2]

    def test_commit_failure_does_not_publish_delivery(self):
        from contextlib import contextmanager
        from sqlite3 import OperationalError
        from unittest.mock import Mock, patch
        key = self.call("preview", STAFF, "a")[0]
        self.call("advance", STAFF, key)
        before = self.s.count("audit")
        connection = self.s.connection

        @contextmanager
        def broken():
            with connection() as db:
                wrapped = Mock(wraps=db)
                wrapped.commit.side_effect = OperationalError("failed commit")
                yield wrapped

        with patch.object(self.s, "connection", broken):
            with self.assertRaises(OperationalError):
                self.call("advance", STAFF, key, dispatch=True)
            with self.assertRaises(OperationalError):
                self.call("issue", STAFF, "a", "payment", "a1")
        self.assertEqual(self.s.sent, [])
        self.assertEqual(self.s.count("audit"), before)
        self.assertEqual(self.s.count("links"), 0)
        self.assertEqual(self.call("advance", STAFF, key, dispatch=True), "sent")
        self.assertEqual(len(self.s.sent), 1)

    def test_dispatch_timeout_retires_only_that_confirmation(self):
        for assisted, error in ((False, TimeoutError), (True, ConnectionError)):
            with self.subTest(assisted=assisted):
                other, _, _ = self.call("preview", STAFF, "b")
                key, _, _ = self.call("preview", STAFF, "a", assisted=assisted)
                self.assertEqual(self.call("advance", STAFF, key), "confirmed")
                refused = []

                def unavailable(channel, destination, value):
                    refused.append(value)
                    raise error()

                with self.assertRaises(Held):
                    with self.s.command() as api:
                        api.deliver = unavailable
                        api.advance(STAFF, key, dispatch=True)
                self.assertEqual(len(refused), 1)
                self.deny("advance", STAFF, key, dispatch=True)
                self.deny("pending", ALICE, refused[0])
                self.assertEqual(self.call("advance", STAFF, other), "confirmed")
                with self.s.connection() as db:
                    row = db.execute("SELECT state,secret FROM invites WHERE id=?", (key,)).fetchone()
                    self.assertEqual(tuple(row), ("stopped", None))
                    events = db.execute("SELECT outcome FROM audit WHERE patient='a' AND actor=? "
                                        "AND action=? ORDER BY rowid", (STAFF, "assisted" if assisted else "email"))
                    self.assertEqual([event[0] for event in events], ["preview", "confirmed", "stopped"])
                self.assertFalse(self.s.sent)
        self.assertTrue(self.s.enroll(assisted=True))
        self.assertEqual(len(self.s.sent), 1)

    def test_scope_and_delivery_stop(self):
        for who in ("c", "d"):
            self.deny("preview", STAFF, who)
        self.deny("preview", "lead", "a")
        for dispatch in (False, True):
            key, _, _ = self.call("preview", STAFF, "a")
            if dispatch:
                self.call("advance", STAFF, key)
            for destination in ("changed@example.invalid", "shared@example.invalid"):
                self.s.change("UPDATE people SET email=?,email_revision=email_revision+1 WHERE id='a'", destination)
            self.deny("advance", STAFF, key, dispatch=dispatch)
        key, _, _ = self.call("preview", STAFF, "a")
        self.call("advance", STAFF, key)
        self.s.change("DELETE FROM grants WHERE actor=? AND capability='invite'", STAFF)
        self.deny("advance", STAFF, key, dispatch=True)
        self.assertFalse(self.s.sent)

    def test_reissue_and_revocation_retire_only_the_intended_attempt(self):
        token = self.sent()
        ticket = self.call("pending", BOB, token)
        older = self.call("outstanding", STAFF, "a")
        newer = self.sent()
        self.assertEqual(self.s.count("pending"), 0)
        self.deny("pending", BOB, token)
        self.deny("activate", STAFF, "a", ticket, verified_in_person=True)
        current = self.call("outstanding", STAFF, "a")
        self.assertNotEqual(older, current)
        self.deny("revoke_invitation", STAFF, "a", older)
        self.deny("revoke_invitation", STAFF, "b", current)
        self.deny("revoke_invitation", "lead", "a", current)
        retry = self.call("pending", ALICE, newer)
        self.call("revoke_invitation", STAFF, "a", current)
        self.assertEqual(self.s.count("pending"), 0)
        self.deny("pending", ALICE, newer)
        self.deny("activate", STAFF, "a", retry, verified_in_person=True)
        self.deny("revoke_invitation", STAFF, "a", current)
        self.assertEqual(self.s.count("access"), 0)

    def test_revoke_open_invitation_preserves_verified_access(self):
        epoch = self.s.enroll()
        token = self.sent()
        ticket = self.call("pending", BOB, token)
        key = self.call("outstanding", STAFF, "a")
        self.call("revoke_invitation", STAFF, "a", key)
        self.deny("activate", STAFF, "a", ticket, verified_in_person=True)
        self.assertEqual(self.call("login", ALICE), epoch)
        self.assertTrue(self.call("balances", epoch))
        self.deny("login", BOB)
        self.assertEqual(self.s.count("access"), 1)

    def test_no_patient_access_from_an_unbound_or_switched_sign_in(self):
        from open_practice.patient_portal.identity import Keycloak
        from open_practice.patient_portal.views import Context
        from synthetic_site import IDP

        epoch = self.s.enroll()
        other = self.s.enroll("b", BOB)
        realm = Keycloak("https://other.test/realms/test", IDP.client)
        app = Keycloak(IDP.issuer, "different-client")
        for foreign in (None, ALICE.actor, ("HealthLinc", "synthetic-patient", "synthetic-alice"),
                        realm._verified_subject("synthetic-alice"), app._verified_subject("synthetic-alice")):
            self.deny("login", foreign)
            with self.assertRaises(Held):
                self.screen(Context("patient", identity=foreign), "sign")
        with self.assertRaises(Held):
            self.screen(Context("patient", identity=BOB, signed_in=True, epoch=epoch), "home")
        with self.s.command() as service:
            service.keycloak = None
            with self.assertRaises(Held):
                service.login(ALICE)
        self.assertNotEqual(epoch, other)
        with self.s.connection() as db:
            actors = {r[0] for r in db.execute("SELECT subject FROM access")}
        self.assertEqual(actors, {ALICE.actor, BOB.actor})
        self.assertNotEqual(ALICE.actor, realm._verified_subject("synthetic-alice").actor)

    def test_keycloak_sign_in_requires_current_practice_and_site_grants(self):
        from open_practice.patient_portal.accounts import PortalAccounts
        from synthetic_site import IDP

        store = PortalAccounts()
        staff = IDP._verified_subject("clinician")
        facility = IDP._verified_subject("administrator")
        session = IDP.accounts(store, facility)
        self.assertEqual(session.my_accounts(), ())
        team = store.add_login(staff.actor, "A", "staff", STAFF, evidence="assignment", operations={"view"})
        site = store.add_login(facility.actor, "A", "facility", "organization", site="west",
                               evidence="membership", operations={"roster"})
        for user in (facility, staff):
            self.deny("login", user)
        self.assertEqual(IDP.accounts(store, ALICE).my_accounts(), ())
        with self.assertRaises(PermissionError):
            session.switch(team.id)
        selection = session.switch(site.id)
        self.assertEqual(session.require(selection, "roster").site, "west")
        with self.assertRaises(PermissionError):
            session.require(selection, "view")
        store.revoke(site.id)
        with self.assertRaises(PermissionError):
            session.require(selection, "roster")
        authorized = IDP.accounts(store, staff)
        self.assertEqual(authorized.require(authorized.switch(team.id), "view"), team)

    def test_expiry_reissue_and_identity(self):
        from open_practice.patient_portal.identity import Keycloak
        from synthetic_site import IDP
        token = self.sent()
        self.deny("pending", Keycloak("other", IDP.client)._verified_subject("synthetic-alice"), token)
        self.deny("pending", Keycloak(IDP.issuer, "other")._verified_subject("synthetic-alice"), token)
        pending = self.call("pending", BOB, token)
        self.deny("login", BOB)
        self.deny("activate", STAFF, "b", pending, verified_in_person=True)
        self.deny("activate", STAFF, "a", pending, verified_in_person=False)
        self.deny("activate", "lead", "a", pending, verified_in_person=True)
        self.s.now += 600
        self.deny("activate", STAFF, "a", pending, verified_in_person=True)
        new = self.sent()
        self.deny("pending", ALICE, token)
        self.s.now += 86400
        self.deny("pending", ALICE, new)
        self.assertEqual(self.s.count("access"), 0)

    def test_single_consumption_and_revocation(self):
        token = self.sent()
        pending = self.call("pending", ALICE, token)
        def use():
            self.call("activate", STAFF, "a", pending, verified_in_person=True)
            return "ok"
        self.assertCountEqual(self.race(use, use), ["ok", "held"])
        self.deny("pending", ALICE, token)
        epoch = self.call("login", ALICE)
        self.call("revoke", STAFF, "a")
        for method, args in [("balances", ()), ("visits", ()), ("document", ("statement",)),
                             ("book", ("r1", "first")), ("checkout", ("a1", 1))]:
            self.deny(method, epoch, *args)
        self.s.change("UPDATE people SET email=NULL WHERE id='a'")
        self.assertEqual(self.call("preview", STAFF, "a")[1], "stopped")
        new = self.s.enroll(assisted=True)
        self.assertNotEqual(epoch, new)
        self.deny("balances", epoch)
        self.assertEqual([d[0] for d in self.s.sent], ["email", "assisted"])

    def test_old_revocation_does_not_affect_recovered_access(self):
        from open_practice.patient_portal.views import Context
        ctx = Context("staff", actor=STAFF)
        self.s.enroll()
        old = self.call("access_revision", STAFF, "a")
        self.screen(ctx, "revoke", patient="a", revision=old)
        epoch = self.s.enroll(assisted=True)
        with self.assertRaises(Held):
            self.screen(ctx, "revoke", patient="a", revision=old)
        self.assertEqual(self.call("login", ALICE), epoch)

    def test_restoring_eligibility_cannot_revive_an_earlier_decision(self):
        epoch = self.s.enroll()
        _, thread = self.call("book", epoch, "book", "first")
        self.assertEqual(self.call("cancel", epoch, "old", thread, 1)[0], "pending")
        for eligible in (0, 1):
            self.s.change("UPDATE visits SET eligible=? WHERE id=?", eligible, thread)
        self.assertEqual(self.call("cancel", epoch, "old", thread, 1)[0], "superseded")
        self.assertEqual(self.call("cancel", epoch, "new", thread, 2)[0], "pending")
        for approve in (True, False):
            self.deny("resolve_cancel", STAFF, "a", thread, version=1, approve=approve)
        self.assertEqual(self.s.count("cancellations"), 0)
        self.call("resolve_cancel", STAFF, "a", thread, version=2, approve=False)

    def test_credit_is_not_a_staff_payment_link_offer(self):
        from open_practice.patient_portal.views import Context, money

        ctx = Context("staff", actor=STAFF)
        self.assertIn("Your visit share", self.screen(ctx, "detail", patient="a"))
        self.s.change("UPDATE money SET amount=-25 WHERE id='a1'")
        self.assertNotIn("Your visit share", self.screen(ctx, "detail", patient="a"))
        self.assertEqual(money(-25), "-0.25")

    def test_schedule_edit_retires_forms_and_pending_cancellation(self):
        epoch = self.s.enroll()
        thread = self.call("book", epoch, "book", "first")[1]
        shift = "UPDATE slots SET starts=starts+60,ends=ends+60 WHERE id='first'"
        self.s.change(shift)
        self.deny("cancel", epoch, "cancel", thread, 1)
        self.deny("book", epoch, "move", "second", thread=thread, version=1)
        self.assertEqual(self.call("cancel", epoch, "cancel", thread, 2)[0], "pending")
        self.s.change(shift)
        self.assertEqual(self.call("cancel", epoch, "cancel", thread, 2)[0], "superseded")
        self.assertEqual(self.call("cancel", epoch, "again", thread, 3)[0], "pending")
        for approve in (True, False):
            self.deny("resolve_cancel", STAFF, "a", thread, version=2, approve=approve)
        self.s.change("UPDATE people SET active=0 WHERE id='a'")
        self.s.change("UPDATE people SET active=1 WHERE id='a'")
        for approve in (True, False):
            self.deny("resolve_cancel", STAFF, "a", thread, version=3, approve=approve)
        self.assertEqual(self.s.count("cancellations"), 0)

    def test_multiple_statements_have_distinct_download_labels(self):
        from open_practice.patient_portal.views import Context
        ctx = Context("patient", identity=ALICE, signed_in=True, epoch=self.s.enroll())
        self.s.change("INSERT INTO documents VALUES('copy','a1',1,'Statement','Other',?,1,1)", START)
        page = self.screen(ctx, "home")
        for number in (1, 2):
            self.assertIn(f"Download Statement · Document {number} · ", page)

    def test_last_place_across_locations(self):
        a = self.s.enroll()
        b = self.s.enroll("b", BOB)
        choices = self.race(lambda: self.call("book", a, "one", "first"),
                            lambda: self.call("book", b, "two", "remote"))
        self.assertEqual(choices.count("held"), 1)
        self.deny("staff_book", "east-staff", "d", "staff", "east")
        self.deny("staff_book", "east-staff", "d", "staff", "east", reason="approved_extra_capacity")
        self.deny("book", a, "wrong", "east")
        self.assertEqual(self.s.count("history"), 1)

    def test_staff_approval_holds_while_moving(self):
        a = self.s.enroll()
        _, thread = self.call("book", a, "first", "second")
        self.call("staff_book", "east-staff", "d", "staff", "east")
        self.deny("book", a, "move", "first", thread=thread, version=1)
        self.assertEqual(self.call("visits", a)[1]["id"], "second")
        self.call("staff_book", "lead", "b", "extra", "first", reason="approved_extra_capacity")
        self.s.change("UPDATE clinicians SET designated=0 WHERE clinician='Dr Lake'")
        self.deny("book", a, "move", "extra", thread=thread, version=1)
        self.assertEqual(self.call("visits", a)[1]["id"], "second")
        self.s.change("UPDATE clinicians SET designated=1 WHERE clinician='Dr Lake'")
        moved = self.call("book", a, "move", "extra", thread=thread, version=1)
        self.assertEqual(moved, ("confirmed", thread))
        self.assertEqual(self.call("book", a, "move", "extra", thread=thread, version=1), moved)
        self.deny("book", a, "move", "second", thread=thread, version=1)
        self.deny("cancel", a, "cancel", thread, 1)
        self.assertEqual(self.call("cancel", a, "cancel", thread, 2), ("cancelled", thread))
        self.assertEqual(self.s.count("cancellations"), 1)

    def test_move_races_new_booking(self):
        a = self.s.enroll()
        b = self.s.enroll("b", BOB)
        _, thread = self.call("book", a, "first", "second")
        values = self.race(lambda: self.call("book", a, "move", "first", thread=thread, version=1),
                           lambda: self.call("book", b, "claim", "remote"))
        self.assertEqual(values.count("held"), 1)
        self.assertEqual(self.call("visits", a)[1]["id"], "second" if values[0] == "held" else "first")
        self.assertEqual(self.s.count("history"), 2)

    def test_pending_and_retry(self):
        a = self.s.enroll()
        _, thread = self.call("book", a, "one", "first")
        self.assertEqual(self.call("cancel", a, "c", thread, 1), ("pending", thread))
        self.assertEqual(self.call("cancel", a, "c", thread, 1), ("pending", thread))
        self.assertEqual(self.s.count("cancellations"), 0)
        self.deny("staff_book", "east-staff", "d", "another", "east")
        self.call("resolve_cancel", STAFF, "a", thread, version=1, approve=True)
        self.assertEqual(self.call("cancel", a, "c", thread, 1), ("cancelled", thread))
        self.assertEqual(self.s.count("cancellations"), 1)
        self.deny("resolve_cancel", STAFF, "a", thread, version=1, approve=True)
        self.call("staff_book", "east-staff", "d", "another", "east")

    def test_refresh_keeps_unavailable_distinct_from_another_bills_zero(self):
        from open_practice.patient_portal.views import Context

        epoch = self.s.enroll()
        patient = Context("patient", identity=ALICE, signed_in=True, epoch=epoch)
        self.s.change("INSERT INTO money VALUES('z','a',0,'Zero share',1,1,0,0)")
        self.s.change("UPDATE money SET amount=NULL WHERE id='a2'")
        checkout = self.call("checkout", epoch, "a1", 1)
        self.s.change("UPDATE money SET amount=NULL WHERE id='a1'")
        pending = self.screen(patient, "home")
        self.assertIn("Balance unavailable", pending)
        self.assertIn("Payment pending processor confirmation", pending)
        self.assertIn("USD 0.00", pending)
        self.assertNotIn("No payment due", pending)
        self.assertNotIn("Pay now", pending)
        self.assertNotIn("Restricted guarantor", pending)
        self.deny("confirm_processor", checkout=checkout, account="merchant-A",
                  amount=1275, currency="USD", event="late")
        self.assertIn("Payment under review", self.screen(patient, "home"))
        self.s.change("UPDATE money SET readable=0 WHERE id='a1'")
        cleared = self.screen(patient, "home")
        self.assertIn("No payment due", cleared)
        self.assertNotIn("Balance unavailable", cleared)
        self.assertNotIn("Payment under review", cleared)

    def test_unavailable_after_settlement_starts_a_new_responsibility_revision(self):
        epoch = self.s.enroll()
        _, link = self.issue("payment", "a1")
        checkout = self.call("guest_checkout", link)
        receipt = self.call("confirm_processor", checkout=checkout, account="merchant-A",
                            amount=1275, currency="USD", event="settled")
        self.assertEqual(self.call("guest", link, "payment")["amount"], 0)
        self.assertEqual(self.call("document", epoch, receipt), b"Paid USD 12.75")
        self.s.change("UPDATE money SET amount=NULL WHERE id='a1'")
        with self.s.connection() as db:
            version = db.execute("SELECT version FROM money WHERE id='a1'").fetchone()[0]
        self.s.change("UPDATE money SET amount=0 WHERE id='a1'")
        self.assertEqual(version, 2)
        self.assertEqual(self.call("balances", epoch)[0]["version"], 3)
        self.deny("guest", link, "payment")
        self.deny("document", epoch, receipt)
        self.assertEqual(self.s.count("paid"), 1)
        self.assertEqual(self.s.count("documents"), 4)

    def test_money_accepts_only_whole_cents_or_unavailable(self):
        from sqlite3 import IntegrityError

        for value in (12.5, "invalid"):
            with self.subTest(value=value), self.assertRaises(IntegrityError):
                self.s.change("UPDATE money SET amount=? WHERE id='a1'", value)
            with self.subTest(insert=value), self.assertRaises(IntegrityError):
                self.s.change("INSERT INTO money VALUES(?,'a',?,'Share',1,1,1,1)", str(value), value)
        self.assertEqual(self.s.count("checkout"), 0)
        for value in (None, 0, -25, 1275):
            self.s.change("UPDATE money SET amount=? WHERE id='a1'", value)
            with self.s.connection() as db:
                self.assertEqual(db.execute("SELECT amount FROM money WHERE id='a1'").fetchone()[0], value)

    def test_unavailable_with_zero_is_not_all_clear_before_checkout(self):
        from open_practice.patient_portal.views import Context

        epoch = self.s.enroll()
        patient = Context("patient", identity=ALICE, signed_in=True, epoch=epoch)
        self.s.change("INSERT INTO money VALUES('z','a',0,'Zero share',1,1,0,0)")
        self.s.change("UPDATE money SET amount=NULL WHERE id='a1'")
        page = self.screen(patient, "home")
        self.assertIn("Balance unavailable", page)
        self.assertIn("USD 0.00", page)
        self.assertNotIn("No payment due", page)
        self.assertNotIn("Pay now", page)
        self.assertNotIn("Restricted guarantor", page)
        self.assertEqual(self.s.count("checkout"), 0)

    def test_appointment_and_instruction_revisions_are_required(self):
        from sqlite3 import IntegrityError

        epoch = self.s.enroll()
        _, key = self.call("book", epoch, "book", "first")
        self.call("patient_ack", epoch, key, "1/1")
        for sql in ("UPDATE slots SET revision=NULL WHERE id='first'",
                    "UPDATE visits SET version=NULL WHERE slot='first'"):
            with self.subTest(sql=sql), self.assertRaises(IntegrityError):
                self.s.change(sql)
        self.s.change("UPDATE slots SET instructions='Different instructions' WHERE id='first'")
        visit = next(row for row in self.call("visits", epoch) if row["thread"] == key)
        self.assertFalse(visit["instructions_done"])
        self.assertEqual(self.s.count("acknowledgments"), 1)

    def test_missing_financial_revision_is_rejected_even_during_withdrawal(self):
        from sqlite3 import IntegrityError

        epoch = self.s.enroll()
        checkout = self.call("checkout", epoch, "a1", 1)
        with self.assertRaises(IntegrityError):
            self.s.change("INSERT INTO money VALUES('bad','a',100,'Share',NULL,1,1,1)")
        with self.assertRaises(IntegrityError):
            self.s.change("UPDATE money SET eligible=0,version=NULL WHERE id='a1'")
        for value in (0, 1):
            self.s.change("UPDATE money SET eligible=? WHERE id='a1'", value)
        self.assertEqual(self.call("balances", epoch)[0]["version"], 3)
        self.deny("confirm_processor", checkout=checkout, account="merchant-A",
                  currency="USD", amount=1275, event="late")
        self.assertEqual(self.s.count("paid"), 0)

    def test_missing_or_changed_merchant_suppresses_payment_offers(self):
        from open_practice.patient_portal.views import Context

        epoch = self.s.enroll()
        patient = Context("patient", identity=ALICE, signed_in=True, epoch=epoch)
        guest = Context("guest")
        staff = Context("staff", actor=STAFF)
        _, secret = self.issue("payment", "a1")
        self.assertIn("Pay now", self.screen(guest, "payment", secret=secret))
        for account, pending in ((None, False), ("new-merchant", True)):
            with self.subTest(pending=pending):
                if pending:
                    self.s.change("UPDATE practices SET account='merchant-A' WHERE id='A'")
                    self.call("guest_checkout", secret)
                self.s.change("UPDATE practices SET account=? WHERE id='A'", account)
                for page in (self.screen(patient, "home"),
                             self.screen(guest, "refresh", generation=guest.generation)):
                    self.assertIn("USD 12.75", page)
                    self.assertIn("Online payment unavailable", page)
                    self.assertEqual("Awaiting confirmation" in page, pending)
                    self.assertNotIn("Pay now", page)
                panel = self.screen(staff, "detail", patient="a")
                self.assertNotIn("Send payment link", panel)
                self.assertIn("Revoke payment link", panel)
                self.deny("issue", STAFF, "a", "payment", "a1")
                self.deny("checkout", epoch, "a1", 1)
                self.deny("guest_checkout", secret)
                self.assertEqual(self.s.count("checkout"), int(pending))
                self.assertEqual(self.s.count("links"), 1)
        self.s.change("UPDATE practices SET account='merchant-A' WHERE id='A'")
        self.assertIn("Pay now", self.screen(patient, "home"))
        self.assertIn("Pay now", self.screen(guest, "refresh", generation=guest.generation))
        self.assertEqual(self.call("checkout", epoch, "a1", 1), self.call("guest_checkout", secret))
        self.assertEqual(self.s.count("checkout"), 1)

    def test_responsibility_and_document_changes(self):
        a = self.s.enroll()
        b = self.s.enroll("b", BOB)
        self.assertEqual([row["amount"] for row in self.call("balances", a)], [1275])
        self.assertEqual([row["amount"] for row in self.call("balances", b)], [0])
        self.deny("document", b, "statement")
        self.deny("document", a, "family")
        self.deny("document", a, "retired")
        self.deny("checkout", a, "a2", 1)
        self.deny("checkout", a, "b1", 1)
        for _ in range(2):
            self.assertEqual(self.call("document", a, "statement"), b"Statement USD 12.75")
        self.assertEqual(self.s.count("documents"), 3)
        _, link = self.issue("payment", "a1")
        self.s.change("UPDATE money SET readable=0,version=2 WHERE id='a1'")
        self.deny("document", a, "statement")
        self.assertEqual(self.call("balances", a), [])
        self.deny("guest_checkout", link)
        self.s.change("UPDATE money SET readable=1 WHERE id='a1'")
        self.deny("guest", link, "payment")
        self.deny("checkout", a, "a1", 1)
        self.deny("document", a, "statement")

    def test_withdrawal_between_reads_retires_payment_and_holds_delayed_confirmation(self):
        _, link = self.issue("payment", "a1")
        checkout = self.call("guest_checkout", link)
        for value in (0, 1):
            self.s.change("UPDATE money SET eligible=? WHERE id='a1'", value)
        self.deny("guest", link, "payment")
        self.deny("guest_checkout", link)
        for _ in range(2):
            self.deny("confirm_processor", checkout=checkout, account="merchant-A",
                      amount=1275, currency="USD", event="delayed")
        with self.s.connection() as db:
            row = db.execute("SELECT version,amount FROM money WHERE id='a1'").fetchone()
            self.assertEqual(tuple(row), (3, 1275))
            self.assertEqual(db.execute("SELECT held_event FROM checkout").fetchone()[0], "delayed")
        self.assertEqual(self.s.count("paid"), 0)

    def test_processor_retry_requires_same_checkout_and_event(self):
        epoch = self.s.enroll()
        self.s.change("INSERT INTO money VALUES('other','a',1275,'Other balance',1,1,1,1)")
        first, second = (self.call("checkout", epoch, key, 1) for key in ("a1", "other"))
        fields = dict(account="merchant-A", amount=1275, currency="USD")
        receipt = self.call("confirm_processor", checkout=first, event="one", **fields)
        self.deny("confirm_processor", checkout=first, event="two", **fields)
        self.deny("confirm_processor", checkout=second, event="one", **fields)
        self.assertEqual(receipt, self.call("confirm_processor", checkout=first, event="one", **fields))
        self.assertEqual(self.s.count("paid"), 1)
        self.assertNotEqual(receipt, self.call("confirm_processor", checkout=second, event="two", **fields))

    def test_late_confirmations_are_retained_per_checkout_in_either_order(self):
        epoch = self.s.enroll()
        fields = dict(account="merchant-A", amount=1275, currency="USD")
        for bill, order in (("first", (1, 2)), ("reverse", (2, 1))):
            self.s.change("INSERT INTO money VALUES(?,'a',1275,'Original',1,1,1,1)", bill)
            checkouts = {}
            for version in (1, 2):
                # Model both in-flight rows written before the new checkout guard.
                checkouts[version] = bill + str(version)
                self.s.change("INSERT INTO checkout VALUES(?,?,?,1275,'merchant-A',NULL,NULL)",
                              checkouts[version], bill, version)
                self.s.change("UPDATE money SET explanation=? WHERE id=?", str(version), bill)
            observed = {}
            for version in order * 2:
                self.s.now += 1
                event = bill + str(version)
                self.deny("confirm_processor", checkout=checkouts[version], event=event, **fields)
                observed.setdefault(version, (event, self.s.now))
            with self.s.connection() as db:
                rows = db.execute("SELECT version,held_event,held_at FROM checkout WHERE bill=?", (bill,))
                self.assertEqual({v: (event, at) for v, event, at in rows}, observed)
            self.deny("checkout", epoch, bill, 3)
            other = self.call("checkout", epoch, "a1", 1)
            for event, _ in observed.values():
                self.deny("confirm_processor", checkout=other, event=event, **fields)
        self.assertEqual(self.s.count("paid"), 0)
        self.assertFalse(any(row["kind"] == "Receipt" for row in self.call("documents", epoch)))

    def test_started_visits_cannot_be_changed_from_an_earlier_form(self):
        epoch = self.s.enroll()
        _, thread = self.call("book", epoch, "fresh", "first")
        self.s.change("UPDATE slots SET cutoff=starts+600 WHERE id='first'")
        self.s.now = START + 2 * 86400
        self.deny("cancel", epoch, "late-cancel", thread, 1)
        self.deny("book", epoch, "late-move", "second", thread=thread, version=1)
        self.assertEqual(self.s.count("history"), 1)

    def test_current_confirmation_before_older_unsettled_revision_is_held(self):
        epoch = self.s.enroll()
        original = self.call("checkout", epoch, "a1", 1)
        self.s.change("UPDATE money SET explanation='Revised' WHERE id='a1'")
        self.s.change("INSERT INTO checkout VALUES('current','a1',2,1275,'merchant-A',NULL,NULL)")
        for key, event in (("current", "new"), (original, "old")) * 2:
            self.deny("confirm_processor", checkout=key, account="merchant-A",
                      currency="USD", amount=1275, event=event)
        with self.s.connection() as db:
            self.assertEqual(dict(db.execute("SELECT id,held_event FROM checkout")),
                             {original: "old", "current": "new"})
        self.assertEqual(self.s.count("paid"), 0)
        self.assertFalse(any(doc["kind"] == "Receipt" for doc in self.call("documents", epoch)))

    def test_action_descriptions_survive_guest_refresh_and_staff_confirmation(self):
        from open_practice.patient_portal.views import Context

        staff = Context("staff", actor=STAFF)
        page = self.screen(staff, "home")
        for number in (1, 2):
            self.assertIn(f'id="person-{number}"', page)
            self.assertIn(f'aria-describedby="person-{number}">Patient details', page)
        panel = self.screen(staff, "invite", patient="a")
        self.assertIn('aria-describedby="recipient">Confirm invitation', panel)
        with self.s.connection() as db:
            key = db.execute("SELECT id FROM invites WHERE patient='a'").fetchone()[0]
        dispatch = self.screen(staff, "confirm", key=key)
        self.assertIn('aria-describedby="recipient">Dispatch invitation', dispatch)
        self.assertIn('***@', dispatch)
        guest = Context("guest")
        entry = self.screen(guest, "home")
        for field in ("visit-code", "payment-code"):
            self.assertIn(f'aria-describedby="{field}-next"', entry)
            self.assertIn(f'id="{field}-next"', entry)
        _, token = self.issue("payment", "a1")
        offer = self.screen(guest, "payment", secret=token)
        self.assertIn('aria-describedby="share">Pay now', offer)
        sent = self.screen(guest, "checkout", generation=guest.generation)
        self.assertIn('aria-describedby="share awaiting">Pay now', sent)
        fresh = self.screen(guest, "refresh", generation=guest.generation)
        self.assertIn('aria-describedby="share notice">Pay now', fresh)

    def test_hold_also_retains_the_current_inflight_confirmation(self):
        epoch = self.s.enroll()
        first = self.call("checkout", epoch, "a1", 1)
        self.s.change("UPDATE money SET explanation='Revised' WHERE id='a1'")
        self.deny("checkout", epoch, "a1", 2)
        _, grant = self.issue("payment", "a1")
        self.assertTrue(self.call("balances", epoch)[0]["pending"])
        guest = self.call("guest", grant, "payment")
        self.assertTrue(guest["pending"])
        self.assertFalse(guest["can_retry"])
        self.assertFalse(self.call("balances", epoch)[0]["can_retry"])
        self.deny("guest_checkout", grant)
        # A second outstanding checkout from an older build must still reconcile.
        second = "earlier-v2"
        self.s.change("INSERT INTO checkout VALUES(?,'a1',2,1275,'merchant-A',NULL,NULL)", second)
        self.deny("guest_checkout", grant)
        self.deny("checkout", epoch, "a1", 2)
        for checkout, event in ((first, "old"), (second, "new"), (second, "new")):
            self.deny("confirm_processor", checkout=checkout, account="merchant-A",
                      amount=1275, currency="USD", event=event)
        with self.s.connection() as db:
            rows = db.execute("SELECT id,held_event FROM checkout")
            self.assertEqual(dict(rows), {first: "old", second: "new"})
        self.assertEqual(self.s.count("paid"), 0)

    def test_owner_hold_survives_stale_confirmation_retry(self):
        epoch = self.s.enroll()
        code = self.call("checkout", epoch, "a1", 1)
        self.s.change("UPDATE money SET explanation='Revised' WHERE id='a1'")
        _, secret = self.issue("payment", "a1")
        fields = dict(account="merchant-A", amount=1275, currency="USD")
        self.deny("confirm_processor", checkout=code, event="late", **fields)
        observed = self.s.now
        self.s.now += 1
        self.deny("confirm_processor", checkout=code, event="late", **fields)
        self.deny("checkout", epoch, "a1", 2)
        self.deny("guest_checkout", secret)
        self.deny("issue", STAFF, "a", "payment", "a1")
        self.assertTrue(self.call("balances", epoch)[0]["held"])
        with self.s.connection() as db:
            row = db.execute("SELECT held_event,held_at FROM checkout WHERE id=?", (code,)).fetchone()
            self.assertEqual(tuple(row), ("late", observed))
        self.s.change("INSERT INTO money VALUES('other','a',1275,'Other balance',1,1,1,1)")
        other = self.call("checkout", epoch, "other", 1)
        self.deny("confirm_processor", checkout=other, event="late", **fields)
        self.assertEqual(self.s.count("paid"), 0)
        self.call("confirm_processor", checkout=other, event="other", **fields)

    def test_checkout_and_verified_payment(self):
        a = self.s.enroll()
        _, token = self.issue("payment", "a1")
        check = self.call("checkout", a, "a1", 1)
        self.assertEqual(check, self.call("guest_checkout", token))
        message = dict(checkout=check, account="merchant-A", amount=1275, currency="USD", event="first")
        for change in [dict(currency="EUR"), dict(amount=100), dict(account="merchant-B")]:
            self.deny("confirm_processor", **{**message, **change})
        self.assertEqual(self.call("guest", token, "payment")["amount"], 1275)
        self.assertEqual(self.s.count("paid"), 0)
        def settle():
            return self.call("confirm_processor", **message)
        both = self.race(settle, settle)
        self.assertEqual(both[0], both[1])
        self.assertEqual(self.s.count("paid"), 1)
        self.assertEqual(self.call("document", a, both[0]), b"Paid USD 12.75")
        self.assertEqual(self.s.count("documents"), 4)
        self.assertEqual(self.call("balances", a)[0]["amount"], 0)
        self.deny("guest_checkout", token)

    def test_guest_independence(self):
        thread = self.call("staff_book", STAFF, "a", "initial", "first")[1]
        self.s.change("UPDATE practices SET enabled=0")
        ref, task = self.issue("visit", thread)
        _, pay = self.issue("payment", "a1")
        self.assertEqual(self.s.count("access"), 0)
        self.deny("guest", pay, "visit")
        self.deny("guest", task, "payment")
        self.deny("guest_checkout", task)
        self.deny("guest_ack", pay)
        self.assertEqual(self.call("guest", pay, "payment")["amount"], 1275)
        self.call("guest_checkout", pay)
        self.assertEqual(self.call("guest", task, "visit")["done"], False)
        values = self.race(lambda: self.call("guest_ack", task),
                           lambda: self.call("assist", STAFF, "a", thread, "1/1"))
        self.assertEqual(values, ["Acknowledged"]*2)
        self.call("guest_ack", task)
        self.assertEqual(self.s.count("acknowledgments"), 1)
        self.assertEqual(self.s.count("paid"), 0)
        self.assertEqual(self.s.count("access"), 0)
        self.call("revoke_link", STAFF, "a", ref)
        self.deny("guest", task, "visit")
        self.s.now += 86400
        self.deny("guest", pay, "payment")

    def test_guest_change_and_assistance(self):
        a = self.s.enroll()
        _, thread = self.call("book", a, "first", "first")
        _, old = self.issue("visit", thread)
        self.s.change("UPDATE slots SET revision=2,instructions='Bring ID' WHERE id='first'")
        self.deny("guest_ack", old)
        _, changed = self.issue("visit", thread)
        self.deny("assist", STAFF, "a", thread, "1/1")
        self.call("book", a, "move", "second", thread=thread, version=1)
        self.deny("guest", changed, "visit")
        _, next_link = self.issue("visit", thread)
        self.s.change("UPDATE people SET email=NULL WHERE id='a'")
        self.deny("guest_ack", next_link)
        self.call("assist", STAFF, "a", thread, "2/1")
        self.s.change("UPDATE people SET active=0 WHERE id='a'")
        self.s.change("UPDATE people SET active=1 WHERE id='a'")
        self.deny("assist", STAFF, "a", thread, "2/1")
        self.deny("visits", a)

    def test_disable_and_recovery(self):
        a = self.s.enroll()
        _, thread = self.call("book", a, "new", "first")
        _, token = self.issue("visit", thread)
        self.s.change("UPDATE practices SET enabled=0")
        self.deny("visits", a)
        self.deny("calendar", a, thread)
        self.call("guest_ack", token)
        self.s.change("UPDATE practices SET enabled=1")
        epoch = self.call("login", ALICE)
        self.assertEqual(self.call("visits", epoch)[1]["thread"], thread)
        self.assertTrue(self.call("guest", token, "visit")["done"])
        self.assertGreater(self.s.count("audit"), 0)

    def test_same_practice_reassignment_never_transfers_documents(self):
        a = self.s.enroll()
        b = self.s.enroll("b", BOB)
        code = self.call("checkout", a, "a1", 1)
        self.s.change("UPDATE money SET patient='b' WHERE id='a1'")
        self.deny("document", b, "statement")
        self.deny("document", a, "statement")
        self.deny("confirm_processor", checkout=code, account="merchant-A",
                  amount=1275, currency="USD", event="reassigned")
        self.assertEqual(self.s.count("paid"), 0)

    def test_unissued_documents_and_paused_payments(self):
        epoch = self.s.enroll()
        self.s.change("UPDATE documents SET issued=? WHERE id='statement'", self.s.now+200)
        self.deny("document", epoch, "statement")
        self.assertFalse(self.call("documents", epoch))
        self.s.now += 200
        self.assertEqual(self.call("document", epoch, "statement"), b"Statement USD 12.75")
        _, secret = self.issue("payment", "a1")
        checkout = self.call("guest_checkout", secret)
        self.assertTrue(self.call("balances", epoch)[0]["pending"])
        self.assertTrue(self.call("guest", secret, "payment")["pending"])
        self.s.change("UPDATE money SET eligible=0 WHERE id='a1'")
        self.deny("confirm_processor", checkout=checkout, account="merchant-A", amount=1275,
                  currency="USD", event="stale")
        self.s.change("UPDATE money SET eligible=1 WHERE id='a1'")
        self.deny("confirm_processor", checkout=checkout, account="merchant-A", amount=1275,
                  currency="USD", event="stale")
        self.assertEqual(self.s.count("paid"), 0)

    def test_repeated_owner_snapshot_preserves_visit_and_payment(self):
        thread = self.call("staff_book", STAFF, "a", "one", "first")[1]
        _, visit = self.issue("visit", thread)
        _, payment = self.issue("payment", "a1")
        self.call("guest_ack", visit)
        self.s.change("UPDATE slots SET instructions=instructions,starts=starts,revision=revision WHERE id='first'")
        self.s.change("UPDATE visits SET slot=slot,patient=patient,version=version,eligible=eligible")
        self.s.change("UPDATE money SET eligible=eligible,version=version,guest=guest WHERE id='a1'")
        self.assertTrue(self.call("guest", visit, "visit")["done"])
        self.call("guest_ack", visit)
        self.assertEqual(self.s.count("acknowledgments"), 1)
        self.assertEqual(self.call("guest", payment, "payment")["amount"], 1275)
        self.s.change("UPDATE money SET eligible=0 WHERE id='a1'")
        self.deny("guest", payment, "payment")
        self.s.change("UPDATE slots SET instructions='New instructions' WHERE id='first'")
        self.deny("guest", visit, "visit")

    def test_implicit_instruction_change(self):
        thread = self.call("staff_book", STAFF, "a", "one", "first")[1]
        _, old = self.issue("visit", thread)
        self.call("guest_ack", old)
        self.s.change("UPDATE slots SET instructions='Use the side entrance' WHERE id='first'")
        self.deny("guest_ack", old)
        _, new = self.issue("visit", thread)
        self.assertFalse(self.call("guest", new, "visit")["done"])
        self.call("guest_ack", new)
        self.assertEqual(self.s.count("acknowledgments"), 2)
        self.s.change("UPDATE slots SET starts=starts+120 WHERE id='first'")
        self.deny("guest", new, "visit")
        self.deny("assist", STAFF, "a", thread, "1/2")

    def test_terminal_audit_and_expiration(self):
        key, _, mask = self.call("preview", STAFF, "a")
        self.assertEqual(mask, "s***@example.invalid")
        self.call("advance", STAFF, key)
        self.s.change("UPDATE people SET email_revision=email_revision+1 WHERE id='a'")
        with self.s.connection() as db:
            row = db.execute("SELECT actor,patient,action FROM audit WHERE outcome='stopped'").fetchone()
            self.assertEqual(tuple(row), (STAFF, "a", "email"))
        self.sent()
        self.s.now += 86400
        self.assertEqual(self.call("roster", STAFF)[0]["state"], "expired")

    def screen(self, context, op, **fields):
        from open_practice.patient_portal.views import Screen
        with self.s.command() as api:
            return Screen(api, context, "fixture").handle(dict(op=op, guard="fixture", **fields))

    def test_staff_can_prepare_a_desk_booking_before_any_enrollment(self):
        from unittest.mock import Mock
        from open_practice.patient_portal.views import Context, Screen

        self.s.change("UPDATE practices SET enabled=0")
        with self.s.command() as api:
            # Only the desk knows about this occurrence before the staff detail read.
            def publish(patient, now):
                self.assertEqual((patient["id"], patient["practice"], patient["office"]), ("a", "A", "west"))
                api.sql("INSERT OR IGNORE INTO visits VALUES('native','a','first','confirmed',1,'desk',1)")

            api.schedule = Mock()
            api.schedule.reconcile.side_effect = publish
            screen = Screen(api, Context("staff", actor=STAFF), "fixture")
            api.sql("INSERT INTO grants VALUES('money','A','west','invite')")
            api.sql("INSERT INTO grants VALUES('money','A','west','issue_payment')")
            limited = Screen(api, Context("staff", actor="money"), "fixture")
            detail = dict(op="detail", guard="fixture", patient="a")
            self.assertIn("Send payment link", limited.handle(detail))
            self.assertNotIn("Send arrival link", limited.handle(detail))
            screen.handle({})
            api.schedule.reconcile.assert_not_called()
            self.assertIn("Send arrival link", screen.handle(detail))
            self.assertIn("Record assisted acknowledgment", screen.handle(detail))
        self.assertEqual(self.s.count("visits"), 2)  # The fixture also has one historical visit.
        self.assertEqual(self.s.count("access"), 0)
        self.assertEqual(self.s.count("invites"), 0)
        self.assertFalse(self.s.sent)

    def test_switch_between_guest_tasks_retires_the_previous_form(self):
        from open_practice.patient_portal.views import Context
        ctx = Context("guest")
        thread = self.call("staff_book", STAFF, "a", "next", "first")[1]
        _, link = self.issue("visit", thread)
        self.assertIn("Use another link", self.screen(ctx, "visit", secret=link))
        old = ctx.generation
        self.assertIn("Payment link", self.screen(ctx, "switch", generation=old))
        _, pay = self.issue("payment", "a1")
        self.screen(ctx, "payment", secret=pay)
        for action in ("switch", "ack", "checkout"):
            with self.assertRaises(Held):
                self.screen(ctx, action, generation=old)
        self.assertEqual(self.s.count("acknowledgments"), 0)
        self.assertEqual(self.s.count("checkout"), 0)
        self.screen(ctx, "checkout", generation=ctx.generation)

    def test_new_link_opens_the_entry_screen_even_with_an_active_guest_task(self):
        from open_practice.patient_portal.views import Context
        ctx = Context("guest")
        thread = self.call("staff_book", STAFF, "a", "visit", "first")[1]
        _, visit = self.issue("visit", thread)
        _, payment = self.issue("payment", "a1")
        for op, token in (("visit", visit), ("payment", payment), ("visit", visit)):
            old = ctx.generation
            self.screen(ctx, op, secret=token)
            page = self.screen(ctx, "home")
            for label in ("Visit link code", "Payment link code", "Resume previous task"):
                self.assertIn(label, page)
            self.assertNotIn("Patient Money View", page)
            self.assertNotIn("<h2>Arrival instructions", page)
            self.screen(ctx, "refresh", generation=ctx.generation)
            with self.assertRaises(Held):
                self.screen(ctx, "refresh", generation=old)

    def test_guest_entry_and_refresh_each_record_one_read(self):
        from open_practice.patient_portal.views import Context
        thread = self.call("staff_book", STAFF, "a", "one", "first")[1]
        for purpose, target in (("visit", thread), ("payment", "a1")):
            ctx = Context("guest")
            _, token = self.issue(purpose, target)
            self.screen(ctx, purpose, secret=token)
            with self.s.connection() as db:
                def reads():
                    return db.execute("SELECT count(*) FROM audit WHERE actor='guest' AND action=? "
                                      "AND outcome='read'", (purpose,)).fetchone()[0]
                self.assertEqual(reads(), 1)
                self.screen(ctx, "refresh", generation=ctx.generation)
                self.assertEqual(reads(), 2)

    def test_detail_is_scoped_at_the_roster_read(self):
        with self.s.command() as api:
            self.assertEqual([r["id"] for r in api.roster(STAFF, patient="b")], ["b"])
            self.assertEqual(api.roster(STAFF, patient="c"), [])
            self.assertEqual(api.roster(STAFF, patient="d"), [])
            plan = api.sql("EXPLAIN QUERY PLAN SELECT state FROM invites WHERE patient=? "
                           "ORDER BY rowid DESC LIMIT 1", "b")
            self.assertTrue(any("invites_patient" in row[3] for row in plan))

    def test_guest_form_matches_presented_task(self):
        from open_practice.patient_portal.views import Context
        ctx = Context("guest")
        for slot in ("first", "second"):
            thread = self.call("staff_book", STAFF, "a", slot, slot)[1]
            _, token = self.issue("visit", thread)
            self.screen(ctx, "visit", secret=token)
            if slot == "first":
                old = ctx.generation
        with self.assertRaises(Held):
            self.screen(ctx, "ack", generation=old)
        self.assertEqual(self.s.count("acknowledgments"), 0)
        self.screen(ctx, "ack", generation=ctx.generation)
        with self.s.connection() as db:
            self.assertEqual(db.execute("SELECT visit FROM acknowledgments").fetchone()[0], thread)

    def test_guest_checkout_bound_to_current_grant(self):
        from open_practice.patient_portal.views import Context
        ctx = Context("guest")
        self.s.change("INSERT INTO money VALUES('own','a',2450,'Other visit',1,1,1,1)")
        for target in ("a1", "own"):
            _, secret = self.issue("payment", target)
            self.screen(ctx, "payment", secret=secret)
            if target == "a1":
                old = ctx.generation
        with self.assertRaises(Held):
            self.screen(ctx, "checkout", generation=old)
        self.assertEqual(self.s.count("checkout"), 0)
        self.screen(ctx, "checkout", generation=ctx.generation)
        with self.s.connection() as db:
            self.assertEqual(db.execute("SELECT bill FROM checkout").fetchone()[0], "own")

    def test_declined_replay_and_limited_detail(self):
        from open_practice.patient_portal.views import Context
        ctx = Context("patient", identity=ALICE, signed_in=True, epoch=self.s.enroll())
        thread = self.call("book", ctx.epoch, "one", "first")[1]
        ticket = dict(thread=thread, version="1", nonce="cancel")
        self.assertIn("pending staff review", self.screen(ctx, "cancel", **ticket))
        self.call("resolve_cancel", STAFF, "a", thread, version=1, approve=False)
        content = self.screen(ctx, "cancel", **ticket)
        self.assertIn("Cancellation declined", content)
        self.assertNotIn("Appointment cancelled", content)
        self.assertIn("Status · confirmed", content)
        self.s.change("INSERT INTO grants VALUES('limited','A','west','invite')")
        content = self.screen(Context("staff", actor="limited"), "detail", patient="a")
        self.assertIn("Invite to portal", content)
        for action in ["Send payment", "Activate access", "Send arrival", "Revoke access", "Assist in person"]:
            self.assertNotIn(action, content)
