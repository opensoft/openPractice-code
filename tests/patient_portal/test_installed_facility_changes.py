"""Exercise installed date actions using the same isolated in-memory site as the portal tests."""

from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

if __package__:
    from .test_installed_portal import Memory, rounds, transport
else:
    from test_installed_portal import Memory, rounds, transport


class FacilityChanges(TestCase):
    def setUp(self):
        self.db = Memory()
        until = self.db.now + 35 * 86400
        self.member = dict(start=self.db.now - 1, until=until, label="Resident A1", minutes=15)
        self.members = {"A1": self.member, "A2": dict(self.member, label="Resident A2")}
        window = dict(day=0, start=780, minutes=180, outbound=15, setup=5)
        site = dict(label="Willow", roster=self.members, capacity=[window])
        self.v = SimpleNamespace(
            db=self.db,
            user="maya",
            zone="UTC",
            selections=["A1", "A2"],
            actions={},
            policy=dict(office="office", week="2029-12-31", sites={"A": site}),
            account=dict(expires=until, sites={"A": until}),
            render=lambda title, sections: sections,
        )
        self.v.button = transport.View.button.__get__(self.v)
        self.v.select = transport.View.select.__get__(self.v)
        for mock in (
            patch.object(rounds, "frappe", SimpleNamespace(PermissionError=PermissionError)),
            patch.object(rounds.audit, "record_portal_response"),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        rounds.add_requests(self.v, "A", self.members, "request")
        self.v.selections = []
        self.first, self.second, self.third = [d.isoformat() for d in rounds.dates(self.v.policy, "A")]

    def click(self, page, label):
        (action,) = [a for s in page for a in s["actions"] if a["label"] == label]
        self.v.key = action["key"]
        command, data, _ = self.v.actions[self.v.key]
        if command == "site":
            return rounds.facility(self.v, command, data)
        return rounds.request_change(self.v, command, data)

    def review(self):
        return self.click(rounds.facility(self.v, "site", "A"), "Review dates for Resident A1")

    def apply(self, label):
        return self.click(self.click(self.review(), label), "Confirm request date")

    def pending(self):
        return [r for r in self.db.get("needs", "A").values() if r["resident"] == "A1"]

    def test_date_move_and_add_preserve_other_requests_and_shared_draft(self):
        draft = dict(revision=2, entries={"A2": self.member["start"]})
        self.db.put("draft", "A", draft)
        original = self.db.get("needs", "A")
        review = self.review()
        self.assertFalse(any("Add date" in a["label"] for s in review for a in s["actions"]))
        preview = self.click(review, "Choose date · " + self.first)
        self.click(preview, "Keep current requests")
        self.assertEqual(self.db.get("needs", "A"), original)
        self.apply("Choose date · " + self.first)
        (first,) = self.pending()
        self.assertEqual(first["day"], self.first)
        self.member["minutes"] = 25
        self.apply(f"Move {self.first} to {self.second}")
        self.assertEqual(self.db.get("request_change", self.v.key)["before"], first)
        self.apply("Add date · " + self.third)
        self.assertEqual(
            sorted((r["day"], r["minutes"]) for r in self.pending()), [(self.second, 15), (self.third, 25)]
        )
        actions = [a["label"] for s in self.review() for a in s["actions"]]
        self.assertNotIn("Add date · " + self.second, actions)
        self.assertNotIn(f"Move {self.third} to {self.second}", actions)
        self.assertEqual(self.db.get("counter", "calendar"), 4)
        self.assertEqual(self.db.get("draft", "A"), draft)
        for key, row in original.items():
            if row["resident"] == "A2":
                self.assertEqual(self.db.get("needs", "A")[key], row)

    def test_standing_after_single_date_fills_only_missing_weeks_and_preserves_prior_minutes(self):
        self.apply("Choose date · " + self.first)
        (first,) = self.pending()
        other = [r for r in self.db.get("needs", "A").values() if r["resident"] == "A2"]
        self.member["minutes"] = 25
        self.v.selections = ["A1"]
        self.db.put(
            "draft", "A", dict(revision=2, entries={"A1": self.member["start"], "A2": self.member["start"]})
        )
        for revision, expected in ((2, 2), (3, 0)):
            context = dict(
                site="A",
                revision=revision,
                roster=rounds.fingerprint(self.members),
                dates=[self.first, self.second, self.third],
            )
            rounds.facility(self.v, "standing", context)
            self.assertTrue(self.v.message.startswith(f"{expected} new requests."))
            rows = self.pending()
            self.assertEqual(len(rows), 3)
            self.assertIn(first, rows)
            self.assertEqual(
                sorted((r["day"], r["minutes"]) for r in rows),
                [(self.first, 15), (self.second, 25), (self.third, 25)],
            )
            self.assertEqual(self.db.get("draft", "A")["entries"], {"A2": self.member["start"]})
            self.assertEqual([r for r in self.db.get("needs", "A").values() if r["resident"] == "A2"], other)
            self.assertEqual(self.db.get("counter", "calendar"), 3)

    def test_partial_series_skips_elapsed_date_without_backdating_or_losing_future_week(self):
        self.apply("Choose date · " + self.second)
        self.v.selections = ["A1"]
        self.db.now = int(datetime(2029, 12, 31, 13, tzinfo=timezone.utc).timestamp())
        self.assertTrue(rounds.add_requests(self.v, "A", self.members, "standing"))
        self.assertEqual(sorted(r["day"] for r in self.pending()), [self.second, self.third])
        self.assertTrue(self.v.message.startswith("1 new request."))
        self.assertTrue(rounds.add_requests(self.v, "A", self.members, "standing"))
        self.assertEqual(len(self.pending()), 2)

    def test_open_series_must_be_reviewed_again_when_a_shift_starts(self):
        self.apply("Choose date · " + self.second)
        self.db.put("draft", "A", dict(revision=1, entries={"A1": self.member["start"]}))
        self.v.selections = ["A1"]
        self.db.now = int(datetime(2029, 12, 31, 12, 59, tzinfo=timezone.utc).timestamp())

        def submit(screen, label):
            (button,) = [item for item in screen[0]["actions"] if item["label"] == label]
            command, data, _ = self.v.actions[button["key"]]
            return rounds.facility(self.v, command, data)

        before = deepcopy(self.db.rows)
        screen = rounds.facility(self.v, "site", "A")
        self.db.now += 60
        refreshed = submit(screen, "Request three weekly rounds")
        self.assertIn("Weekly dates changed", self.v.message)
        self.assertEqual(before, self.db.rows)
        self.assertTrue(refreshed[0]["choices"][0]["checked"])
        submit(refreshed, "Request two weekly rounds")
        self.assertEqual(sorted(row["day"] for row in self.pending()), [self.second, self.third])
        self.assertFalse(self.db.get("draft", "A")["entries"])

    def test_expired_series_keeps_shared_draft(self):
        self.db.now += 18 * 86400
        self.v.selections = ["A1"]
        draft = dict(revision=1, entries={"A1": self.member["start"]})
        self.db.put("draft", "A", draft)
        before = deepcopy(self.db.rows)
        rounds.facility(
            self.v, "standing", dict(site="A", revision=1, roster=rounds.fingerprint(self.members))
        )
        self.assertEqual(self.db.rows, before)
        self.assertIn("No future", self.v.message)

    def test_new_admission_can_choose_a_date_used_by_an_earlier_stay(self):
        self.apply("Choose date · " + self.first)
        (old,) = self.pending()
        self.member["start"] = self.db.now
        self.v.selections = ["A1"]
        self.assertTrue(rounds.add_requests(self.v, "A", self.members, "request"))
        self.v.selections = []
        self.apply("Choose date · " + self.first)
        self.assertIn(old, self.pending())
        self.assertEqual(len(self.pending()), 2)
        active = [r for r in rounds.current(self.v, "A").values() if r["resident"] == "A1"]
        self.assertEqual([(r["day"], r["admission"]) for r in active], [(self.first, self.db.now)])

    def test_mixed_undated_and_dated_selection_refuses_whole_series(self):
        self.apply("Choose date · " + self.first)
        self.v.selections = ["A1", "A2"]
        before = deepcopy(self.db.rows)
        self.assertFalse(rounds.add_requests(self.v, "A", self.members, "standing"))
        self.assertFalse(rounds.add_requests(self.v, "A", self.members, "request"))
        self.assertEqual(self.db.rows, before)

    def test_other_coordinator_or_move_back_invalidates_old_confirmation(self):
        self.apply("Choose date · " + self.first)
        preview = self.click(self.review(), "Add date · " + self.second)
        self.v.user = "other"
        self.apply(f"Move {self.first} to {self.third}")
        self.apply(f"Move {self.third} to {self.first}")
        self.v.user = "maya"
        with self.assertRaises(PermissionError):
            self.click(preview, "Confirm request date")
        self.assertEqual([r["day"] for r in self.pending()], [self.first])

    def test_new_membership_end_discharge_readmission_or_minutes_require_new_review(self):
        preview = self.click(self.review(), "Choose date · " + self.second)
        before = deepcopy(self.db.rows)
        for record, values in (
            (self.v.account["sites"], dict(A=self.db.now)),
            (self.v.account["sites"], dict(A=self.db.now + 7 * 86400)),
            (self.v.account, dict(expires=self.db.now + 7 * 86400)),
            (self.member, dict(until=self.db.now + 7 * 86400)),
            (self.member, dict(start=self.db.now)),
            (self.member, dict(minutes=35)),
        ):
            with self.subTest(values=values), patch.dict(record, values), self.assertRaises(PermissionError):
                self.click(preview, "Confirm request date")
        self.assertEqual(self.db.rows, before)

    def test_elapsed_window_cannot_be_moved_or_selected(self):
        preview = self.click(self.review(), "Choose date · " + self.first)
        self.db.now = int(datetime(2029, 12, 31, 13, tzinfo=timezone.utc).timestamp())
        with self.assertRaises(PermissionError):
            self.click(preview, "Confirm request date")
        actions = [a["label"] for s in self.review() for a in s["actions"]]
        self.assertNotIn("Choose date · " + self.first, actions)
        self.apply("Choose date · " + self.second)
        self.db.now += 7 * 86400
        actions = [a["label"] for s in self.review() for a in s["actions"]]
        self.assertNotIn(f"Move {self.second} to {self.third}", actions)
