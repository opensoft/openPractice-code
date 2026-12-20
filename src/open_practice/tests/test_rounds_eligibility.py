from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest import TestCase

from open_practice.parallel_rounds import Clinician, Need, preview
from open_practice.rounds_eligibility import Credential, Equipment, assess


DAY = date(2027, 1, 4)
NEXT = DAY + timedelta(days=7)


class DatedRoundsTests(TestCase):
    def setUp(self):
        self.clinicians = (
            Clinician("Choi", 540, 720, 30, 30), Clinician("Lee", 540, 660, 30, 30),
            Clinician("Kim", 540, 720, 30, 30), Clinician("Patel", 540, 720, 30, 30, eligible=False),
        )
        self.credentials = (
            Credential("P", "A", "rounds", "Choi", DAY, expires=NEXT),
            Credential("P", "A", "rounds", "Lee", DAY),
            Credential("P", "A", "rounds", "Kim", NEXT),
            Credential("P", "A", "rounds", "Patel", DAY),
        )
        self.needs = tuple(Need(f"V{i}", 15 if i <= 6 else 30) for i in range(1, 10))
        self.prior = preview(self.clinicians[:2], self.needs)
        self.permitted = {a.id: ("Kim",) for a in self.prior.assignments if a.provider == "Choi"}

    def check(self, **changes):
        args = dict(practice="P", site="A", day=NEXT, service="rounds", clinicians=self.clinicians,
                    needs=self.needs, credentials=self.credentials, prior=self.prior)
        return assess(**{**args, **changes})

    def test_expiry_flags_affected_visits_and_does_not_change_the_prior(self):
        before = self.check(day=DAY)
        self.assertEqual(before.preview.assignments, self.prior.assignments)
        self.assertEqual(before.affected, ())
        after = self.check()
        self.assertEqual(after.affected, tuple(self.permitted))
        self.assertEqual(set(after.preview.pending), set(self.permitted))
        self.assertEqual(after.preview.capacity, {"Lee": 60, "Kim": 120})
        self.assertIn("credential", after.unavailable["Choi"])
        self.assertEqual(len(after.prior.assignments), 9)
        self.assertEqual(after.prior.pending, {})
        self.assertEqual(self.check(day=DAY), before)

    def test_pending_proposal_cannot_erase_the_original_substitution_rules(self):
        expired = self.check()
        with self.assertRaisesRegex(ValueError, "baseline"):
            self.check(prior=expired.preview)
        again = self.check(prior=expired.prior)
        self.assertEqual(again.preview.pending, expired.preview.pending)
        self.assertEqual(again.affected, expired.affected)

    def test_substitute_restores_coverage_only_with_approval(self):
        result = self.check(substitutes=self.permitted)
        self.assertEqual(result.preview.pending, {})
        self.assertEqual(result.preview.headcount, 2)
        self.assertEqual(result.affected, tuple(self.permitted))
        self.assertEqual(result.alternatives["V1"], ("Kim",))
        self.assertEqual(result.alternatives["V8"], ())
        self.assertEqual([a.provider for a in result.preview.assignments], ["Kim"] * 7 + ["Lee"] * 2)
        restricted = self.check(substitutes={"V1": ("Kim",)})
        self.assertEqual(len(restricted.preview.pending), 6)
        self.assertEqual(restricted.preview.assignments[0].id, "V1")

    def test_allowed_backup_does_not_replace_an_available_prior_provider(self):
        first = replace(self.credentials[0], expires=None)
        credentials = (first, *self.credentials[1:])
        result = self.check(clinicians=self.clinicians[::-1], credentials=credentials,
                            substitutes=self.permitted)
        self.assertEqual(result.affected, ())
        self.assertEqual(result.preview.assignments, self.prior.assignments)
        self.assertEqual(result.alternatives["V1"], ("Kim",))

    def test_substitute_preserves_another_available_provider_with_equal_coverage(self):
        prior_team = [Clinician(name, 540, 570) for name in ("Choi", "Lee")]
        visits = [Need("first", 30), Need("second", 30)]
        prior = preview(prior_team, visits)
        team = [Clinician("Kim", 540, 600), *prior_team]
        result = self.check(clinicians=team, needs=visits, prior=prior,
                            substitutes={v.id: ("Kim",) for v in visits})
        self.assertEqual(result.preview.assignments[1], prior.assignments[1])
        self.assertEqual(result.affected, ("first",))
        capped = self.check(clinicians=team, needs=visits, prior=prior, cap=1,
                            substitutes={v.id: ("Kim",) for v in visits})
        self.assertEqual([a.provider for a in capped.preview.assignments], ["Kim", "Kim"])

    def test_changing_equipment_flags_the_visit_even_when_time_and_clinician_match(self):
        equipment = [Equipment("P", "A", DAY, name, 570, 690) for name in ("room", "scanner")]
        for before, after, changed in (((), ("room",), True), (("room",), (), True),
                                       (("room",), ("scanner",), True),
                                       (("room", "scanner"), ("scanner", "room"), False)):
            prior = preview(self.clinicians[:1], [Need("V1", 15, resources=before)],
                            resources={item.resource: ((570, 690),) for item in equipment})
            result = self.check(day=DAY, prior=prior, needs=[Need("V1", 15, resources=after)],
                                equipment=equipment)
            self.assertEqual(result.affected, ("V1",) if changed else ())

    def test_resident_restrictions_and_roster_status_still_apply(self):
        restricted = replace(self.needs[0], providers=("Choi",))
        result = self.check(needs=[restricted], substitutes={"V1": ("Kim", "Patel")})
        self.assertEqual(result.preview.assignments, ())
        self.assertEqual(result.alternatives["V1"], ())
        result = self.check(needs=self.needs[:1], substitutes={"V1": ("Patel",)})
        self.assertEqual(result.preview.assignments, ())
        wrong = replace(restricted, resident="another-resident")
        with self.assertRaises(ValueError):
            self.check(needs=[wrong])

    def test_clinician_cannot_borrow_a_credential_from_another_context(self):
        for fields in ({"practice": "Q"}, {"site": "B"}, {"service": "other"}, {"active": False}):
            change = replace(self.credentials[2], **fields)
            with self.subTest(fields=fields):
                result = self.check(credentials=(change,), prior=None)
                self.assertEqual(result.preview.eligible, 0)
                self.assertEqual(result.preview.assignments, ())
                self.assertEqual(result.affected, ())

    def test_leave_and_calendar_status_reduce_availability_only(self):
        result = self.check(substitutes=self.permitted, leave=(("Kim", NEXT), ("Lee", DAY)))
        self.assertEqual((result.preview.eligible, result.preview.available), (2, 1))
        self.assertEqual(result.unavailable["Kim"], "On leave")
        self.assertEqual(result.alternatives["V1"], ())
        pending = replace(self.clinicians[2], confirmed=False)
        result = self.check(clinicians=[pending], substitutes=self.permitted)
        self.assertEqual(result.unavailable["Kim"], "Availability unconfirmed")
        self.assertEqual(result.preview.assignments, ())

    def test_shared_equipment_blocks_otherwise_qualified_visits(self):
        needs = [replace(n, resources=("scanner",)) for n in self.needs]
        scanner = Equipment("P", "A", NEXT, "scanner", 570, 690)
        result = self.check(needs=needs, equipment=[scanner], substitutes=self.permitted)
        self.assertEqual(set(result.preview.pending), {"V8", "V9"})
        self.assertEqual(len(result.preview.assignments), 7)
        self.assertEqual(result.affected, tuple(n.id for n in needs))
        self.assertIn("simultaneous", result.preview.pending["V8"])
        self.assertEqual(result.preview.assignments[-1].end, 690)

    def test_multiple_resources_need_a_simultaneous_confirmed_window(self):
        scanner = Equipment("P", "A", NEXT, "scanner", 570, 600)
        room = Equipment("P", "A", NEXT, "room", 585, 630)
        visit = replace(self.needs[0], resources=("scanner", "room"))
        result = self.check(needs=[visit], equipment=[scanner, room], substitutes=self.permitted)
        slot, = result.preview.assignments
        self.assertEqual((slot.start, slot.end), (585, 600))
        for fields in ({"confirmed": False}, {"practice": "Q"}, {"site": "B"}, {"day": DAY},
                       {"start": 586}):
            other = replace(room, **fields)
            with self.subTest(fields=fields):
                result = self.check(needs=[visit], equipment=[scanner, other], substitutes=self.permitted)
                self.assertEqual(result.preview.assignments, ())
                self.assertEqual(result.alternatives["V1"], ())

    def test_cap_applies_to_joint_preview(self):
        result = self.check(substitutes=self.permitted, cap=1)
        self.assertEqual(result.preview.headcount, 1)
        self.assertEqual(result.preview.pending["V8"], "Provider cap reached")

    def test_invalid_clearances_and_resource_windows_are_rejected(self):
        instant = datetime(2027, 1, 4)
        with self.assertRaises(ValueError):
            replace(self.credentials[0], expires=DAY)
        with self.assertRaises(ValueError):
            replace(self.credentials[1], start=instant)
        with self.assertRaises(ValueError):
            replace(self.credentials[2], active=1)
        with self.assertRaises(ValueError):
            Equipment("P", "A", DAY, "scanner", 570, 570)
        with self.assertRaises(ValueError):
            Equipment("P", "A", DAY, "scanner", 570, 600, confirmed=1)
        with self.assertRaises(ValueError):
            self.check(substitutes={"V1": "Kim"})
        with self.assertRaises(ValueError):
            self.check(site=" ")
