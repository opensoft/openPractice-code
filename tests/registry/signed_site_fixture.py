"""Run the signed-review controllers against prefixed SQL tables in a disposable database."""

from contextlib import closing
from importlib import import_module
import re
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

from open_practice.ehr_store import _TABLES
from open_practice.registry.clinical_changes import REVIEW


class SiteReview:
    def __init__(self, h, peer, source):
        self.h = h
        site = h.site
        site.local.site = "practice.localhost"
        self.user = site.session.user
        self.route = dict(practice_id="practice", office_id="office", roster_id="assigned")
        self.link = dict(encounters=[h.case.chart_encounter_ref], patient=peer.chart_patient,
                         subscriber=peer.subscriber, claim_review=self.route, billing_access="active")
        self.cfg = dict(tenant=peer.tenant, practice=peer.practice, chart=peer.chart,
                        local_site=site.local.site, peer_site="chart.localhost", role="practice",
                        integration_user="service", operators={self.user: "signer"}, operator_role="OpenPractice Test Biller",
                        links={peer.link: self.link}, transport_key=peer.key.hex())
        site.conf["ehr_exchange"] = self.cfg
        site.session.sid = "local"
        site.session.data = SimpleNamespace(csrf_token="synthetic")
        site.local.request = SimpleNamespace(method="POST", cookies={"sid": "local"},
                                             headers={"X-Frappe-CSRF-Token": "synthetic"})
        self.conn = h.enterContext(closing(sqlite3.connect(":memory:")))
        self.conn.execute("CREATE TABLE ehr_revoked(pair,uid)")
        with closing(sqlite3.connect(source)) as old:
            for table, definition in _TABLES.items():
                fields = re.sub(r",\s*KEY\([^)]+\)", "", definition)
                fields = fields.replace("AS (IF(retired=0,1,NULL)) PERSISTENT",
                                        "AS (CASE WHEN retired=0 THEN 1 END) STORED")
                self.conn.execute(f"CREATE TABLE ehr_{table} ({fields})")
                names = ",".join(row[1] for row in old.execute(f"PRAGMA table_info({table})"))
                if not names:
                    continue
                for row in old.execute(f"SELECT {names} FROM {table}"):
                    params = ",".join("?" for _ in row)
                    self.conn.execute(f"INSERT INTO ehr_{table} ({names}) VALUES ({params})", row)
        self.conn.commit()
        self.grants = {"patient.read", REVIEW}
        self.kind = "human"
        self.gate = Mock()
        self.gate.version.return_value = peer.version
        h.enterContext(patch.dict(sys.modules))
        for name in ("exchange_review", "ehr_site", "registry.frappe_context"):
            sys.modules.pop("open_practice." + name, None)
        api = import_module("open_practice.exchange_review")
        auth = import_module("open_practice.registry.frappe_context")
        h.enterContext(patch.object(api, "locked", return_value=self.gate))
        db = SimpleNamespace(get_value=lambda doc, key, *a, **kw: 1 if key == "practice" or (
            isinstance(key, dict) and key.get("name") == "office" and key.get("practice") == "practice") else None,
                             get_values=self.grant_rows)
        h.enterContext(patch.object(auth, "frappe", SimpleNamespace(**{**vars(site), "db": db, "get_all": self.grant_rows})))
        h.enterContext(patch.object(site.db, "sql", side_effect=self.sql))
        h.enterContext(patch.object(site.db, "savepoint", side_effect=lambda name: self.conn.execute("SAVEPOINT " + name)))
        h.enterContext(patch.object(site.db, "rollback", side_effect=self.rollback))

    def grant_rows(self, table, filters, fields, **options):
        if table == "Registry Roster Binding":
            if filters["user"] == self.user and filters["practice"] == "practice":
                return [dict(name="assigned", party_id="party", actor_kind=self.kind)]
            return []
        if table == "Registry Staff Grant" and filters["capability"] in self.grants:
            return [dict(role="biller", office="office")]
        return []

    def rollback(self, save_point):
        self.conn.execute("ROLLBACK TO " + save_point)

    def sql(self, query, args=()):
        cursor = self.conn.execute(query.replace(" FOR UPDATE", "").replace("%s", "?"), args)
        self.h.site.db._cursor = cursor
        return cursor.fetchall()

    def review(self, **args):
        return self.h.cases.review_clinical_change(self.h.case.name, **args)

    def queue(self):
        return self.h.batches.claim_follow_ups(self.h.batch.name)

    def saved(self):
        return self.conn.execute("SELECT * FROM ehr_correction_requests").fetchall()
