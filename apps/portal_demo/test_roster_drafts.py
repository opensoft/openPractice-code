import json
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.workflows import Held
from portal_model import FlutterPortal
from practice import Practice
from rounds import Planner, RosterForm, demand, signature


def roster(practice, site="N1"):
    ui = FlutterPortal(practice)
    ui.sign_in("maya")
    ui.facility(site)
    return ui


def display(ui):
    data = json.loads(ui.render())
    section = data["sections"][0]
    return ({a["label"]: a["key"] for a in section["actions"]},
            {item["ref"] for item in section["choices"] if item["checked"]})


class DraftTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = tmp.name
        self.site = Practice(tmp.name)
        self.day = roster(self.site)

    def test_handoff_after_restart_and_weekly_revision(self):
        actions, checked = display(self.day)
        self.assertFalse(checked)
        self.day.act(actions["Save draft"], ["N1-2", "N1-4"])
        self.assertNotIn("N1-2", demand(self.site))
        restored = Practice(self.path)
        planner = Planner(restored, restored.login("maya"))
        before = signature(planner.snapshot())
        planner.compare(before)
        self.assertEqual(len(planner.snapshot().visits), 4)
        self.assertFalse(display(roster(restored, "N2"))[1])
        evening = roster(restored)
        actions, checked = display(evening)
        self.assertEqual(checked, {"N1-2", "N1-4"})
        evening.act(actions["Submit saved draft"], sorted(checked))
        self.assertFalse(display(evening)[1])
        self.assertEqual(len(planner.snapshot().visits), 6)
        self.assertEqual(sum(v.minutes for v in planner.snapshot().visits), 90)
        with self.assertRaises(Held):
            planner.compare(before, "approve")
        reopened = Practice(self.path)
        self.assertEqual(demand(reopened), demand(restored))

    def test_stale_direct_request_and_edited_submission_do_not_replace_shared_selection(self):
        other = roster(self.site)
        old, _ = display(other)
        actions, _ = display(self.day)
        self.day.act(actions["Save draft"], ["N1-2"])
        other.act(old["Add to rounds"], ["N1-3"])
        self.assertIn("latest selection", other.message)
        actions, checked = display(other)
        self.assertEqual(checked, {"N1-2"})
        other.act(actions["Submit saved draft"], ["N1-3"])
        self.assertIn("Save the changed", other.message)
        self.assertEqual(len(demand(self.site)), 4)
        clear, checked = display(other)
        self.assertEqual(checked, {"N1-2"})
        other.act(clear["Save draft"], [])
        self.assertFalse(display(self.day)[1])

    def test_invalid_refs_and_logged_out_session(self):
        form = RosterForm(self.site, self.day.session, "N1")
        for refs in (["S1-2"], ["N1-1"], ["N1-3", "N1-3"]):
            with self.assertRaises(Held):
                form.apply(self.day, refs, save=True)
        self.day.sign_out()
        with self.assertRaises(PermissionError):
            form.apply(self.day, ["N1-2"], save=True)
        self.assertFalse(display(roster(self.site))[1])
