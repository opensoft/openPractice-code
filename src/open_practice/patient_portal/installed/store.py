"""Practice-local records in the registry transaction. Never store a browser cookie."""

import json
import time
from hashlib import sha256

import frappe


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def site():
    # Production activation requires a separately approved identity and data host.
    practice = frappe.conf.get("open_practice_flutter_portal")
    if (
        frappe.local.site != "registry.localhost"
        or frappe.conf.get("registry_bench_acceptance") != 1
        or not isinstance(practice, str)
        or not practice
        or practice != frappe.conf.get("open_practice_portal_schedule")
    ):
        raise frappe.DoesNotExistError
    return practice


def provision():
    """Local site operator only. Never run DDL from a request transaction."""
    site()
    if getattr(frappe.local, "request", None):
        raise frappe.PermissionError
    frappe.db.sql("""
        CREATE TABLE IF NOT EXISTS openpractice_portal_records (
            practice varchar(140) NOT NULL, kind varchar(32) NOT NULL, ref char(64) NOT NULL,
            value longtext NOT NULL, PRIMARY KEY(practice,kind,ref)
        ) ENGINE=InnoDB
    """)


def load_durations(db, practice, grouped):
    """Read one locked batch of synthetic durations, even after portal deactivation."""
    refs = {fingerprint(row.name): row for row in grouped}
    lengths = db.sql(
        """SELECT ref, value FROM openpractice_portal_records
        WHERE practice=%s AND kind='duration' AND ref IN %s FOR UPDATE""",
        (practice, tuple(refs)),
    )
    if len(lengths) != len(refs):
        return False
    for ref, value in lengths:
        minutes = json.loads(value)
        if type(minutes) is not int or not 15 <= minutes <= 60:
            return False
        refs[ref]["portal_minutes"] = minutes
    return True


def reserve_shift(v, site, day, window):
    """The reviewed shift includes travel, setup, visits and return to base."""
    key = [window["provider"], day]
    start = window["start"]
    end = start + window["minutes"]
    blocks = v.db.get("round_shifts", key, [])
    if not 0 <= start < end <= 1440 or any(start < row["end"] and end > row["start"] for row in blocks):
        raise frappe.PermissionError
    blocks.append({"site": site, "start": start, "end": end})
    v.db.put("round_shifts", key, blocks)
    if v.db.get("round_shifts", key) != blocks:
        raise frappe.PermissionError


def shift_blocks(practice, provider, days, snapshot):
    """Read each locked provider calendar once per search, even with the UI switched off."""
    key = ("round_shifts", practice, provider, *days)
    if snapshot is not None and key in snapshot:
        return snapshot[key]
    blocks = []
    refs = {fingerprint([provider, day]): day for day in days}
    records = frappe.db.sql(
        """SELECT ref, value FROM openpractice_portal_records
        WHERE practice=%s AND kind='round_shifts' AND ref IN %s FOR UPDATE""",
        (practice, tuple(refs)),
    )
    for ref, value in records:
        for row in json.loads(value):
            if not 0 <= row["start"] < row["end"] <= 1440:
                raise frappe.PermissionError
            blocks.append((refs[ref], row["start"], row["end"]))
    if snapshot is not None:
        snapshot[key] = blocks
    return blocks


class Store:
    def __init__(self):
        self.practice = site()
        # Registry, Session Desk and the portal take this same lock before any scoped read.
        if not frappe.db.get_value(
            "Registry Practice", {"name": self.practice, "active": 1}, "name", for_update=True
        ):
            raise frappe.PermissionError
        self.now = int(time.time())

    def get(self, kind, key, default=None):
        rows = frappe.db.sql(
            """SELECT value FROM openpractice_portal_records
            WHERE practice=%s AND kind=%s AND ref=%s FOR UPDATE""",
            (self.practice, kind, fingerprint(key)),
        )
        return json.loads(rows[0][0]) if rows else default

    def put(self, kind, key, data):
        frappe.db.sql(
            """INSERT INTO openpractice_portal_records(practice,kind,ref,value)
                      VALUES (%s,%s,%s,%s) ON DUPLICATE KEY UPDATE value=VALUES(value)""",
            (self.practice, kind, fingerprint(key), json.dumps(data, sort_keys=True)),
        )

    def log(self, what, key, outcome):
        seq = self.get("counter", "audit", 0) + 1
        self.put(
            "event",
            seq,
            dict(
                who=frappe.session.user,
                at=self.now,
                operation=what,
                request=fingerprint(key),
                outcome=outcome,
            ),
        )
        self.put("counter", "audit", seq)

    def revise(self):
        self.put("counter", "calendar", self.get("counter", "calendar", 0) + 1)
