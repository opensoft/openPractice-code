"""Synthetic site binding, current staff authority and EB-15 disclosure."""

import sqlite3
from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from open_practice.ehr_history import fingerprint
from open_practice.registry.context import RegistryAccessDenied
from open_practice.registry.exception_counts import OPERATE, period_count

with patch.dict("sys.modules", {
    "frappe": SimpleNamespace(whitelist=lambda **kw: lambda fn: fn),
    "frappe.sessions": SimpleNamespace(get_csrf_token=lambda: "csrf"),
}):
    frappe_context = import_module("open_practice.registry.frappe_context")
    page = import_module("open_practice.www.integration_exceptions")


class SiteOperatorTests(TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE `tabRegistry Roster Binding` (name, user, practice, active, party_id, actor_kind);
            CREATE TABLE `tabRegistry Staff Grant` (name, roster_binding, capability, active, role, office);
            CREATE TABLE ehr_reason_counts (tenant, day, total, private_extra);
        """)
        self.grant("first")
        self.grant("second", active=0)
        self.grant("other", practice="other")
        self.db.executemany("INSERT INTO ehr_reason_counts VALUES (?,?,?, 'private')", [
            (fingerprint("tenant"), "2026-12-11", 1), (fingerprint("other"), "2026-12-12", 6),
            (fingerprint("tenant"), "2026-12-10", 3),
        ])
        self.expected = [{"period": "2026-12-11", "total": 1}, {"period": "2026-12-10", "total": 3}]
        self.reads = 0
        self.after_read = lambda: None
        self.cfg = dict(role="practice", practice="issuer", chart="chart", tenant="tenant",
                        local_site="here", peer_site="there", integration_user="service", operators={"staff": "signer"},
                        exception_scope=dict(practice="issuer", tenant="tenant", registry_practice="registry"))
        self.request = SimpleNamespace(method="POST", headers={"X-Frappe-CSRF-Token": "csrf"}, cookies={"sid": "sid"})
        self.session = SimpleNamespace(user="first", sid="sid", data=SimpleNamespace(csrf_token="csrf"))
        self.site = SimpleNamespace(
            local=SimpleNamespace(site="here", request=self.request), session=self.session,
            flags=SimpleNamespace(), conf={"ehr_exchange": self.cfg}, PermissionError=PermissionError,
            DoesNotExistError=LookupError, db=SimpleNamespace(
                sql=self.sql, get_values=self.values, get_value=self.active,
            ),
        )
        self.enterContext(patch.dict("sys.modules", frappe=self.site))
        for module in (frappe_context, page):
            self.enterContext(patch.object(module, "frappe", self.site))

    def grant(self, user, practice="registry", active=1, kind="human", office=None):
        self.db.execute("INSERT INTO `tabRegistry Roster Binding` VALUES (?,?,?,1,?,?)",
                        (user, user, practice, "party-" + user, kind))
        self.db.execute("INSERT INTO `tabRegistry Staff Grant` VALUES (?,?,?,?, 'operator',?)",
                        (user, user, OPERATE, active, office))

    def active(self, table, key, column, *, for_update):
        self.assertEqual((table, column, for_update), ("Registry Practice", "active", True))
        return int(key in {"registry", "other"})

    def values(self, table, filters, columns, *, for_update, **options):
        self.assertTrue(for_update)
        self.assertIn(table, ("Registry Roster Binding", "Registry Staff Grant"))
        condition = " AND ".join(f"{field}=?" for field in filters)
        rows = self.db.execute(f"SELECT {','.join(columns)} FROM `tab{table}` WHERE {condition}", tuple(filters.values()))
        return [dict(zip(columns, row)) for row in rows]

    def sql(self, query, args):
        if "ehr_reason_counts" in query:
            self.reads += 1
            rows = self.db.execute(query.replace("%s", "?"), args).fetchall()
            self.after_read()
            return rows
        self.assertTrue(query.endswith("LIMIT 2 FOR UPDATE"))
        return self.db.execute(query.removesuffix(" FOR UPDATE").replace("%s", "?"), args).fetchall()

    def denied(self, user):
        self.session.user = user
        before = self.reads
        with self.assertRaisesRegex(PermissionError, r"^Registry access denied\.$"):
            page.read_counts()
        self.assertEqual(self.reads, before)
        self.assertTrue(self.site.flags.clinical_change_read)

    def test_reassign_and_revoke(self):
        self.assertEqual(page.read_counts(), self.expected)
        self.assertTrue(self.site.flags.clinical_change_read)
        self.db.execute("UPDATE `tabRegistry Staff Grant` SET active=1 WHERE name='second'")
        self.denied("first")
        self.denied("second")
        self.db.execute("UPDATE `tabRegistry Staff Grant` SET active=0 WHERE name='first'")
        self.denied("first")
        self.session.user = "second"
        self.assertEqual(page.read_counts(), self.expected)
        self.db.execute("UPDATE `tabRegistry Roster Binding` SET active=0 WHERE name='second'")
        self.denied("second")

    def test_ordinary_staff_signer_service_office_and_other_practice(self):
        self.grant("office", office="branch")
        for user in ("Guest", "Administrator", "staff", "office", "other", "second"):
            self.denied(user)
        self.assertEqual(self.reads, 0)
        self.db.execute("UPDATE `tabRegistry Staff Grant` SET active=0")
        self.grant("service")
        self.denied("service")
        self.db.execute("UPDATE `tabRegistry Staff Grant` SET active=0")
        self.grant("robot", kind="integration")
        self.denied("robot")

    def test_no_binding_or_mismatched_pair(self):
        original = self.cfg.pop("exception_scope")
        self.denied("first")
        for key in ("practice", "tenant", "registry_practice"):
            self.cfg["exception_scope"] = {**original, key: "other"}
            self.denied("first")

    def test_only_cookie_post_and_no_client_target(self):
        with self.assertRaises(TypeError):
            page.read_counts(tenant="other")
        for args in (dict(method="GET"), dict(headers={}), dict(cookies={}),
                     dict(headers={**self.request.headers, "Authorization": "token"})):
            with patch.multiple(self.request, **args):
                self.denied("first")

    def test_change_before_disclosure(self):
        self.after_read = lambda: self.db.execute("UPDATE `tabRegistry Staff Grant` SET active=1")
        with self.assertRaises(PermissionError):
            page.read_counts()
        self.assertEqual(self.reads, 1)

    def test_malformed_storage_never_returned(self):
        for day, count in (("secret", 1), ("20261212", 1), ("2026-02-30", 1), (None, 1),
                           ("2026-12-11", True), ("2026-12-11", 0), ("2026-12-11", "private")):
            with self.assertRaises(RegistryAccessDenied):
                period_count(day, count)
        self.db.execute("UPDATE ehr_reason_counts SET day='private'")
        with self.assertRaisesRegex(PermissionError, r"^Registry access denied\.$"):
            page.read_counts()

    def test_no_counts_inside_html_context(self):
        context = SimpleNamespace()
        page.get_context(context)
        self.assertEqual(vars(context), {"csrf_token": "csrf"})
        self.assertEqual(self.reads, 0)
        for user in ("service", "other", "staff", "second", "Administrator", "Guest"):
            self.session.user = user
            with self.assertRaises(LookupError):
                page.get_context(context)
        self.assertEqual(self.reads, 0)
