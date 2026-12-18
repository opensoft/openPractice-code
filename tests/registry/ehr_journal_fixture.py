"""SQLite-backed site journal for local registry and staff browser tests."""

from contextlib import closing, contextmanager
import os
from secrets import token_bytes
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import patch

from open_practice.ehr_store import _EXTRA
from open_practice.registry.ehr_link import DIGEST
from open_practice.registry.ehr_link_store import SiteLinkJournal
from ehr_link_fixture import LinkTrial


class Cursor(sqlite3.Cursor):
    def execute(self, sql, values=()):
        if sql.startswith("SET TRANSACTION"):
            return self
        sql = sql.replace("START TRANSACTION", "BEGIN IMMEDIATE").replace(" FOR UPDATE", "")
        sql = sql.replace("ON DUPLICATE KEY UPDATE pair=pair", "ON CONFLICT(pair) DO NOTHING")
        return super().execute(sql.replace("%s", "?"), values)


class Database(sqlite3.Connection):
    def cursor(self):
        return super().cursor(Cursor)


@contextmanager
def journal_site(folder):
    trial = LinkTrial(folder, os.environ["RATIFIED_PATIENT_LINK_SCHEMA"])
    trial.close()
    path = folder / "practice.sqlite"
    with closing(sqlite3.connect(path)) as db:
        for name in ("patient_link_guard", "patient_link", "patient_link_hold", "patient_link_outbox",
                     "patient_update_receipt", "patient_review_receipt", "patient_correction", "control", "revoked"):
            ddl = _EXTRA[name].replace("BIGINT AUTO_INCREMENT", "INTEGER").replace(",\n        KEY(pair,patient_key,seq)", "")
            ddl = ddl.replace(",\n        KEY(link_id,state), KEY(route_key,state,raised,due)", "")
            db.execute(f"CREATE TABLE ehr_{name} ({ddl})")
        route = trial.chart.route
        key = token_bytes(32)
        cfg = dict(role="practice", tenant="synthetic", local_site="practice.example", peer_site="chart.example",
                   practice=route.practice_issuer, chart=route.ehr_issuer, patient_link_pin=DIGEST,
                   operators={}, integration_user="integration", link_key=token_bytes(32).hex(),
                   transport_key=token_bytes(32).hex())
        site = SimpleNamespace(conf={"ehr_exchange": cfg, "registry_ehr_journal_key": key.hex()},
                               local=SimpleNamespace(site=cfg["local_site"]),
                               db=SimpleNamespace(get_connection=lambda: Database(path)))
        with patch.dict(sys.modules, frappe=site):
            trial.links = SiteLinkJournal(route, key=key)
            yield trial, db, key, site
