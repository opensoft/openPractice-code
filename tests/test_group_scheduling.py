"""Synthetic acceptance for family appointments and roster demand."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime
from threading import Barrier
from unittest import TestCase

from open_practice.group_scheduling import GroupSchedule, Need, Segment, Visit, Window


MON = date(2027, 1, 4)
WED = date(2027, 1, 6)
FRI = date(2027, 1, 8)
FAMILY = (Visit("mother", 30), Visit("child1", 20), Visit("child2", 20), Visit("child3", 20))


class FamilyTests(TestCase):
    def setUp(self):
        self.grants = {
            ("parent", "office", v.patient) for v in FAMILY
        } | {("other", "west", "stranger"), ("parent", "west", "child2")}
        self.office = Window(MON, "office", "doctor", 540, 630)
        self.windows = [self.office]
        self.schedule = GroupSchedule(
            "practice",
            authorize=lambda actor, site, patient: (actor, site, patient) in self.grants,
            windows=lambda: self.windows,
        )

    def choices(self, visits=FAMILY, **filters):
        return self.schedule.family_options("parent", "office", visits, **filters)

    def test_consecutive_independent_visits_and_safe_retry(self):
        block, = self.choices()
        self.assertEqual((block.start, block.end), (540, 630))
        result = self.schedule.confirm("parent", block, "order")
        self.assertEqual(len({a.reference for a in result}), 4)
        self.assertEqual(len({a.group for a in result}), 1)
        self.assertEqual({(a.day, a.site, a.provider) for a in result}, {(MON, "office", "doctor")})
        self.assertEqual(
            [(a.patient, a.start, a.end) for a in result],
            [("mother", 540, 570), ("child1", 570, 590), ("child2", 590, 610), ("child3", 610, 630)],
        )
        self.assertEqual(self.schedule.confirm("parent", block, "order"), result)
        self.assertEqual(self.choices(), ())
        reordered = replace(block, visits=FAMILY[::-1])
        with self.assertRaises(ValueError):
            self.schedule.confirm("parent", reordered, "order")

    def test_adjacent_windows_cannot_be_combined_across_providers_sites_or_days(self):
        self.windows = [
            replace(self.office, end=600),
            replace(self.office, start=600, provider="substitute"),
            replace(self.office, start=600, site="west"),
            replace(self.office, start=600, day=WED),
        ]
        self.assertEqual(self.choices(), ())

    def test_adjacent_windows_cover_individual_visits_and_recheck_resources(self):
        family = (Visit("mother", 30), Visit("child1", 30, "child", ("assistant",)))
        first = replace(self.office, end=570)
        second = replace(self.office, start=570, end=600, visit_types=("child",), resources=("assistant",))
        self.windows = [second, first]
        block, = self.choices(family)
        self.assertEqual((block.start, block.end), (540, 600))
        for unavailable in (replace(second, resources=()), replace(second, visit_types=("standard",)),
                            replace(second, start=571), replace(second, provider="another"),
                            replace(second, day=WED), replace(second, site="west")):
            with self.subTest(unavailable=unavailable):
                self.windows = [first, unavailable]
                self.assertEqual(self.choices(family), ())
                with self.assertRaises(ValueError):
                    self.schedule.confirm("parent", block, "order")
        self.windows = [first, second]
        booked = self.schedule.confirm("parent", block, "order")
        self.assertEqual([(a.start, a.end) for a in booked], [(540, 570), (570, 600)])

    def test_a_single_visit_cannot_span_partial_windows(self):
        self.windows = [replace(self.office, end=570), replace(self.office, start=570, end=600)]
        self.assertEqual(self.choices((Visit("mother", 40), Visit("child1", 20))), ())

    def test_patient_subset_order_date_provider_and_time_preferences(self):
        self.windows.extend([self.office, replace(self.office, provider="other", day=WED)])
        self.assertEqual(len(self.choices()), 2)
        self.assertEqual(self.choices(day=MON, provider="other"), ())
        self.assertEqual(self.choices(earliest=541), ())
        self.assertEqual(self.choices(latest=629), ())
        pair = (FAMILY[3], FAMILY[1])
        offers = self.choices(pair, day=MON, through=FRI, provider="other", earliest=550, latest=620)
        self.assertEqual([(b.day, b.start, b.end) for b in offers], [(WED, 555, 595), (WED, 570, 610)])
        booked = self.schedule.confirm("parent", offers[0], "pair")
        self.assertEqual([a.patient for a in booked], ["child3", "child1"])

    def test_selected_child_first_unlocks_a_short_window_with_required_resources(self):
        child = Visit("child2", 20, "pediatric", ("assistant",))
        visits = (*FAMILY[:2], child, FAMILY[3])
        early = replace(self.office, end=560, visit_types=("pediatric",), resources=("assistant",))
        later = replace(self.office, start=560)
        self.windows = [later, early, replace(early, provider="other"), replace(later, provider="other")]
        self.assertEqual(self.choices(visits), ())
        self.assertEqual(self.choices(visits, first_patient="child2", earliest=541), ())
        offer, = self.choices(iter(visits), first_patient="child2", day=MON, through=WED, provider="doctor")
        self.assertEqual(offer.visits, (child, FAMILY[0], FAMILY[1], FAMILY[3]))
        self.assertEqual((offer.day, offer.provider, offer.site), (MON, "doctor", "office"))
        booked = self.schedule.confirm("parent", offer, "preferred")
        self.assertEqual(
            [(a.patient, a.start, a.end) for a in booked],
            [("child2", 540, 560), ("mother", 560, 590), ("child1", 590, 610), ("child3", 610, 630)],
        )
        self.assertEqual((booked[0].visit_type, booked[0].resources), ("pediatric", ("assistant",)))
        self.assertEqual(self.schedule.confirm("parent", offer, "preferred"), booked)
        self.grants.remove(("parent", "office", "child2"))
        with self.assertRaises(PermissionError):
            self.schedule.current_appointment("parent", booked[0].reference)
        self.assertEqual(self.schedule.current_appointment("parent", booked[1].reference), booked[1])

    def test_first_patient_must_be_selected_and_authorized_without_adding_visits(self):
        pair = FAMILY[:2]
        self.assertEqual(self.choices(pair, first_patient="mother"), self.choices(pair))
        for invalid in ("child2", "stranger", " ", 1):
            with self.assertRaises(ValueError):
                self.choices(pair, first_patient=invalid)
        self.grants.remove(("parent", "office", "child1"))
        with self.assertRaises(PermissionError):
            self.choices(pair, first_patient="child1")

    def test_grant_expiry_during_calendar_read_withholds_family_options(self):
        def read():
            self.grants.discard(("parent", "office", "child3"))
            return self.windows

        schedule = GroupSchedule(
            "practice", windows=read,
            authorize=lambda actor, site, patient: (actor, site, patient) in self.grants,
        )
        with self.assertRaises(PermissionError):
            schedule.family_options("parent", "office", FAMILY)

    def test_withdrawal_during_move_search_withholds_the_original_appointment(self):
        expired = False

        def read():
            if expired:
                self.grants.discard(("parent", "office", "child3"))
            return [self.office, replace(self.office, day=WED)]

        schedule = GroupSchedule(
            "practice", windows=read,
            authorize=lambda actor, site, patient: (actor, site, patient) in self.grants,
        )
        block, = schedule.family_options("parent", "office", FAMILY, day=MON)
        booked = schedule.confirm("parent", block, "first")
        refs = [visit.reference for visit in booked]
        expired = True
        with self.assertRaises(PermissionError):
            schedule.move_options("parent", refs, day=WED)
        self.assertEqual(schedule.current_appointment("parent", refs[0]), booked[0])

    def test_reordered_search_rechecks_the_first_grant_after_last_eligibility_lookup(self):
        checked = []

        def eligible(window, visit, start):
            checked.append((visit.patient, start))
            if visit.patient == "child3":
                self.grants.discard(("parent", "office", "child2"))
            return True

        schedule = GroupSchedule(
            "practice", windows=lambda: self.windows, eligible=eligible,
            authorize=lambda actor, site, patient: (actor, site, patient) in self.grants,
        )
        with self.assertRaises(PermissionError):
            schedule.family_options("parent", "office", FAMILY, first_patient="child2", latest=630)
        self.assertEqual(checked, [("child2", 540), ("mother", 560), ("child1", 590), ("child3", 610)])

    def test_resource_claim_after_reordered_search_prevents_partial_family_booking(self):
        interpreter = ("interpreter",)
        self.windows = [replace(self.office, resources=interpreter),
                        Window(MON, "west", "another", 560, 590, resources=interpreter)]
        family = (replace(FAMILY[0], resources=interpreter), *FAMILY[1:])
        offer, = self.choices(family, first_patient="child3")
        external = (Visit("stranger", 30, resources=interpreter),)
        competing, = self.schedule.family_options("other", "west", external)
        reservation, = self.schedule.confirm("other", competing, "other")
        with self.assertRaises(ValueError):
            self.schedule.confirm("parent", offer, "preferred")
        self.assertEqual(self.choices(family, first_patient="child3"), ())
        self.assertEqual(self.choices(), (replace(offer, visits=FAMILY),))
        self.schedule.cancel("other", reservation.reference)
        self.assertEqual(self.choices(family, first_patient="child3"), (offer,))
        self.assertEqual(len(self.schedule.confirm("parent", offer, "preferred")), 4)

    def test_selection_does_not_transfer_to_another_actor_or_practice(self):
        block, = self.choices()
        other = GroupSchedule("other", authorize=lambda *args: True, windows=lambda: self.windows)
        with self.assertRaises(PermissionError):
            self.schedule.confirm("other", block, "borrow")
        with self.assertRaises(PermissionError):
            other.confirm("parent", block, "borrow")
        self.assertEqual(self.choices(), (block,))

    def test_permission_failure_before_preview_after_preview_and_on_retry(self):
        block, = self.choices()
        grant = ("parent", "office", "child3")
        self.grants.remove(grant)
        with self.assertRaises(PermissionError):
            self.choices()
        with self.assertRaises(PermissionError):
            self.schedule.confirm("parent", block, "request")
        self.grants.add(grant)
        self.assertEqual(self.choices(), (block,))
        self.schedule.confirm("parent", block, "request")
        self.grants.remove(grant)
        with self.assertRaises(PermissionError):
            self.schedule.confirm("parent", block, "request")

    def test_revocation_during_last_eligibility_check_aborts_the_entire_booking(self):
        grant = ("parent", "office", "mother")
        revoke = False

        def check_eligibility(window, visit, start):
            if revoke and visit.patient == "child3":
                self.grants.discard(grant)
            return True

        schedule = GroupSchedule(
            "practice", windows=lambda: self.windows, eligible=check_eligibility,
            authorize=lambda actor, site, patient: (actor, site, patient) in self.grants,
        )
        block, = schedule.family_options("parent", "office", FAMILY)
        revoke = True
        with self.assertRaises(PermissionError):
            schedule.confirm("parent", block, "order")
        revoke = False
        self.grants.add(grant)
        self.assertEqual(schedule.family_options("parent", "office", FAMILY), (block,))
        self.assertEqual(len(schedule.confirm("parent", block, "order")), 4)

    def test_changed_calendar_and_patient_eligibility_are_rechecked(self):
        ineligible = set()
        schedule = GroupSchedule(
            "practice", authorize=lambda *args: True, windows=lambda: self.windows,
            eligible=lambda w, v, start: (w.provider, v.patient, start) not in ineligible,
        )
        block, = schedule.family_options("parent", "office", FAMILY)
        self.windows = [replace(self.office, end=629)]
        with self.assertRaises(ValueError):
            schedule.confirm("parent", block, "order")
        self.windows = [self.office]
        ineligible.add(("doctor", "child2", 590))
        self.assertEqual(schedule.family_options("parent", "office", FAMILY), ())
        with self.assertRaises(ValueError):
            schedule.confirm("parent", block, "order")
        ineligible.clear()
        self.assertEqual(schedule.family_options("parent", "office", FAMILY), (block,))

    def test_resource_room_patient_and_provider_conflicts_use_exact_intervals(self):
        portable = ("interpreter",)
        self.windows = [
            replace(self.office, resources=portable),
            Window(MON, "west", "other", 540, 630, resources=portable),
            Window(MON, "west", "doctor", 540, 630, resources=portable),
        ]
        self.assertEqual(self.choices((Visit("mother", 30, "specialized"),)), ())
        self.assertEqual(self.choices((Visit("mother", 30, resources=("room2",)),)), ())
        family = (replace(FAMILY[0], resources=portable), *FAMILY[1:])
        self.schedule.confirm("parent", self.choices(family)[0], "book")
        external = (Visit("stranger", 30, resources=portable),)
        available = self.schedule.family_options("other", "west", external)
        self.assertEqual([(b.provider, b.start) for b in available],
                         [("other", 570), ("other", 585), ("other", 600)])
        self.assertEqual(self.schedule.family_options(
            "parent", "west", (FAMILY[2],), earliest=590, latest=610, step=10,
        ), ())

    def test_cancellation_is_independent_and_retry_does_not_restore_it(self):
        block, = self.choices()
        visits = self.schedule.confirm("parent", block, "book")
        with self.assertRaises(PermissionError):
            self.schedule.cancel("other", visits[1].reference)
        cancelled = self.schedule.cancel("parent", visits[1].reference)
        self.assertTrue(cancelled.cancelled)
        self.assertEqual(self.schedule.cancel("parent", cancelled.reference), cancelled)
        replay = self.schedule.confirm("parent", block, "book")
        self.assertEqual(replay, (visits[0], cancelled, *visits[2:]))
        slot, = self.choices((FAMILY[1],), step=5)
        self.assertEqual((slot.start, slot.end), (570, 590))
        self.assertEqual(self.choices(), ())

    def booked_family(self):
        block, = self.choices()
        booked = self.schedule.confirm("parent", block, "initial")
        self.windows.append(replace(self.office, day=WED, provider="alternate"))
        return block, booked

    def test_move_overlapping_originals_leaves_other_visits_and_preserves_identity(self):
        block, booked = self.booked_family()
        refs = [booked[2].reference, booked[1].reference]
        self.grants.remove(("parent", "office", "mother"))
        move, = self.schedule.move_options("parent", refs, day=MON, step=5)
        self.assertEqual((move.start, move.end), (570, 610))
        moved = self.schedule.confirm("parent", move, "swap")
        self.assertEqual(moved, (
            replace(booked[2], start=570, end=590, revision=1),
            replace(booked[1], start=590, end=610, revision=1),
        ))
        self.assertEqual(self.schedule.confirm("parent", move, "swap"), moved)
        self.grants.add(("parent", "office", "mother"))
        self.assertEqual(self.schedule.confirm("parent", block, "initial"),
                         (booked[0], moved[1], moved[0], booked[3]))
        self.assertEqual(self.schedule.move_options("parent", refs, day=MON, step=5), ())
        with self.assertRaises(ValueError):
            self.schedule.confirm("parent", move, "stale")
        self.grants.remove(("parent", "office", "child1"))
        with self.assertRaises(PermissionError):
            self.schedule.confirm("parent", move, "swap")

    def test_move_to_original_slot_invalidates_old_previews_and_keeps_exact_receipts(self):
        block, booked = self.booked_family()
        refs = [booked[0].reference]
        outbound, stale = self.schedule.move_options("parent", refs, day=WED)[:2]
        receipt = self.schedule.confirm("parent", outbound, "out")
        back, = self.schedule.move_options("parent", refs, day=MON)
        with self.assertRaises(ValueError):
            self.schedule.confirm("parent", back, "out")
        returned, = self.schedule.confirm("parent", back, "back")
        self.assertEqual(returned, replace(booked[0], revision=2))
        self.assertEqual(self.schedule.confirm("parent", outbound, "out"), receipt)
        with self.assertRaises(ValueError):
            self.schedule.confirm("parent", stale, "stale")
        self.assertEqual(self.schedule.confirm("parent", block, "initial"), (returned, *booked[1:]))

    def test_move_requires_active_authorized_appointments_from_one_group(self):
        _, booked = self.booked_family()
        ref = booked[0].reference
        separate = self.choices(day=WED)[0]
        other = self.schedule.confirm("parent", separate, "another")
        for invalid in ([], [ref, ref], [ref, other[1].reference]):
            with self.assertRaises(ValueError):
                self.schedule.move_options("parent", invalid)
        with self.assertRaises(PermissionError):
            self.schedule.move_options("other", [ref])
        with self.assertRaises(PermissionError):
            self.schedule.move_options("parent", ["missing"])
        refs = [ref, booked[1].reference]
        move = self.schedule.move_options("parent", refs, day=MON, step=5)
        self.assertEqual(move, ())
        self.schedule.cancel("parent", ref)
        with self.assertRaises(ValueError):
            self.schedule.move_options("parent", refs)

    def test_move_rejects_changed_terms_even_if_new_terms_would_fit(self):
        block, booked = self.booked_family()
        selected = booked[2]
        move = self.schedule.move_options("parent", [selected.reference], day=WED)[0]
        visit, = move.visits
        self.windows.append(replace(self.windows[1], site="west"))
        for invalid in (
            replace(move, originals=()),
            replace(move, originals=(visit,)),
            replace(move, site="west"),
            replace(move, visits=(FAMILY[1],)),
            replace(move, visits=(replace(visit, minutes=15),)),
            replace(move, visits=(replace(visit, visit_type="other"),)),
            replace(move, visits=(replace(visit, resources=("device",)),)),
            replace(move, day=MON, provider=selected.provider, start=selected.start),
        ):
            with self.assertRaises(ValueError):
                self.schedule.confirm("parent", invalid, "move")
        self.assertEqual(self.schedule.confirm("parent", block, "initial"), booked)

    def test_grant_loss_late_collision_and_cancellation_preserve_remaining_originals(self):
        block, booked = self.booked_family()
        refs = [a.reference for a in booked[:2]]
        move = self.schedule.move_options("parent", refs, day=WED, provider="alternate")[0]
        grant = ("parent", "office", "child1")
        self.grants.remove(grant)
        with self.assertRaises(PermissionError):
            self.schedule.confirm("parent", move, "move")
        self.grants.add(grant)
        competing = self.choices(FAMILY[2:3], day=WED, earliest=570)[0]
        self.schedule.confirm("parent", competing, "competing")
        with self.assertRaises(ValueError):
            self.schedule.confirm("parent", move, "move")
        self.assertEqual(self.schedule.confirm("parent", block, "initial"), booked)
        cancelled = self.schedule.cancel("parent", refs[0])
        with self.assertRaises(ValueError):
            self.schedule.confirm("parent", move, "move")
        self.assertEqual(self.schedule.confirm("parent", block, "initial"), (cancelled, *booked[1:]))

    def test_move_rechecks_each_resource_and_final_grant_before_releasing_any_slot(self):
        revoke = False
        grant = ("parent", "office", "mother")

        def eligible(window, visit, _start):
            if revoke and visit.patient == "child1":
                self.grants.discard(grant)
            return True

        schedule = GroupSchedule(
            "practice", windows=lambda: self.windows, eligible=eligible,
            authorize=lambda actor, site, patient: (actor, site, patient) in self.grants,
        )
        pair = (FAMILY[0], Visit("child1", 20, "child", ("interpreter",)))
        source = replace(self.office, visit_types=("standard", "child"), resources=("interpreter",))
        target = replace(source, day=WED)
        self.windows = [source, target]
        initial = schedule.family_options("parent", "office", pair, day=MON)[0]
        booked = schedule.confirm("parent", initial, "initial")
        refs = [a.reference for a in booked]
        move = schedule.move_options("parent", refs, day=WED)[0]
        self.windows = [source, replace(target, resources=())]
        with self.assertRaises(ValueError):
            schedule.confirm("parent", move, "move")
        self.windows = [source, target]
        revoke = True
        with self.assertRaises(PermissionError):
            schedule.confirm("parent", move, "move")
        self.grants.add(grant)
        revoke = False
        self.assertEqual(schedule.confirm("parent", initial, "initial"), booked)
        moved = schedule.confirm("parent", move, "move")
        self.assertEqual(moved, tuple(replace(a, day=WED, revision=1) for a in booked))

    def test_competing_moves_cannot_apply_a_stale_preview_or_duplicate_a_retry(self):
        block, booked = self.booked_family()
        refs = [a.reference for a in booked[1:]]
        moves = self.schedule.move_options("parent", refs, day=WED)
        barrier = Barrier(2)

        def move(index):
            barrier.wait(timeout=5)
            try:
                return self.schedule.confirm("parent", moves[index], str(index))
            except ValueError:
                return ()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(move, (0, 1)))
        self.assertEqual(sorted(map(len, results)), [0, 3])
        winner = 0 if results[0] else 1
        moved = results[winner]
        self.assertEqual(self.schedule.confirm("parent", moves[winner], str(winner)), moved)
        self.assertEqual(self.schedule.confirm("parent", block, "initial"), (booked[0], *moved))
        self.assertEqual([(a.day, a.provider) for a in moved], [(WED, "alternate")] * 3)
        self.assertEqual([a.reference for a in moved], refs)
        self.assertEqual(len(self.choices(FAMILY[1:], day=MON)), 1)

    def race(self, keys):
        barrier = Barrier(len(keys))
        block, = self.choices()

        def book(key):
            barrier.wait(timeout=5)
            try:
                return self.schedule.confirm("parent", block, key)
            except ValueError:
                return ()

        with ThreadPoolExecutor(max_workers=len(keys)) as pool:
            return list(pool.map(book, keys))

    def test_competing_confirmations_cannot_leave_partial_visits(self):
        self.assertEqual(sorted(map(len, self.race(["first", "second"]))), [0, 4])

    def test_last_interval_taken_after_search_leaves_the_other_minutes_free(self):
        preview, = self.choices()
        self.grants.add(("other", "office", "stranger"))
        last, = self.schedule.family_options(
            "other", "office", (Visit("stranger", 20),), earliest=610, step=5,
        )
        self.schedule.confirm("other", last, "order")
        with self.assertRaises(ValueError):
            self.schedule.confirm("parent", preview, "order")
        available, = self.choices(FAMILY[:3])
        self.assertEqual((available.start, available.end), (540, 610))
        self.assertEqual(len(self.schedule.confirm("parent", available, "order")), 3)

    def test_simultaneous_retries_share_the_same_booking_references(self):
        first, second = self.race(["same", "same"])
        self.assertEqual(len(first), 4)
        self.assertEqual(first, second)

    def test_invalid_input_cannot_accidentally_increase_capacity(self):
        for value in (0, -1, 1.25, True, 1441):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Visit("child1", value)
        for invalid in ([], [FAMILY[0], FAMILY[0]]):
            with self.assertRaises(ValueError):
                self.choices(invalid)
        for filters in ({"step": 0}, {"day": FRI, "through": MON}, {"day": datetime(2027, 1, 4)},
                        {"earliest": -10}, {"latest": 1441}):
            with self.assertRaises(ValueError):
                self.choices(**filters)
        with self.assertRaises(ValueError):
            replace(self.office, end=1441)
        with self.assertRaises(ValueError):
            replace(self.office, start=630)
        with self.assertRaises(ValueError):
            replace(self.office, visit_types="standard")
        with self.assertRaises(ValueError):
            Visit("child1", 20, resources="portable")
        block, = self.choices()
        with self.assertRaises(ValueError):
            self.schedule.confirm("parent", block, " ")


class RoundsTests(TestCase):
    def setUp(self):
        self.roster = {("nurse", "east"): {"r1", "r2", "r3", "r4"},
                       ("second", "east"): {"r1"}, ("nurse", "west"): {"r2"}}
        self.schedule = GroupSchedule(
            "practice", windows=lambda: (),
            authorize=lambda actor, site, patient: patient in self.roster.get((actor, site), set()),
        )
        self.residents = (Need("r1", "a", 15), Need("r2", "b", 30), Need("r3", "c", 20), Need("r4", "d", 25))

    def test_service_and_permissions_must_still_match_when_submitting_the_batch(self):
        for reason in ("permission", "period", "missing"):
            with self.subTest(reason=reason):
                authorized = {"nurse", "staff"}
                lookups = []

                def service_start(site, patient):
                    lookups.append(patient)
                    if reason == "permission" and patient == "r2":
                        authorized.discard("nurse")
                    if reason == "missing":
                        return None
                    if reason == "period" and lookups.count(patient) > 1:
                        return datetime(2027, 1, 2)
                    return datetime(2027, 1, 1)

                schedule = GroupSchedule("practice", windows=lambda: (), service_start=service_start,
                                         authorize=lambda actor, site, patient: actor in authorized)
                with self.assertRaises(PermissionError):
                    schedule.add_to_rounds("nurse", "east", self.residents[:2])
                self.assertEqual(schedule.demand("staff", "east"), ())

    def test_two_shifts_submit_one_need_without_a_provider_or_date(self):
        queue = self.schedule.add_to_rounds("nurse", "east", self.residents)
        self.assertEqual(sum(n.minutes for n in queue), 90)
        self.assertEqual(self.schedule.add_to_rounds("second", "east", [self.residents[0]]), queue[:1])
        separate = Need("r1", "second-need", 15)
        self.assertEqual(self.schedule.add_to_rounds("nurse", "east", [separate]), (*queue, separate))
        self.assertEqual(self.schedule.demand("nurse", "west"), ())
        self.assertEqual(self.schedule.demand("former", "east"), ())
        self.assertEqual(self.schedule.demand("second", "east"), (queue[0], separate))
        self.roster["second", "east"].clear()
        self.assertEqual(self.schedule.demand("second", "east"), ())
        self.assertEqual(self.schedule.plan_rounds("second", "east", [Segment(MON, "doc", 120)]).assigned, ())

    def test_unknown_estimate_stays_visible_alongside_schedulable_visits(self):
        unknown = Need("r1", "need")
        known = self.residents[1]
        self.schedule.add_to_rounds("nurse", "east", [unknown, known])
        monday = Segment(MON, "doc", 60)
        plan = self.schedule.plan_rounds("nurse", "east", [monday])
        self.assertEqual(plan.assigned, ((known, monday),))
        self.assertEqual(plan.pending, (unknown,))
        updated = replace(unknown, minutes=30)
        self.schedule.add_to_rounds("nurse", "east", [updated])
        self.assertEqual(self.schedule.add_to_rounds("nurse", "east", [unknown]), (updated, known))

    def test_conflict_or_unauthorized_submission_does_not_overwrite_a_queue(self):
        saved = self.schedule.add_to_rounds("nurse", "east", self.residents[:1])
        conflict = replace(saved[0], minutes=5)
        with self.assertRaises(ValueError):
            self.schedule.add_to_rounds("nurse", "east", [self.residents[1], conflict])
        new_need = Need("r1", "new", 15)
        with self.assertRaises(PermissionError):
            self.schedule.add_to_rounds("second", "east", [new_need, self.residents[1]])
        self.assertEqual(self.schedule.demand("nurse", "east"), saved)

    def test_fixed_flexible_and_on_demand_capacity_do_not_silently_expand(self):
        requests = [Need("r1", str(i), 15 if i < 10 else 30) for i in range(14)]
        self.schedule.add_to_rounds("nurse", "east", requests)
        monday = Segment(MON, "doc", 120)
        wednesday = Segment(WED, "doc", 60, mode="flexible")
        friday = Segment(FRI, "doc", 90, mode="on-demand")
        plan = self.schedule.plan_rounds("nurse", "east", [friday, wednesday, monday])
        self.assertEqual(sum(n.minutes for n, s in plan.assigned if s == monday), 120)
        self.assertEqual(sum(n.minutes for n, s in plan.assigned if s == wednesday), 60)
        self.assertEqual(sum(n.minutes for n in plan.pending), 90)
        self.assertEqual(self.schedule.demand("nurse", "east"), tuple(requests))
        approved = replace(friday, confirmed=True)
        self.assertFalse(self.schedule.plan_rounds("nurse", "east", [approved, wednesday, monday]).pending)
        extra = Need("r2", "extra", 10)
        self.schedule.add_to_rounds("nurse", "east", [extra])
        self.assertEqual(self.schedule.plan_rounds("nurse", "east", [monday, wednesday, approved]).pending, (extra,))

    def test_recurring_requests_recheck_each_slot_and_required_provider(self):
        series = Need("r2", "follow-up", 20, MON, "doc").recurring(every_days=2, count=3)
        self.assertEqual([n.day for n in series], [MON, WED, FRI])
        general = Need("r1", "undated", 20)
        for _ in range(2):
            self.schedule.add_to_rounds("nurse", "east", [general, *series])
        monday = Segment(MON, "doc", 20)
        wednesday = Segment(WED, "substitute", 20)
        friday = Segment(FRI, "doc", 20)
        plan = self.schedule.plan_rounds("nurse", "east", [monday, wednesday, friday])
        self.assertEqual(plan.assigned, ((series[0], monday), (general, wednesday), (series[2], friday)))
        self.assertEqual(plan.pending, (series[1],))

    def test_parallel_provider_capacity_must_be_distinct(self):
        self.schedule.add_to_rounds("nurse", "east", self.residents)
        first = Segment(MON, "doc", 45)
        overlap = replace(first, start=30)
        with self.assertRaises(ValueError):
            self.schedule.plan_rounds("nurse", "east", [first, overlap])
        second = Segment(MON, "other", 45)
        plan = self.schedule.plan_rounds("nurse", "east", [first, second])
        self.assertEqual(len(plan.assigned), 4)
        self.assertFalse(plan.pending)

    def test_parallel_providers_cannot_see_one_resident_at_overlapping_times(self):
        first = Need("r1", "a", 30)
        second = Need("r1", "b", 30)
        other = Need("r2", "c", 30)
        self.schedule.add_to_rounds("nurse", "east", [first, second, other])
        early = Segment(MON, "doc", 30, start=540)
        for start in (540, 555, 569):
            with self.subTest(start=start):
                parallel = Segment(MON, "other", 30, start=start)
                plan = self.schedule.plan_rounds("nurse", "east", [early, parallel])
                self.assertEqual(plan.assigned, ((first, early), (other, parallel)))
                self.assertEqual(plan.pending, (second,))
        parallel = Segment(MON, "other", 30, start=540)
        for later in (Segment(MON, "third", 30, start=570), Segment(WED, "third", 30, start=540)):
            with self.subTest(later=later):
                plan = self.schedule.plan_rounds("nurse", "east", [later, early, parallel])
                self.assertEqual(plan.assigned, ((first, early), (other, parallel), (second, later)))
                self.assertFalse(plan.pending)

    def test_deferred_resident_fits_after_another_visit_in_the_same_segment(self):
        first = Need("r1", "a", 30, provider="doc")
        second = Need("r1", "b", 30, provider="other")
        third = Need("r2", "c", 30, provider="other")
        self.schedule.add_to_rounds("nurse", "east", [first, second, third])
        early = Segment(MON, "doc", 30, start=540)
        parallel = Segment(MON, "other", 60, start=540)
        plan = self.schedule.plan_rounds("nurse", "east", [early, parallel])
        self.assertEqual(plan.assigned, ((first, early), (third, parallel), (second, parallel)))
        self.assertFalse(plan.pending)

    def test_resident_is_free_outside_actual_visit_even_in_overlapping_segments(self):
        first, second = Need("r1", "a", 30, provider="doc"), Need("r1", "b", 30, provider="other")
        other = Need("r2", "c", 30, provider="doc")
        self.schedule.add_to_rounds("nurse", "east", [first, other, second])
        early = Segment(MON, "doc", 60, start=540)
        later = Segment(MON, "other", 30, start=570)
        plan = self.schedule.plan_rounds("nurse", "east", [early, later])
        self.assertEqual(plan.assigned, ((first, early), (other, early), (second, later)))
        self.assertFalse(plan.pending)

    def test_invalid_rounds_inputs(self):
        with self.assertRaises(ValueError):
            Need("r1", "a", 0)
        undated = Need("r1", "a")
        with self.assertRaises(ValueError):
            undated.recurring(every_days=1, count=2)
        dated = Need("r1", "a", 15, MON)
        with self.assertRaises(ValueError):
            dated.recurring(every_days=1, count=-1)
        with self.assertRaises(ValueError):
            Segment(MON, "doc", -10)
        with self.assertRaises(ValueError):
            Segment(MON, "doc", 30, start=1439)
        with self.assertRaises(ValueError):
            Segment(MON, "doc", 10, mode="extra")
