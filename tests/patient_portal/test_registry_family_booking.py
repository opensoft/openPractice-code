"""Transactional family reservations against the patient portal's calendar."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from open_practice.group_scheduling import Visit
from open_practice.patient_portal.accounts import Member, PortalAccounts
from open_practice.patient_portal.registry_family_booking import FamilyBooking, Choice, SearchWindow
from open_practice.patient_portal.workflows import Held, SlotTaken
from synthetic_site import ALICE, BOB, IDP, STAFF, START, Site


class FamilyBookingTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name
        self.site = Site(self.path)
        self.accounts = PortalAccounts(lambda: datetime.fromtimestamp(self.site.now, timezone.utc))
        self.session = IDP.accounts(self.accounts, ALICE)
        self.booking = FamilyBooking(self.accounts, "A", "west")
        with self.site.connection() as db:
            self.booking.install(db)
        self.people = ("a", "b", "child2", "child3")
        forms = [Member(p, "self" if p == "a" else "dependent") for p in self.people]
        requests = self.session.register_family("A", "new", forms)
        self.grants = []
        self.choices = []
        starts = START + 2 * 86400
        for request, patient, minutes in zip(requests, self.people, (30, 20, 20, 20)):
            grant = self.accounts.approve_patient(request, patient, evidence="proof-" + patient,
                                                  operations={"schedule"},
                                                  expires_at=datetime.fromtimestamp(START, timezone.utc)
                                                  + timedelta(days=1))
            self.grants.append(grant)
            if patient.startswith("child"):
                self.site.change("INSERT INTO people SELECT ?,practice,office,?,1,email,sms,1,1 FROM people "
                                 "WHERE id='a'", patient, patient)
            slot = "slot-" + patient
            self.site.change("INSERT INTO slots SELECT ?,practice,office,clinician,location,?,?,zone,1,0,"
                             "cutoff,instructions,1 FROM slots WHERE id='first'", slot, starts, starts + 60 * minutes)
            self.choices.append(Choice(patient, grant.id, slot, 1))
            starts += 60 * minutes
        self.selection = self.session.switch(self.grants[0].id)

    def book(self, key="original", actor=ALICE):
        return self.booking.confirm(self.site.command, actor, self.session, self.selection, key, tuple(self.choices))

    def search(self, visits=None, **options):
        if visits is None:
            visits = tuple(Visit(p, m) for p, m in zip(self.people, (30, 20, 20, 20)))
        return self.booking.search(self.site.command, ALICE, self.session, self.selection, visits, **options)

    def test_find_and_confirm_one_chain_without_a_hold(self):
        offer, = self.search()
        # "first" and "slot-a" publish equivalent starts. Pick the first stable id once.
        self.assertEqual(offer.choices, (Choice("a", self.grants[0].id, "first", 1), *self.choices[1:]))
        self.assertEqual(offer.ends - offer.starts, 90 * 60)
        self.assertEqual(self.site.count("history"), 0)
        self.assertEqual(self.search((Visit("b", 30), Visit("a", 20)))[0].choices[0].patient, "b")
        result = self.booking.confirm(self.site.command, ALICE, self.session, self.selection, "key", offer.choices)
        self.assertEqual(len(result), 4)
        self.assertEqual(self.search(), ())

    def test_competing_staff_booking_after_search_rechecks_every_slot(self):
        offer, = self.search()
        self.site.call("staff_book", STAFF, "child3", "desk", "slot-child3")
        self.assertEqual(self.search(), ())
        with self.assertRaises(SlotTaken):
            self.booking.confirm(self.site.command, ALICE, self.session, self.selection, "key", offer.choices)
        self.assertEqual(self.site.count("history"), 1)

    def test_search_requires_supported_terms_and_current_grants(self):
        self.assertEqual(len(self.search((Visit("a", 30),), limit=1)), 1)
        for visits in [(), (Visit("a", 30),) * 2, (Visit("a", 30, "extended"),),
                       (Visit("a", 30, resources=("equipment",)),)]:
            with self.assertRaises(Held):
                self.search(visits)
        self.assertEqual(self.search((Visit("a", 40),)), ())
        self.accounts.revoke(self.grants[-1].id)
        with self.assertRaises(PermissionError):
            self.search()

    def test_window_and_preferences_apply_to_the_entire_group(self):
        start = START + 2 * 86400
        end = start + 90 * 60
        valid = SearchWindow(start, end, "Dr Aspen", "West clinic")
        self.assertEqual(len(self.search(window=valid)), 1)
        for window in [SearchWindow(start + 1, end), SearchWindow(start, end - 1),
                       SearchWindow(start, end, "Dr Lake"), SearchWindow(start, end, location="East clinic")]:
            self.assertEqual(self.search(window=window), ())

    def test_daily_utc_window_is_bounded_and_repeats_each_day(self):
        for bad in ((-1, 1), (0, 1441), (720, 720), (2, 1), (False, 720), (0,), "morning"):
            with self.assertRaises(Held):
                SearchWindow(0, 86400, daily_utc_minutes=bad)
        window = SearchWindow(0, 3 * 86400, daily_utc_minutes=(540, 720))
        for day in (0, 86400, 172800):
            for start, end, fits in ((540, 720, True), (539, 600, False), (700, 721, False)):
                row = {"starts": day + 60 * start, "ends": day + 60 * end}
                self.assertEqual(window.includes(row, ("A", "B")), fits)

    def test_transfer_before_search_response_withholds_whole_offer(self):
        @contextmanager
        def transfer_at_commit():
            with self.site.command() as api:
                yield api
            self.site.change("UPDATE people SET office='east' WHERE id='child3'")

        visits = tuple(Visit(p, m) for p, m in zip(self.people, (30, 20, 20, 20)))
        with self.assertRaises(Held):
            self.booking.search(transfer_at_commit, ALICE, self.session, self.selection, visits)

    def test_gap_location_change_and_revision(self):
        self.site.change("UPDATE slots SET revision=2 WHERE id='slot-child3'")
        self.assertEqual(self.search()[0].choices[-1].revision, 2)
        self.site.change("UPDATE slots SET location='Different' WHERE id='slot-child3'")
        self.assertEqual(self.search(), ())
        self.site.change("UPDATE slots SET location='West clinic',starts=starts+60,ends=ends+60 "
                         "WHERE id='slot-child3'")
        self.assertEqual(self.search(), ())

    def test_four_visits_and_reopen_replay(self):
        result = self.book()
        self.assertEqual(len(set(result)), 4)
        self.site = Site(self.path, reopen=True)
        self.session.logout()
        self.session = IDP.accounts(self.accounts, ALICE)
        with self.assertRaises(PermissionError):
            self.book()
        self.selection = self.session.switch(self.grants[0].id)
        self.assertEqual(self.book(), result)
        self.assertEqual(self.site.count("visits"), 5)  # Includes one historical visit.
        with self.site.command() as api:
            rows = [api._visit(patient, thread) for patient, thread in zip(self.people, result)]
        self.assertEqual(rows[-1]["ends"] - rows[0]["starts"], 90 * 60)
        self.choices.pop()
        with self.assertRaises(Held):
            self.book()

    def test_conflict_on_last_slot_rolls_back_every_prior_reservation(self):
        self.site.call("staff_book", STAFF, "child3", "staff", "slot-child3")
        with self.assertRaises(SlotTaken):
            self.book()
        self.assertEqual(self.site.count("history"), 1)
        self.assertEqual(self.site.count("family_bookings"), 0)

    def test_two_workers_racing_the_same_key_see_one_result(self):
        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(lambda _: self.book(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.site.count("history"), 4)

    def test_scope_and_grants_on_first_use_and_retry(self):
        with self.assertRaises(Held):
            self.book(actor=BOB)
        self.book()
        self.accounts.revoke(self.grants[-1].id)
        with self.assertRaises(PermissionError):
            self.book()

    def test_switch_before_response_rolls_back_every_visit(self):
        from open_practice.patient_portal.workflows import Portal
        reserve = Portal._reserve

        def interrupt(*args, **kwargs):
            value = reserve(*args, **kwargs)
            self.session.switch(self.grants[0].id)
            return value

        with patch.object(Portal, "_reserve", interrupt), self.assertRaises(PermissionError):
            self.book()
        self.assertEqual(self.site.count("history"), 0)

    def test_revocation_at_commit_hides_response_without_reversing_appointments(self):
        @contextmanager
        def revoke_at_commit():
            with self.site.command() as api:
                yield api
            self.accounts.revoke(self.grants[-1].id)

        with self.assertRaises(PermissionError):
            self.booking.confirm(revoke_at_commit, ALICE, self.session, self.selection, "original", tuple(self.choices))
        self.assertEqual(self.site.count("history"), 4)
        self.assertEqual(self.site.count("family_bookings"), 1)

    def test_transfer_at_commit_hides_all_references_without_reversing_visits(self):
        @contextmanager
        def transfer_at_commit():
            with self.site.command() as api:
                yield api
            self.site.change("UPDATE people SET office='east' WHERE id='child3'")

        with self.assertRaises(Held):
            self.booking.confirm(transfer_at_commit, ALICE, self.session, self.selection,
                                 "original", tuple(self.choices))
        self.assertEqual(self.site.count("history"), 4)
        self.assertEqual(self.site.count("family_bookings"), 1)
        with self.assertRaises(Held):
            self.book()

    def test_cancel_at_replay_commit_withholds_stale_group(self):
        visits = self.book()

        @contextmanager
        def cancel_after_receipt():
            with self.site.command() as api:
                yield api
            self.site.change("UPDATE visits SET state='cancelled' WHERE id=?", visits[1])

        with self.assertRaises(Held):
            self.booking.confirm(cancel_after_receipt, ALICE, self.session, self.selection,
                                 "original", tuple(self.choices))
        self.assertEqual(self.site.count("history"), 4)

    def test_cancelled_appointment_never_reconfirms(self):
        result = self.book()
        self.site.change("UPDATE visits SET state='cancelled' WHERE id=?", result[-1])
        with self.assertRaises(Held):
            self.book()
        self.assertEqual(self.site.count("history"), 4)

    def test_slot_revision_checked_before_writing(self):
        self.site.change("UPDATE slots SET revision=2 WHERE id='slot-child3'")
        with self.assertRaises(SlotTaken):
            self.book()
        self.assertEqual(self.site.count("history"), 0)

    def test_gap_and_different_clinician_with_current_slot_revision_are_refused(self):
        for edit in ("starts=starts+60", "clinician='Dr Lake'", "location='East'"):
            with self.subTest(edit=edit):
                self.site.change("UPDATE slots SET starts=ends-1200,clinician='Dr Aspen',location='West clinic' "
                                 "WHERE id='slot-child3'")
                self.site.change("UPDATE slots SET " + edit + " WHERE id='slot-child3'")
                with self.site.command() as api:
                    rev = api.one("SELECT revision FROM slots WHERE id='slot-child3'")["revision"]
                self.choices[-1] = Choice("child3", self.grants[-1].id, "slot-child3", rev)
                with self.assertRaises(Held):
                    self.book()
                self.assertEqual(self.site.count("history"), 0)
