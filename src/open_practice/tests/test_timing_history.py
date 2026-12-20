from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase

from open_practice.timing_history import Observation, TimingHistory


START = datetime(2027, 1, 4, 8, tzinfo=timezone.utc)
CONTACT = ("contact", "A1", "checkup")
DRIVE = ("travel", "office", "A", "Mon-AM")
SETUP = ("setup", "A")


def sample(ref, key=CONTACT, offset=0, minutes=23, **kwargs):
    start = START + timedelta(minutes=offset)
    return Observation(ref, key, start, start + timedelta(minutes=minutes),
                       provider="doctor", approved=True, **kwargs)


class TimingHistoryTests(TestCase):
    def setUp(self):
        self.history = TimingHistory("practice")

    def test_contact_ends_before_later_charting(self):
        visit = sample("v", planned_start=START, planned_end=START + timedelta(minutes=20))
        self.history.record(visit)
        self.history.record(sample("notes", ("charting", "A1"), 23, 12))
        self.history.record(sample("next", ("transition", "A"), 35, 5))
        forecast = self.history.forecast(CONTACT, 30, min_samples=1)
        self.assertEqual((forecast.minutes, forecast.samples, visit.variance), (23, 1, 3))
        self.assertEqual(self.history.forecast(SETUP, 5).samples, 0)
        self.assertEqual(self.history.forecast(DRIVE, 15).samples, 0)
        with self.assertRaises(ValueError):
            self.history.forecast(("charting", "A1"), 20)

    def test_exact_direction_period_patient_and_visit_type(self):
        keys = [DRIVE, ("travel", "A", "office", "Mon-AM"),
                ("travel", "office", "A", "Mon-PM"), SETUP, CONTACT,
                ("contact", "A2", "checkup"), ("contact", "A1", "procedure")]
        for i, key in enumerate(keys):
            self.history.record(sample(str(i), key, 30 * i, 10 + i))
        for i, key in enumerate(keys):
            estimate = self.history.forecast(key, 25, min_samples=1)
            self.assertEqual((estimate.minutes, estimate.samples), (10 + i, 1))

    def test_sparse_backoff_ceiling_mean_floor_and_historical_replay(self):
        for i, minutes in enumerate((14, 15, 17)):
            self.history.record(sample(str(i), CONTACT, 30 * i, minutes))
        sparse = self.history.forecast(CONTACT, 20, version=2)
        self.assertEqual((sparse.source, sparse.confidence, sparse.minutes), ("default", "sparse", 20))
        learned = self.history.forecast(CONTACT, 20)
        self.assertEqual((learned.source, learned.confidence, learned.minutes), ("learned", "sufficient", 16))
        self.assertEqual(self.history.forecast(CONTACT, 20, minimum=18).minutes, 18)
        self.assertEqual(self.history.forecast(CONTACT, 20, minimum=25, version=0).minutes, 25)

    def test_exclusions_and_idempotent_replay(self):
        good = sample("good")
        self.history.record(good)
        self.history.record(good)
        self.assertEqual(self.history.version, 1)
        self.history.record(replace(good, id="duplicate"))
        self.history.record(sample("delay", offset=30, exceptional=True))
        self.history.record(sample("paused", offset=60, interrupted=True))
        self.history.record(replace(sample("missing", offset=90), end=None))
        self.history.record(replace(sample("unapproved", offset=120), approved=False))
        result = self.history.forecast(CONTACT, 20, min_samples=1)
        self.assertEqual((result.minutes, result.samples), (23, 1))
        self.assertEqual(result.excluded, {"duplicate": "Duplicate interval", "delay": "Exceptional delay",
                                          "paused": "Interrupted", "missing": "Missing or invalid endpoints",
                                          "unapproved": "Unapproved"})

    def test_same_provider_overlap_held_and_other_provider_independent(self):
        self.history.record(sample("visit"))
        self.history.record(sample("drive", DRIVE, 20, 10))
        self.history.record(replace(sample("other", SETUP), provider="other"))
        self.assertEqual(self.history.forecast(CONTACT, 20).excluded["visit"], "Overlapping intervals")
        self.assertEqual(self.history.forecast(DRIVE, 20).samples, 0)
        self.assertEqual(self.history.forecast(SETUP, 5).samples, 1)

    def test_nested_intervals_are_excluded_across_keys_but_adjacent_time_counts(self):
        for entry in (sample("trip", DRIVE, minutes=60), sample("nested", offset=5),
                      sample("late", offset=30), sample("after", offset=60)):
            self.history.record(entry)
        forecast = self.history.forecast(CONTACT, default=20)
        self.assertEqual(forecast.samples, 1)
        self.assertEqual(set(forecast.excluded), {"nested", "late"})
        self.assertEqual(self.history.forecast(DRIVE, default=20).samples, 0)

    def test_concurrent_updates_have_distinct_replayable_revisions(self):
        def update(minutes):
            self.history.override(CONTACT, minutes, actor="staff", reason="reviewed")

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(update, range(1, 101)))
        for version, event in enumerate(self.history.revisions, 1):
            self.assertEqual(event.version, version)
            forecast = self.history.forecast(CONTACT, default=20, version=version)
            self.assertEqual(forecast.minutes, event.override)
        self.assertEqual(self.history.version, 100)

    def test_corrected_observations_preserve_prior_revision_and_audit(self):
        visit = sample("visit")
        changed = sample("visit", minutes=18)
        self.history.record(visit)
        with self.assertRaises(ValueError):
            self.history.record(changed)
        before = self.history.forecast(CONTACT, 20, min_samples=1)
        self.history.correct(changed, actor="staff", reason="Correct end time")
        self.assertEqual(self.history.forecast(CONTACT, 20, min_samples=1).minutes, 18)
        self.assertEqual(self.history.forecast(CONTACT, 20, min_samples=1, version=before.version), before)
        original, edit = self.history.revisions
        self.assertEqual(original.observation, visit)
        self.assertEqual((edit.version, edit.actor, edit.reason), (2, "staff", "Correct end time"))

    def test_contact_correction_retains_original_planned_duration(self):
        self.history.record(sample("visit", planned_start=START, planned_end=START + timedelta(minutes=20)))
        self.history.correct(sample("visit", minutes=24), actor="staff", reason="Actual contact")
        changed = sample("visit", planned_start=START, planned_end=START + timedelta(minutes=24))
        with self.assertRaises(ValueError):
            self.history.correct(changed, actor="staff", reason="New plan")
        self.assertEqual([event.observation.variance for event in self.history.revisions], [3, 4])

    def test_override_is_scoped_and_cannot_remove_floor(self):
        self.history.override(CONTACT, 12, actor="staff", reason="Reviewed")
        override = self.history.forecast(CONTACT, 30, minimum=15)
        self.assertEqual((override.minutes, override.source, override.samples), (15, "override", 0))
        self.assertEqual(self.history.forecast(SETUP, 5).minutes, 5)
        self.history.override(CONTACT, None, actor="staff", reason="Expired")
        self.assertEqual(self.history.forecast(CONTACT, 30).minutes, 30)
        self.assertEqual(self.history.forecast(CONTACT, 30, version=1).minutes, 12)

    def test_bad_data_and_unsupported_forecasts_do_not_change_history(self):
        visit = sample("test")
        naive = START.replace(tzinfo=None)
        partial = START + timedelta(seconds=1)
        with self.assertRaises(ValueError):
            self.history.correct(visit, actor="staff", reason="Missing")
        with self.assertRaises(ValueError):
            self.history.override(CONTACT, 0, actor="staff", reason="Invalid")
        with self.assertRaises(ValueError):
            self.history.override(CONTACT, 20, actor="staff", reason=" ")
        with self.assertRaises(ValueError):
            replace(visit, approved=1)
        with self.assertRaises(ValueError):
            replace(visit, start=naive)
        with self.assertRaises(ValueError):
            replace(visit, start=partial)
        with self.assertRaises(ValueError):
            self.history.forecast(CONTACT, 0)
        with self.assertRaises(ValueError):
            self.history.forecast((), 30)
        with self.assertRaises(ValueError):
            self.history.forecast(CONTACT, 30, version=5)
        self.assertEqual(self.history.revisions, ())
