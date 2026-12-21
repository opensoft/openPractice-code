"""Database preconditions for the isolated T026 browser fixture."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch


def load_store(api):
    spec = spec_from_file_location("t026_store", Path(__file__).with_name("t026_store.py"))
    module = module_from_spec(spec)
    with patch.dict("sys.modules", {"frappe": api, "open_practice.registry": Mock()}):
        spec.loader.exec_module(module)
    return module


class BrowserStorage(TestCase):
    def setUp(self):
        self.api = SimpleNamespace(local=SimpleNamespace(site="registry.localhost"),
                                   conf={"registry_bench_acceptance": 1}, db=Mock())
        self.store = load_store(self.api)
        self.native = [("tabRegistry Patient Role", "BASE TABLE", "InnoDB")]
        names = (self.store.NAMES - {"money"}) | {"owner_money", "inbox", "handoff", "clock", "views", "feed"}
        self.portal = [("t026_" + name, "BASE TABLE", "InnoDB") for name in sorted(names)]
        self.portal.append(("t026_money", "VIEW", None))

    def check(self, tables, *, installed=True, tls="TLSv1.3", policy=("FORCE", 1)):
        self.api.db.sql.side_effect = [(("Ssl_version", tls),), (policy,), tuple(tables)]
        self.store.check_browser_storage(installed=installed)

    def test_observer_counts_only_later_synthetic_delivery_markers(self):
        spec = spec_from_file_location("t026_browser", Path(__file__).with_name("t026_browser.py"))
        browser = module_from_spec(spec)
        with patch.dict("sys.modules", {"playwright.sync_api": Mock()}):
            spec.loader.exec_module(browser)
        for kind in ("visit", "payment"):
            reply = ("fixture", "example-" + kind)
            browser.control = Mock(side_effect=[reply, reply, {"unread": 0}])
            self.assertEqual(browser.receive(kind), reply[1])
        browser.report("console", "EXAMPLE-VISIT")
        browser.report("requests", "example%2Dpayment")
        browser.report("urls", "visit-code")
        self.assertEqual(dict(browser.observations), {
            "console": 1, "matching_console": 1, "requests": 1, "matching_requests": 1, "urls": 1,
        })

    def test_fresh_then_complete(self):
        self.check(self.native, installed=False, tls="TLSv1.2")
        self.check(self.native + self.portal)
        self.assertEqual(len(self.portal), 26)
        self.assertIn(("t026_family_bookings", "BASE TABLE", "InnoDB"), self.portal)
        self.api.db.sql_ddl.assert_not_called()

    def test_group_receipt_queries_stay_in_the_fixture(self):
        connection = self.store.Connection("practice")
        self.api.db.sql.return_value = []
        connection.execute("SELECT visits FROM family_bookings WHERE practice=?", ("practice",))
        self.api.db.sql.assert_called_once_with(
            "SELECT visits FROM t026_family_bookings WHERE practice=%s FOR UPDATE", ("practice",), as_dict=True)
        with self.assertRaises(ValueError):
            connection.execute("SELECT visits FROM family_bookings_other")

    def test_disposable_site_only(self):
        self.api.local.site = "other.localhost"
        with self.assertRaises(RuntimeError):
            self.check(self.native, installed=False)
        self.api.db.sql.assert_not_called()

    def test_transport_and_policy_required(self):
        for option in ({"tls": ""}, {"tls": "TLSv1.1"}, {"policy": ("ON", 1)}, {"policy": ("FORCE", 0)}):
            with self.subTest(option=option), self.assertRaises(RuntimeError):
                self.check(self.native, installed=False, **option)

    def test_reject_partial_setup_and_unexpected_engines(self):
        for tables in ([], self.native + self.portal, self.native + [("legacy", "BASE TABLE", "MyISAM")]):
            with self.subTest(tables=len(tables)), self.assertRaises(RuntimeError):
                self.check(tables, installed=False)
        with self.assertRaises(RuntimeError):
            self.check(self.native + self.portal + [("legacy", "BASE TABLE", "MyISAM")])

    def test_each_table_and_the_view_are_required(self):
        for index, (name, _, _) in enumerate(self.portal):
            other = self.native + self.portal[:index] + self.portal[index + 1:]
            with self.subTest(missing=name), self.assertRaises(RuntimeError):
                self.check(other)
            with self.subTest(wrong_kind=name), self.assertRaises(RuntimeError):
                wrong = ("BASE TABLE", "InnoDB") if name == "t026_money" else ("VIEW", None)
                self.check(other + [(name, *wrong)])


class BrowserEvidence(TestCase):
    def setUp(self):
        spec = spec_from_file_location("t026_browser", Path(__file__).with_name("t026_browser.py"))
        self.runner = module_from_spec(spec)
        with patch.dict("sys.modules", {"playwright": Mock(), "playwright.sync_api": Mock()}):
            spec.loader.exec_module(self.runner)

    def test_raw_encoded_and_clean_observations(self):
        for value in ("synthetic+portal+guest", "synthetic%20portal%20guest", "registry%40example.invalid",
                      "registry@example.invalid", "https://127.0.0.1:8443/"):
            self.runner.report("urls", value)
        self.assertEqual(self.runner.observations, {"urls": 5, "matching_urls": 4})

    def test_email_and_assisted_invitations_are_observed_separately_from_guest_codes(self):
        reply = ("fixture", "example-email")
        self.runner.control = Mock(side_effect=[reply, reply, {"unread": 0}, "example-assisted"])
        self.assertEqual(self.runner.receive("email"), reply[1])
        self.assertEqual(self.runner.assisted_invitation(), "example-assisted")
        self.runner.report("requests", "example%2Demail")
        self.runner.report("console", "EXAMPLE-ASSISTED")
        self.assertEqual(self.runner.observations["matching_requests"], 1)
        self.assertEqual(self.runner.observations["matching_console"], 1)
        self.assertFalse(self.runner.delivery_markers)

    def test_guest_contexts_include_previews_only_for_linked_messages(self):
        for delivered in (5, 6):
            for linked in (False, True):
                with self.subTest(delivered=delivered, linked=linked):
                    counts = {"inbox": delivered}
                    if linked:
                        counts["mailpit"] = {"messages": 3}
                    contexts = 2 * delivered if linked else delivered
                    requests = self.runner.guest_requests
                    requests.clear()
                    requests.update(contexts=contexts, screen=contexts + delivered)
                    self.assertEqual(self.runner.check_guest_requests(counts)["contexts"], contexts)
                    for key, value in (("contexts", delivered if linked else 2 * delivered),
                                       ("screen", contexts + delivered - 1), ("other", 1)):
                        invalid = requests.copy()
                        invalid[key] = value
                        with patch.object(self.runner, "guest_requests", invalid), self.assertRaises(AssertionError):
                            self.runner.check_guest_requests(counts)

    def test_registry_navigation_waits_for_flutter_before_clicking(self):
        page = Mock()
        desk = self.runner.ORIGIN + "/registry-staff"
        picker = page.get_by_role.return_value
        for url, navigate, args in (("about:blank", page.goto, (desk,)), (desk, page.reload, ())):
            page.url = url
            reply = navigate.return_value
            reply.headers = {"cache-control": "no-store"}
            reply.security_details.return_value = {"protocol": "TLS 1.3"}
            picker.reset_mock()
            self.runner.open_registry_desk(page)
            navigate.assert_called_once_with(*args, wait_until="domcontentloaded", timeout=30000)
            picker.wait_for.assert_called_once_with(state="visible", timeout=30000)
            picker.click.assert_called_once_with()
        picker.reset_mock()
        picker.wait_for.side_effect = TimeoutError("private fixture detail")
        with patch("builtins.print") as log, self.assertRaises(TimeoutError):
            self.runner.open_registry_desk(page)
        picker.click.assert_not_called()
        self.assertNotIn("private fixture detail", str(log.call_args))

    def test_desk_retry_cannot_substitute_another_occurrence(self):
        page = Mock()
        desk = page.context.new_page.return_value
        desk.url = self.runner.ORIGIN + "/registry-staff"
        desk.locator.return_value.count.return_value = 1
        snapshots = [dict(visits=0, history=0, linked=0, desk=[["09:00", "scheduled", None, k, None]])
                     for k in ("first", "replacement")]
        self.runner.control = Mock(side_effect=[{}, *snapshots])
        self.runner.start_staff_booking = Mock()
        self.runner.staff_result = Mock(side_effect=["first", "replacement"])
        with self.assertRaises(AssertionError):
            self.runner.originate(page)
        self.assertEqual(self.runner.staff_result.call_count, 2)

    def test_relay_preserves_default_and_named_contexts(self):
        import runpy
        name = "openpractice-registry-t026-fixture"
        for settings in ({}, {"DOCKER_CONTEXT": "isolated", "HOME": "/local", "DOCKER_CONFIG": "/config"}):
            with patch.dict("os.environ", dict(settings, UNRELATED="omit"), clear=True), \
                    patch("sys.argv", ["bridge", name+"-bench", name+"-browser"]), \
                    patch("subprocess.Popen", side_effect=InterruptedError) as start:
                with self.assertRaises(InterruptedError):
                    runpy.run_path(str(Path(__file__).with_name("t026_bridge.py")))
                self.assertEqual(start.call_args.kwargs["env"], settings)


class BrowserRunnerSafety(TestCase):
    def test_optimized_python_stops_before_browser_setup(self):
        for name in ("t026_browser.py", "browser_acceptance.py", "t026_bridge.py", "t026_control.py"):
            with self.subTest(name=name):
                # No site packages. Stop before argument parsing or external dependencies.
                result = subprocess.run(
                    [sys.executable, "-I", "-B", "-S", "-O", str(Path(__file__).with_name(name))],
                    capture_output=True, text=True, timeout=10, check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stderr.strip(), "Portal browser checks require Python assertions.")
