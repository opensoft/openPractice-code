"""Disposable MariaDB fixture for T026 portal and guest commands.

Only the fixed projections below are seeded. Changes in the test go through
registry owners, not edits to patient, appointment or responsibility projections.
This module installs no site patch, route, scheduler or external transport.
"""

import re
from collections import namedtuple

import frappe

from open_practice.registry import audit

TABLES = """
CREATE TABLE t026_practices(id VARCHAR(150) PRIMARY KEY, enabled BIGINT, account VARCHAR(150) UNIQUE);
CREATE TABLE t026_people(id VARCHAR(150) PRIMARY KEY, practice VARCHAR(150), office VARCHAR(150), display VARCHAR(150),
 active BIGINT, email TEXT, sms VARCHAR(150), email_revision BIGINT, sms_revision BIGINT);
CREATE TABLE t026_grants(actor VARCHAR(150), practice VARCHAR(150), office VARCHAR(150), capability VARCHAR(150),
 PRIMARY KEY(actor,practice,office,capability));
CREATE TABLE t026_invites(id VARCHAR(150) PRIMARY KEY, patient VARCHAR(150), actor VARCHAR(150), destination TEXT,
 version BIGINT, expires BIGINT, state VARCHAR(150), secret VARCHAR(150) UNIQUE, assisted BIGINT, rowid BIGINT UNIQUE AUTO_INCREMENT INVISIBLE,
 INDEX invites_patient (patient,rowid));
CREATE TABLE t026_pending(ticket VARCHAR(150) PRIMARY KEY, invite VARCHAR(150), subject VARCHAR(150), expires BIGINT);
CREATE TABLE t026_access(subject VARCHAR(150) PRIMARY KEY, patient VARCHAR(150) UNIQUE, epoch VARCHAR(150) UNIQUE);
CREATE TABLE t026_clinicians(practice VARCHAR(150), clinician VARCHAR(150), enabled BIGINT, human BIGINT,
 designated BIGINT, PRIMARY KEY(practice,clinician));
CREATE TABLE t026_commands(patient VARCHAR(150), nonce VARCHAR(150), action TEXT, outcome VARCHAR(150),
 visit VARCHAR(150), PRIMARY KEY(patient,nonce));
CREATE TABLE t026_family_bookings(practice VARCHAR(150) NOT NULL, actor VARCHAR(64) NOT NULL,
 request VARCHAR(64) NOT NULL, intent VARCHAR(64) NOT NULL, group_id VARCHAR(150) NOT NULL UNIQUE,
 visits TEXT NOT NULL, PRIMARY KEY(practice,actor,request));
CREATE TABLE t026_history(visit VARCHAR(150), prior_slot VARCHAR(150), next_slot VARCHAR(150), at BIGINT);
CREATE TABLE t026_cancellations(visit VARCHAR(150) PRIMARY KEY, actor VARCHAR(150), at BIGINT,
 reason VARCHAR(150), disposition VARCHAR(150));
CREATE TABLE t026_slots(id VARCHAR(150) PRIMARY KEY, practice VARCHAR(150), office VARCHAR(150), clinician VARCHAR(150),
 location VARCHAR(150), starts BIGINT, ends BIGINT, zone VARCHAR(150), enabled BIGINT, review BIGINT,
 cutoff BIGINT, instructions TEXT, revision BIGINT NOT NULL);
CREATE TABLE t026_visits(id VARCHAR(150) PRIMARY KEY, patient VARCHAR(150), slot VARCHAR(150), state VARCHAR(150),
 version BIGINT NOT NULL, uid VARCHAR(150) UNIQUE, eligible BIGINT,
 appointment VARCHAR(140) UNIQUE INVISIBLE);
CREATE TABLE t026_money(id VARCHAR(150) PRIMARY KEY, patient VARCHAR(150), amount BIGINT, explanation TEXT,
 version BIGINT NOT NULL, readable BIGINT, eligible BIGINT, guest BIGINT);
CREATE TABLE t026_documents(id VARCHAR(150) PRIMARY KEY, bill VARCHAR(150), version BIGINT,
 kind VARCHAR(150), body TEXT, issued BIGINT, current BIGINT, single_patient BIGINT);
CREATE TABLE t026_checkout(id VARCHAR(150) PRIMARY KEY, bill VARCHAR(150), version BIGINT, amount BIGINT,
 account VARCHAR(150), held_event VARCHAR(150) UNIQUE, held_at BIGINT, UNIQUE(bill,version));
CREATE TABLE t026_paid(checkout VARCHAR(150) PRIMARY KEY, event VARCHAR(150) UNIQUE, receipt VARCHAR(150) UNIQUE, at BIGINT);
CREATE TABLE t026_links(secret VARCHAR(150) PRIMARY KEY, id VARCHAR(150) UNIQUE, patient VARCHAR(150), purpose VARCHAR(150),
 target VARCHAR(150), version VARCHAR(150), destination TEXT, expires BIGINT, revoked BIGINT);
CREATE TABLE t026_acknowledgments(visit VARCHAR(150), version VARCHAR(150), actor VARCHAR(150), at BIGINT, PRIMARY KEY(visit,version));
CREATE TABLE t026_audit(at BIGINT, actor VARCHAR(150), patient VARCHAR(150), action VARCHAR(150), outcome VARCHAR(150));
"""
NAMES = frozenset(re.findall(r"CREATE TABLE t026_(\w+)", TABLES))


def check_site():
    if frappe.local.site != "registry.localhost" or frappe.conf.get("registry_bench_acceptance") != 1:
        raise RuntimeError("Requires the disposable registry acceptance site.")


def check_browser_storage(*, installed):
    """Check the disposable site's session and schema without privileged metadata."""
    check_site()
    transport = frappe.db.sql("SHOW SESSION STATUS LIKE 'Ssl_version'")
    if len(transport) != 1 or transport[0][1] not in ("TLSv1.2", "TLSv1.3"):
        raise RuntimeError("T026 requires a TLS 1.2 or 1.3 database session")
    policy = frappe.db.sql("SELECT @@GLOBAL.innodb_encrypt_tables, @@GLOBAL.require_secure_transport")
    if len(policy) != 1 or tuple(policy[0]) != ("FORCE", 1):
        raise RuntimeError("T026 requires forced InnoDB encryption and secure transport")
    tables = frappe.db.sql(
        "SELECT TABLE_NAME, TABLE_TYPE, ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()"
    )
    engines = {engine for _, kind, engine in tables if kind == "BASE TABLE"}
    if engines != {"InnoDB"}:
        raise RuntimeError("Complete the registry storage setup before T026")
    expected = {}
    if installed:
        # The billing feed replaces money with a view over the owner's table.
        names = (NAMES - {"money"}) | {"owner_money", "feed", "inbox", "handoff", "clock", "views"}
        expected = {"t026_" + name: ("BASE TABLE", "InnoDB") for name in names}
        expected["t026_money"] = ("VIEW", None)
    actual = {name: (kind, engine) for name, kind, engine in tables if name.startswith("t026_")}
    if actual != expected:
        raise RuntimeError("Unexpected T026 browser fixture inventory")


def install():
    check_site()
    for sql in TABLES.strip().rstrip(";").split(";"):
        frappe.db.sql_ddl(sql.strip() + " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin")
    frappe.db.sql_ddl("""
        CREATE TRIGGER t026_audit_stopped AFTER UPDATE ON t026_invites FOR EACH ROW
        BEGIN
          IF NEW.state='stopped' AND OLD.state!='stopped' THEN
            INSERT INTO t026_audit VALUES (UNIX_TIMESTAMP(),NEW.actor,NEW.patient,
              CASE NEW.assisted WHEN 1 THEN 'assisted' ELSE 'email' END,'stopped');
          END IF;
        END""")
    frappe.db.sql_ddl("""
        CREATE TRIGGER t026_revise_offer BEFORE UPDATE ON t026_slots FOR EACH ROW
        BEGIN
          DECLARE booking_changed BOOLEAN;
          SET booking_changed = NOT (NEW.starts <=> OLD.starts AND NEW.ends <=> OLD.ends
                  AND NEW.location <=> OLD.location AND NEW.clinician <=> OLD.clinician
                  AND NEW.zone <=> OLD.zone);
          IF booking_changed OR NOT (NEW.instructions <=> OLD.instructions) THEN
            SET NEW.revision = GREATEST(NEW.revision, OLD.revision + 1);
          ELSEIF NEW.revision < OLD.revision THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='Stale instruction version';
          END IF;
          IF booking_changed THEN
            UPDATE t026_visits SET version=version+1
              WHERE slot=NEW.id AND state IN ('confirmed','pending');
          END IF;
        END""")
    # Match the local billing owner even when a change and its reversal
    # happen between requests. Posting the matching payment clears the
    # amount within the same revision so its receipt remains accessible.
    frappe.db.sql_ddl("""
        CREATE TRIGGER t026_revise_money BEFORE UPDATE ON t026_money FOR EACH ROW
        BEGIN
          IF NEW.version IS NULL OR NEW.version < OLD.version THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='Stale financial version';
          END IF;
          IF NEW.version=OLD.version AND (
              NOT (NEW.patient <=> OLD.patient AND NEW.readable <=> OLD.readable
                   AND NEW.eligible <=> OLD.eligible AND NEW.guest <=> OLD.guest
                   AND NEW.explanation <=> OLD.explanation)
              OR (NOT (NEW.amount <=> OLD.amount) AND NOT (NEW.amount <=> 0 AND EXISTS (
                  SELECT 1 FROM t026_checkout c JOIN t026_paid p ON c.id=p.checkout
                    WHERE c.bill=NEW.id AND c.version=NEW.version)))) THEN
            SET NEW.version=OLD.version+1;
          END IF;
          IF NEW.version<>OLD.version THEN
            UPDATE t026_links SET revoked=1 WHERE purpose='payment' AND target=OLD.id;
          END IF;
        END""")
    # Desk progression changes state itself. Only supersede a request that
    # would otherwise stay pending after its booking or eligibility changed.
    frappe.db.sql_ddl("""
        CREATE TRIGGER t026_obsolete_request BEFORE UPDATE ON t026_visits FOR EACH ROW
        BEGIN
          IF NEW.version < OLD.version THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='Stale visit version';
          END IF;
          IF NOT (NEW.eligible <=> OLD.eligible AND NEW.version <=> OLD.version
                  AND NEW.patient <=> OLD.patient AND NEW.slot <=> OLD.slot AND NEW.state <=> OLD.state) THEN
            UPDATE t026_links SET revoked=1 WHERE purpose='visit' AND target=NEW.id;
          END IF;
          IF OLD.state='pending' AND NEW.state='pending'
             AND (NEW.eligible=0 OR NEW.version!=OLD.version) THEN
            SET NEW.state='confirmed';
            SET NEW.version=GREATEST(NEW.version, OLD.version + 1);
            UPDATE t026_commands SET outcome='superseded'
              WHERE patient=NEW.patient AND visit=NEW.id AND outcome='pending';
            INSERT INTO t026_audit VALUES (UNIX_TIMESTAMP(),'schedule',NEW.patient,'cancel','superseded');
          END IF;
        END""")
    # Match the local portal owner. Re-granting a capability must not make
    # an old confirmation dispatchable again, even without an intervening read.
    frappe.db.sql_ddl("""
        CREATE TRIGGER t026_stop_withdrawn_grant AFTER DELETE ON t026_grants FOR EACH ROW
        BEGIN
          IF OLD.capability IN ('invite','assist') THEN
            UPDATE t026_invites SET state='stopped'
              WHERE actor=OLD.actor AND state IN ('preview','confirmed')
              AND (OLD.capability='invite' OR assisted=1)
              AND patient IN (SELECT id FROM t026_people
                              WHERE practice=OLD.practice AND office=OLD.office);
          END IF;
        END""")
    engines = frappe.db.sql(
        "SELECT table_name,engine FROM information_schema.tables WHERE table_schema=DATABASE()"
    )
    assert {name: engine for name, engine in engines if name.startswith("t026_")} == {
        "t026_" + name: "InnoDB" for name in NAMES
    }


class Row(dict):
    """Match the indexed and named columns used by the SQLite profile."""

    def __getitem__(self, column):
        if isinstance(column, int):
            return tuple(self.values())[column]
        return super().__getitem__(column)


class Result(namedtuple("Result", "rows rowcount")):
    def __iter__(self):
        return iter(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


def table(match):
    verb, name = match.groups()
    if name not in NAMES:
        raise ValueError("Outside the installed fixture")
    return f"{verb} t026_{name}"


class Connection:
    """Run Portal's bound statements on the registry connection for one practice."""

    def __init__(self, practice):
        check_site()
        self.practice = practice

    def create_function(self, name, arity, fn):
        # The installed invitation audit trigger uses the database clock.
        assert (name, arity) == ("portal_now", 0)

    def lock(self):
        check_site()
        # Serialize against native owner writers before reading projections.
        row = frappe.db.get_value("Registry Practice", {"name": self.practice, "active": 1},
                                  "name", for_update=True)
        if row != self.practice:
            raise RuntimeError("Fixture practice unavailable")

    def execute(self, statement, args=()):
        check_site()
        if statement == "BEGIN IMMEDIATE":
            return self.lock()
        if statement in ("SAVEPOINT portal_request", "ROLLBACK TO portal_request"):
            frappe.db.sql(statement)
            return
        if statement == "INSERT OR IGNORE INTO acknowledgments VALUES(?,?,?,?)":
            # The practice is locked. Ignore only the expected duplicate.
            if self.execute("SELECT 1 FROM acknowledgments WHERE visit=? AND version=?", args[:2]).fetchone():
                return Result((), 0)
            statement = "INSERT INTO acknowledgments VALUES(?,?,?,?)"
        sql, count = re.subn(r"\b(FROM|JOIN|INTO|UPDATE) ([a-z_]+)\b", table, statement)
        if not count or sql.count("?") != len(args):
            raise ValueError("Unexpected fixture SQL")
        # Use the current state under the practice lock, including requests
        # that already made a registry read before waiting on that lock.
        if sql.startswith("SELECT ") and not sql.endswith(" FOR UPDATE"):
            # MariaDB locks one query block at a time. The fixture uses
            # correlated EXISTS checks for grants, capacity and payments.
            sql = re.sub(r"(EXISTS\(SELECT 1 FROM t026_[^()]+)\)", r"\1 FOR UPDATE)", sql)
            sql = sql.replace("checkout=c.id FOR UPDATE))", "checkout=c.id FOR UPDATE) FOR UPDATE)")
            sql += " FOR UPDATE"
        rows = frappe.db.sql(sql.replace("?", "%s"), tuple(args), as_dict=True)
        return Result([Row(row) for row in (rows or ())], frappe.db._cursor.rowcount)

    def appointments(self, patient, threads):
        check_site()
        placeholders = ",".join(["%s"] * len(threads))
        rows = frappe.db.sql(
            f"SELECT id,appointment FROM t026_visits WHERE patient=%s AND id IN ({placeholders}) FOR UPDATE",
            (patient, *threads),
        )
        return dict(rows)

    def appointment(self, thread):
        check_site()
        return frappe.db.sql("SELECT appointment FROM t026_visits WHERE id=%s FOR UPDATE", (thread,))[0][0]

    def linked_appointments(self, references):
        check_site()
        if not references:
            return set()
        placeholders = ",".join(["%s"] * len(references))
        rows = frappe.db.sql(
            f"SELECT appointment FROM t026_visits WHERE appointment IN ({placeholders}) FOR UPDATE",
            tuple(references),
        )
        return {row[0] for row in rows}

    def bind(self, thread, reference):
        check_site()
        frappe.db.sql("UPDATE t026_visits SET appointment=%s WHERE id=%s", (reference, thread))
        if self.appointment(thread) != reference:
            raise RuntimeError("Booking could not be linked")

    def commit(self):
        audit.commit_and_anchor(self.practice)

    def rollback(self):
        frappe.db.rollback()
