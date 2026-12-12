"""Authenticated clinical-facts intake. Store scoped pointers, never raw clinical packets.

One local ledger per receiving installation, shared by its configured peers.
No automatic financial actions. Consumers must recheck eligibility on release.
"""
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import sqlite3
from uuid import UUID, uuid4

from .charting import _project_billing_facts
from .ehr_wire import CORRECT, FINAL, RETRACT, Refused, encode, facts, identity, predecessors


def _hash(value):
    return sha256(encode(value)).hexdigest()


class Receiver:
    def __init__(self, channel, database):
        self.peer = channel
        self.database = database
        with self._transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS pointers(
                    scope TEXT, ref TEXT, encounter TEXT, retired INTEGER DEFAULT 0,
                    PRIMARY KEY(scope,ref));
                CREATE TABLE IF NOT EXISTS pending(
                    scope TEXT, nonce TEXT PRIMARY KEY, encounter TEXT);
                CREATE TABLE IF NOT EXISTS provisional(
                    nonce TEXT, ref TEXT, PRIMARY KEY(nonce,ref));
                CREATE TABLE IF NOT EXISTS evidence(
                    scope TEXT, revision TEXT, ref TEXT,
                    PRIMARY KEY(scope,revision,ref));
                CREATE INDEX IF NOT EXISTS by_fact ON evidence(scope,ref);
                CREATE TABLE IF NOT EXISTS receipts(
                    issuer TEXT, event TEXT, content TEXT, outcome TEXT, accepted TEXT,
                    PRIMARY KEY(issuer,event));
                CREATE TABLE IF NOT EXISTS unknown_reasons(
                    day TEXT PRIMARY KEY, total INTEGER);
                CREATE TABLE IF NOT EXISTS replacements(
                    scope TEXT, ref TEXT, previous TEXT, PRIMARY KEY(scope,ref));
            """)

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self.database, timeout=10)
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def _lookup(self, db, ref):
        return db.execute("SELECT encounter,retired FROM pointers WHERE scope=? AND ref=?",
                          (self.peer.scope, _hash(identity(ref)))).fetchone()

    def eligible(self, ref):
        with self._transaction() as db:
            self.peer.require("read")
            row = self._lookup(db, ref)
            return bool(row and not row[1])

    def affected_revisions(self, ref):
        """Reverse lookup for staff. Return review identifiers only."""
        with self._transaction() as db:
            self.peer.require("read")
            rows = db.execute("SELECT revision FROM evidence WHERE scope=? AND ref=? ORDER BY revision",
                              (self.peer.scope, _hash(identity(ref))))
            return [row[0] for row in rows]

    def review_action(self, revision, *, submitted=False):
        """Advisory only. Never alter submitted claims or initiate a financial action."""
        with self._transaction() as db:
            self.peer.require("read")
            row = db.execute("""SELECT max(p.retired) FROM evidence e JOIN pointers p
                                ON p.scope=e.scope AND p.ref=e.ref
                                WHERE e.scope=? AND e.revision=?""", (self.peer.scope, revision)).fetchone()
            if row[0] is None:
                raise Refused("unknown_revision")
            if not row[0]:
                return "unchanged"
            return "review_correction_or_void" if submitted else "hold_for_review"

    def _accept_facts(self, db, nonce, encounter, message):
        payload = message["payload"]
        if payload == {"result": "no_billable_facts"}:
            return None
        refs = facts(payload, encounter)
        prior = {}
        scope = self.peer.scope
        for kind, group in (("Condition", "conditions"), ("Procedure", "procedures")):
            for row in payload.get(group, []):
                if "supersedes" in row:
                    current = (kind, row["id"], row["version"])
                    prior[current] = _hash(identity(row["supersedes"]))
                    self._replace(db, current, row["supersedes"], encounter)
        blocked = False
        for ref in refs:
            key = _hash(identity(ref))
            known = self._lookup(db, ref)
            if known and known[0] != _hash(encounter):
                raise Refused("invalid_scope")
            previous = db.execute("SELECT previous FROM replacements WHERE scope=? AND ref=?",
                                  (scope, key)).fetchone()
            if previous:
                predecessor = db.execute("SELECT encounter FROM pointers WHERE scope=? AND ref=?",
                                         (scope, previous[0])).fetchone()
                if not predecessor or predecessor[0] != _hash(encounter):
                    raise Refused("invalid_scope")
                if ref["resource_type"] != "Encounter" and prior.get(identity(ref)) != previous[0]:
                    raise Refused("invalid_predecessor")
            guarded = db.execute("SELECT 1 FROM provisional WHERE nonce=? AND ref=?", (nonce, key)).fetchone()
            retired = bool(guarded or (known and known[1]))
            db.execute("INSERT OR REPLACE INTO pointers VALUES(?,?,?,?)",
                       (scope, key, _hash(encounter), int(retired)))
            blocked |= retired
        if blocked:
            return None
        # Procedures are references for withdrawal, never inferred charges.
        subset = {k: v for k, v in payload.items() if k != "procedures"}
        projection = _project_billing_facts(encounter, dict(message, payload=subset))
        # Include the complete pointer set so a procedure-only change requires a fresh review.
        keys = sorted(_hash(identity(ref)) for ref in refs)
        revision = _hash([scope, projection.revision, keys])
        db.executemany("INSERT OR IGNORE INTO evidence VALUES(?,?,?)",
                       [(scope, revision, key) for key in keys])
        return replace(projection, revision=revision)

    def _replace(self, db, new, previous, encounter=None):
        scope = self.peer.scope
        old = self._lookup(db, previous)
        if not old or (encounter is not None and old[0] != _hash(encounter)):
            raise Refused("unknown_predecessor")
        key, prior = _hash(new), _hash(identity(previous))
        recorded = db.execute("SELECT previous FROM replacements WHERE scope=? AND ref=?",
                              (scope, key)).fetchone()
        if (old[1] and not recorded) or (recorded and recorded[0] != prior):
            raise Refused("invalid_predecessor")
        db.execute("INSERT OR IGNORE INTO replacements VALUES(?,?,?)", (scope, key, prior))
        db.execute("UPDATE pointers SET retired=1 WHERE scope=? AND ref=?", (scope, prior))

    def read(self, exchange, encounter=None):
        """A capability query has no encounter. A response cannot complete a different read."""
        peer = self.peer
        peer.require("read")
        nonce = uuid4().hex
        request = peer.pack("read", {"nonce": nonce, "encounter": encounter})
        if encounter is not None:
            with self._transaction() as db:
                db.execute("INSERT INTO pending VALUES(?,?,?)", (peer.scope, nonce, _hash(encounter)))
        try:
            message = peer.unpack("response/" + nonce, exchange(request))
            peer.validate(message)
            if encounter is None:
                if message["message_type"] != "capability.result":
                    raise Refused("unexpected_response")
                return message["payload"]["billable_facts_supported"]
            if message["message_type"] != "facts.result":
                raise Refused("unexpected_response")
            with self._transaction() as db:
                result = self._accept_facts(db, nonce, encounter, message)
                peer.require("read")
                self._finish(db, nonce)
                return result
        except Exception:
            if encounter is not None:
                with self._transaction() as db:
                    self._finish(db, nonce)
            raise

    @staticmethod
    def _finish(db, nonce):
        db.execute("DELETE FROM provisional WHERE nonce=?", (nonce,))
        db.execute("DELETE FROM pending WHERE nonce=?", (nonce,))

    def _withdraw(self, db, ref):
        key, scope = _hash(identity(ref)), self.peer.scope
        if self._lookup(db, ref):
            db.execute("UPDATE pointers SET retired=1 WHERE scope=? AND ref=?", (scope, key))
            return True
        # A pending encounter read can establish membership only in its own
        # authenticated response. Unmatched candidates expire with that read.
        matches = db.execute("SELECT nonce,encounter FROM pending WHERE scope=?", (scope,)).fetchall()
        candidates = [(nonce, key) for nonce, encounter in matches
                      if ref["resource_type"] != "Encounter" or _hash(ref["id"]) == encounter]
        db.executemany("INSERT OR IGNORE INTO provisional VALUES(?,?)", candidates)
        return bool(candidates)

    def receive(self, packet):
        peer = self.peer
        message = peer.unpack("notify", packet)
        peer.validate(message)
        kind, payload = message["message_type"], message["payload"]
        if kind not in (FINAL, CORRECT, RETRACT):
            raise Refused("unexpected_notification")
        unknown = False
        if kind == RETRACT:
            reason = payload.get("retraction_reason", "withdrawn")
            unknown = reason not in ("withdrawn", "entered_in_error")
            payload["retraction_reason"] = "withdrawn" if unknown else reason
        issuer = _hash([peer.tenant, peer.chart])
        event = str(UUID(message["message_id"]))
        message["message_id"] = event
        content = _hash([peer.scope, message])
        with self._transaction() as db:
            peer.require(kind)
            previous = db.execute("SELECT content,outcome FROM receipts WHERE issuer=? AND event=?",
                                  (issuer, event)).fetchone()
            if previous:
                if previous[0] != content:
                    raise Refused("event_conflict")
                outcome = json.loads(previous[1])
            else:
                now = datetime.now(timezone.utc)
                outcome = self._apply(db, kind, payload)
                if unknown:
                    db.execute("""INSERT INTO unknown_reasons VALUES(?,1)
                                  ON CONFLICT(day) DO UPDATE SET total=total+1""", (now.date().isoformat(),))
                db.execute("INSERT INTO receipts VALUES(?,?,?,?,?)",
                           (issuer, event, content, json.dumps(outcome), now.isoformat()))
            peer.require(kind)
            return peer.pack("receipt/" + event, outcome)

    def _apply(self, db, kind, payload):
        refs, old = payload["resource_refs"], payload.get("supersedes", [])
        if kind == CORRECT:
            predecessors(refs, old)
            index = {identity(ref)[:2]: identity(ref) for ref in refs}
            for ref in old:
                self._replace(db, index[identity(ref)[:2]], ref)
            return {"action": "read_corrected_facts", "count": len(old)}
        if kind == FINAL:
            if old:
                raise Refused("unexpected_predecessor")
            return {"action": "read_final_facts"}
        reason = payload["retraction_reason"]
        extras = old if reason == "withdrawn" else []
        targets = {identity(ref): ref for ref in refs + extras}
        count = sum(self._withdraw(db, ref) for ref in targets.values())
        return {"action": "review_withdrawal", "reason": reason, "count": count,
                "reconcile": count != len(targets) or bool(old and not extras)}
