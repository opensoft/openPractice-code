"""Staff coverage uses the same admission, time, and Desk checks at review and confirmation."""

from contextlib import ExitStack
from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

if __package__:
    from .test_installed_portal import Memory, rounds
else:
    from test_installed_portal import Memory, rounds


class StaffCoverage(TestCase):
    def setUp(self):
        self.db = Memory()
        self.window = dict(
            day=4,
            provider="person",
            start=780,
            minutes=120,
            mode="on-demand",
            confirmed=False,
            outbound=15,
            inbound=15,
            setup=5,
        )
        until = self.db.now + 35 * 86400
        self.members = {
            ref: dict(start=self.db.now - 1, until=until, label=ref, minutes=15) for ref in ("C1", "C2")
        }
        self.site = dict(label="Pine Lodge", roster=self.members, capacity=[self.window])
        self.v = SimpleNamespace(
            db=self.db,
            user="planner",
            zone="UTC",
            selections=list(self.members),
            policy=dict(week="2029-12-31", sites={"C": self.site}),
            account=dict(expires=until, sites={"C": until}),
            staff=Mock(),
            button=lambda label, name, data=None: dict(label=label, command=name, data=data),
            render=lambda title, sections: sections,
        )
        self.days = [d.isoformat() for d in rounds.dates(self.v.policy, "C")]
        self.desk = Mock()
        self.desk.db.get_value.return_value = "UTC"
        self.desk.db.get_values.return_value = []
        stack = ExitStack()
        self.addCleanup(stack.close)
        for module in (rounds, rounds.sessions):
            stack.enter_context(patch.object(module, "frappe", self.desk))
        self.desk.PermissionError = PermissionError
        stack.enter_context(patch.object(rounds.sessions, "_clinicians", return_value=[{}]))

    def submit(self, command="standing"):
        rounds.add_requests(self.v, "C", self.members, command)

    def review(self):
        (screen,) = rounds.plan(self.v)
        (action,) = [a for a in screen["actions"] if a["command"] == "team_review"]
        (review,) = rounds.team(self.v, action["command"], action["data"])
        (confirm,) = [a for a in review["actions"] if a["command"] == "team_confirm"]
        return review, confirm["data"]

    def assert_blocked(self, data):
        before = deepcopy(self.db.rows)
        with self.assertRaises(PermissionError):
            rounds.team(self.v, "team_confirm", data)
        self.assertEqual(before, self.db.rows)

    def test_individual_then_remaining_fridays_confirmed_together(self):
        self.submit()
        original = self.db.get("needs", "C")
        (screen,) = rounds.plan(self.v)
        first = next(a for a in screen["actions"] if a["command"] == "cover")
        rounds.confirm(self.v, first["data"])
        first_saved = self.db.get("coverage", ["C", self.days[0]])
        review, data = self.review()
        self.assertEqual(data["days"], self.days[1:])
        self.assertIn("6 requests · 90 minutes", review["lines"])
        self.assertIn("4 pending now · 0 pending after confirmation", review["lines"])
        for day in self.days[1:]:
            self.assertIn(
                f"{day} · 120 min shift · 30 driving · 5 setup · 85 patient minutes", review["lines"]
            )
            self.assertIsNone(self.db.get("coverage", ["C", day]))
        self.assertEqual(review["lines"].count("2 visits fit · 30 patient minutes needed"), 2)
        (screen,) = rounds.team(self.v, "team_confirm", data)
        self.assertIn("0 pending", screen["lines"])
        self.assertFalse(screen["actions"])
        self.assertEqual(self.db.get("needs", "C"), original)
        self.assertEqual(self.db.get("coverage", ["C", self.days[0]]), first_saved)
        self.assertEqual(self.db.get("counter", "calendar"), 3)
        for day in self.days[1:]:
            self.assertEqual(self.db.get("coverage", ["C", day])["actor"], "planner")
        self.assert_blocked(data)

    def test_one_undated_batch_uses_only_one_shift(self):
        self.submit("request")
        _, data = self.review()
        self.assertEqual(data["days"], self.days[:1])
        (screen,) = rounds.team(self.v, "team_confirm", data)
        self.assertIn("0 pending", screen["lines"])
        self.assertFalse(any(a["command"] == "team_review" for a in screen["actions"]))
        for day in self.days[1:]:
            self.assertIsNone(self.db.get("coverage", ["C", day]))

    def test_review_excludes_visits_after_discharge_and_empty_shifts(self):
        self.submit()
        for member in self.members.values():
            member["until"] = self.db.now + 10 * 86400
        review, data = self.review()
        self.assertEqual(data["days"], self.days[:1])
        self.assertIn("6 pending now · 4 pending after confirmation", review["lines"])
        self.window["minutes"] = 36
        self.assertFalse(any(a["command"] == "team_review" for a in rounds.plan(self.v)[0]["actions"]))

    def test_scope_and_revision_rechecked_before_any_writes(self):
        self.submit()
        _, data = self.review()
        self.assert_blocked(dict(data, days=data["days"][:1]))
        self.v.staff.side_effect = PermissionError
        self.assert_blocked(data)
        self.v.staff.side_effect = None
        self.db.revise()
        self.assert_blocked(data)
        _, data = self.review()
        needs = self.db.get("needs", "C")
        next(iter(needs.values()))["minutes"] += 1
        self.db.put("needs", "C", needs)
        self.assert_blocked(data)
        _, data = self.review()
        self.db.put("coverage", ["C", self.days[-1]], dict(window=self.window, actor="other"))
        self.assert_blocked(data)

    def test_desk_conflict_on_last_friday_or_elapsed_first_shift_invalidates_the_review(self):
        self.submit()
        _, data = self.review()

        class Row(dict):
            __getattr__ = dict.__getitem__

        booked = Row(
            stage="scheduled",
            name="visit",
            registry_patient="another",
            registry_provider="person",
            slot="14:45",
            day=self.days[-1],
        )
        self.desk.db.get_values.side_effect = [[], [], [booked]]
        self.assert_blocked(data)
        self.desk.db.get_values.side_effect = None
        self.db.now += 7 * 86400
        self.assert_blocked(data)
