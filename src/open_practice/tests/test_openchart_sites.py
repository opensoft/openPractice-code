"""Feature 004 • pure reservation contract for the QA worker and dashboard."""

from types import SimpleNamespace
from unittest import TestCase

from open_practice.openchart_reservation import destination, public_state, reference, resolve_route


class AllocationTest(TestCase):
    def setUp(self):
        self.a = SimpleNamespace(name="a", request_id="A" * 32)
        self.b = SimpleNamespace(name="b", request_id="B" * 32)

    def test_stable_opaque_destinations(self):
        site, database = destination(reference(self.a))
        self.assertRegex(site, r"^oc-[a-f0-9]{24}\.localhost$")
        self.assertRegex(database, r"^oc_[a-f0-9]{24}$")
        self.assertEqual((site, database), destination(reference(self.a)))
        self.assertNotEqual(site, destination(reference(self.b))[0])
        self.assertNotEqual(database, destination(reference(self.b))[1])

    def test_invalid_reference_cannot_select_a_site(self):
        with self.assertRaises(ValueError):
            destination("other.localhost")

    def test_only_matching_confirmed_pair_is_ready(self):
        for state in ["queued", "provisioning", "failed"]:
            self.assertEqual(public_state(state), {"state": state, "connected": False})
        self.assertEqual(public_state("connected"), {"state": "connected", "connected": True})
        with self.assertRaises(ValueError):
            public_state("other")

    def test_another_peer_cannot_be_substituted(self):
        ref = reference(self.a)
        host = destination(ref)[0]
        row = SimpleNamespace(request_ref=ref, hostname=host, pair="one", operator="bill-A",
                              integration_user="service-A", state="connected")
        cfg = dict(peer_site=host, integration_user="service-A", operators={"bill-A": "qa"})
        self.assertIs(resolve_route(row, cfg, "one", "bill-A"), cfg)
        for changed, pair, actor in [(dict(cfg, peer_site=destination(reference(self.b))[0]), "one", "bill-A"),
                                     (cfg, "two", "bill-A"), (cfg, "one", "bill-B")]:
            with self.assertRaises(ValueError):
                resolve_route(row, changed, pair, actor)
        row.state = "provisioning"
        with self.assertRaises(ValueError):
            resolve_route(row, cfg, "one", "bill-A")
