"""Feature 005. Identity and eligibility are separate from ownership."""
from types import SimpleNamespace
from unittest import TestCase

from open_practice.openchart_access import eligible, same_launch, site_origin


class ProviderAccessTest(TestCase):
    def test_membership_required_even_for_an_owner(self):
        self.assertFalse(eligible(active=True, member=False, bound=True, connected=True))
        self.assertTrue(eligible(active=True, member=True, bound=True, connected=True))

    def test_all_prerequisites_required(self):
        for key in ("active", "member", "bound", "connected"):
            state = dict(active=True, member=True, bound=True, connected=True)
            state[key] = False
            self.assertFalse(eligible(**state))

    def test_changed_subject_expired_or_another_practice(self):
        intent = {"identity": "a", "pair": "p"}
        self.assertTrue(same_launch(intent, "a", "p"))
        self.assertFalse(same_launch(intent, "b", "p"))
        self.assertFalse(same_launch(intent, "a", "q"))
        self.assertFalse(same_launch(None, "a", "p"))

    def test_destination_matches_saved_allocation(self):
        row = SimpleNamespace(request_ref="1" * 64, hostname="oc-" + "1" * 24 + ".localhost")
        self.assertEqual(site_origin(row), "http://" + row.hostname + ":18245")
        row.hostname = "oc-" + "2" * 24 + ".localhost"
        with self.assertRaises(ValueError):
            site_origin(row)
