"""Database preconditions for the isolated T026 browser fixture."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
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

    def test_fresh_then_complete(self):
        self.check(self.native, installed=False, tls="TLSv1.2")
        self.check(self.native + self.portal)
        self.assertEqual(len(self.portal), 25)
        self.api.db.sql_ddl.assert_not_called()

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
