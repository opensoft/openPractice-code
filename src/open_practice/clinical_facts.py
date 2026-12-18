"""Authenticated clinical-facts intake. Store scoped pointers, never raw clinical packets.

One local ledger per receiving installation, shared by its configured peers.
No automatic financial actions. Consumers must recheck eligibility on release.
"""
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import json
import sqlite3
from uuid import UUID, uuid4

from .charting import _project_billing_facts
from .claim_corrections import index_correction, index_withdrawal, withdrawal_refs
from .ehr_history import History, fingerprint as _hash, initialize, snapshot_rows
from .ehr_wire import CORRECT, FINAL, RETRACT, Refused, facts, identity, predecessors


class _ReceivedHistory(History):
    """Complete missing notification lineage only from an authenticated anchor."""

    def _remember_version(self, ref):
        # Decimal text also preserves exact legacy versions larger than SQLite integers.
        self.db.execute("INSERT OR IGNORE INTO received_versions VALUES(?,?,?,?)",
                        (self.scope, _hash(identity(ref)), _hash(identity(ref)[:2]), str(ref["version"])))

    def _superseded(self, ref):
        # An authenticated notice may arrive before the first response.
        # Compare positive integer text by digit count, then lexically. Never
        # use a floating-point conversion, even for a legacy version.
        newest = self.db.execute("""SELECT ordinal FROM received_versions WHERE scope=? AND resource=?
                                    ORDER BY length(ordinal) DESC, ordinal DESC LIMIT 1""",
                                 (self.scope, _hash(identity(ref)[:2]))).fetchone()
        return newest is not None and ref["version"] < int(newest[0])

    def _hold_gap(self, ref, prior, encounter=None):
        # A newer verified edge can skip a missing notification. Hold the
        # older evidence, but never invent a link from it to the unseen row.
        current = self.db.execute("""SELECT h.ref,h.encounter,v.ordinal FROM fact_history h
                                     LEFT JOIN received_versions v ON v.scope=h.scope AND v.ref=h.ref
                                     WHERE h.scope=? AND h.resource=? AND h.retired=0""",
                                  (self.scope, _hash(identity(ref)[:2]))).fetchone()
        if not current:
            return
        if encounter is not None and current[1] != encounter:
            raise Refused("invalid_scope")
        if current[2] is None or int(current[2]) >= prior["version"]:
            raise Refused("invalid_predecessor")
        self.db.execute("UPDATE fact_history SET retired=1 WHERE scope=? AND ref=?",
                        (self.scope, current[0]))

    def _check_edge(self, key, prior):
        conflict = self.db.execute("""SELECT 1 FROM pending_edges WHERE scope=?
                                      AND ((ref=? AND previous<>?) OR (previous=? AND ref<>?))""",
                                   (self.scope, key, prior, prior, key)).fetchone()
        if conflict:
            raise Refused("invalid_predecessor")

    def apply_notice(self, new, old):
        key, prior = _hash(identity(new)), _hash(identity(old))
        self._check_edge(key, prior)
        self._remember_version(new)
        if self._get(key) is None and self._has_successor(key):
            self._backfill(new, key, prior)
        elif self._get(key) is None and self._get(prior) is None:
            if self._has_successor(prior):
                raise Refused("invalid_predecessor")
            self._hold_gap(new, old)
            # Keep an unverified edge separate from received facts. Never
            # manufacture an encounter association from a notification.
            self.db.execute("INSERT OR IGNORE INTO pending_edges VALUES(?,?,?)", (self.scope, key, prior))
            return False
        else:
            self.correct(new, old)
        self.db.execute("DELETE FROM pending_edges WHERE scope=? AND ref=?", (self.scope, key))
        return True

    def observe(self, ref, encounter, content, previous, *, guarded=False):
        key = _hash(identity(ref))
        if self._superseded(ref):
            return False
        if ref["resource_type"] == "Encounter":
            # Signed Encounter snapshots cannot carry a supersedes field.
            # A higher version holds the stale revision. Only a notification
            # can establish the exact historical predecessor relationship.
            if self._get(key) is None:
                self._hold_gap(ref, ref, encounter)
        elif previous:
            prior = _hash(identity(previous))
            self._check_edge(key, prior)
            if self._get(key) is None and self._get(prior) is None:
                self._hold_gap(ref, previous, encounter)
        elif self.db.execute("SELECT 1 FROM pending_edges WHERE scope=? AND ref=?",
                             (self.scope, key)).fetchone():
            raise Refused("missing_predecessor")
        accepted = super().observe(ref, encounter, content, previous, guarded=guarded)
        self._remember_version(ref)
        return accepted

    def _backfill(self, new, key, prior):
        # A later signed row can name an intermediate version we never read.
        # Retain only a retired, non-billable edge for the earlier delivery.
        if self._has_successor(prior):
            raise Refused("invalid_predecessor")
        successor = self.db.execute("SELECT encounter FROM fact_history WHERE scope=? AND previous=?",
                                    (self.scope, key)).fetchone()
        original = self._get(prior)
        if original and (original[0] != successor[0] or not original[3]):
            raise Refused("invalid_predecessor")
        self.db.execute("""INSERT INTO fact_history(scope,ref,resource,encounter,previous,retired)
                           VALUES(?,?,?,?,?,1)""",
                        (self.scope, key, _hash(identity(new)[:2]), successor[0], prior))


class Receiver:
    def __init__(self, channel, database, *, authorize_review=None):
        self.peer = channel
        self.database = database
        self.authorize_review = authorize_review
        if hasattr(database, "transaction"):
            return  # Site migrations own the relational schema.
        with self._transaction() as db:
            initialize(db)
            db.executescript("""
                CREATE TABLE IF NOT EXISTS pending(
                    scope TEXT, nonce TEXT PRIMARY KEY, encounter TEXT);
                CREATE TABLE IF NOT EXISTS provisional(
                    nonce TEXT, ref TEXT, PRIMARY KEY(nonce,ref));
                CREATE TABLE IF NOT EXISTS evidence(
                    scope TEXT, revision TEXT, ref TEXT,
                    PRIMARY KEY(scope,revision,ref));
                CREATE INDEX IF NOT EXISTS by_fact ON evidence(scope,ref);
                CREATE TABLE IF NOT EXISTS received_versions(
                    scope TEXT, ref TEXT, resource TEXT, ordinal TEXT, PRIMARY KEY(scope,ref));
                CREATE INDEX IF NOT EXISTS latest_version
                    ON received_versions(scope,resource,length(ordinal) DESC,ordinal DESC);
                CREATE TABLE IF NOT EXISTS pending_edges(
                    scope TEXT, ref TEXT, previous TEXT,
                    PRIMARY KEY(scope,ref), UNIQUE(scope,previous));
                CREATE TABLE IF NOT EXISTS pending_deliveries(
                    issuer TEXT, event TEXT, content TEXT, PRIMARY KEY(issuer,event));
                CREATE TABLE IF NOT EXISTS receipts(
                    issuer TEXT, event TEXT, content TEXT, outcome TEXT, accepted TEXT,
                    PRIMARY KEY(issuer,event));
                CREATE TABLE IF NOT EXISTS correction_targets(
                    scope TEXT, ref TEXT, issuer TEXT, event TEXT, successor TEXT, digest TEXT,
                    PRIMARY KEY(scope,ref,issuer,event));
                CREATE TABLE IF NOT EXISTS withdrawal_targets(
                    scope TEXT, ref TEXT, issuer TEXT, event TEXT, digest TEXT, reason TEXT, proof TEXT,
                    PRIMARY KEY(scope,ref,issuer,event));
                CREATE TABLE IF NOT EXISTS withdrawal_choices(
                    submission TEXT, charge TEXT, choice TEXT NOT NULL, reason TEXT NOT NULL, basis TEXT NOT NULL,
                    PRIMARY KEY(submission,charge));
                CREATE TABLE IF NOT EXISTS correction_requests(
                    submission TEXT, charge TEXT, login TEXT, actor TEXT, upload_digest TEXT, work TEXT,
                    proof TEXT, requested TEXT, PRIMARY KEY(submission,charge));
                CREATE TABLE IF NOT EXISTS reason_counts(
                    tenant TEXT, day TEXT, total INTEGER, PRIMARY KEY(tenant,day));
                CREATE TABLE IF NOT EXISTS unresolved_withdrawals(
                    scope TEXT, ref TEXT, PRIMARY KEY(scope,ref));
            """)

    @contextmanager
    def _transaction(self):
        if hasattr(self.database, "transaction"):
            with self.database.transaction() as db:
                yield db
            return
        db = sqlite3.connect(self.database, timeout=10)
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def eligible(self, ref):
        with self._transaction() as db:
            self.peer.require("read")
            return db.execute("""SELECT 1 FROM fact_history WHERE scope=? AND ref=?
                                 AND retired=0 AND content IS NOT NULL""",
                              (self.peer.scope, _hash(identity(ref)))).fetchone() is not None

    def _require_review(self):
        # The local staff grant applies only to advisory review metadata.
        # It never enables an EHR read, a notification or a billing release.
        if self.authorize_review is None:
            self.peer.require("read")
        elif self.authorize_review(self.peer.scope) is not True:
            raise Refused("not_authorized")

    def affected_revisions(self, ref):
        """Reverse lookup for staff. Return review identifiers only."""
        with self._transaction() as db:
            self._require_review()
            rows = db.execute("SELECT revision FROM evidence WHERE scope=? AND ref=? ORDER BY revision",
                              (self.peer.scope, _hash(identity(ref))))
            return [row[0] for row in rows]

    def review_action(self, revision, *, submitted=False):
        """Advisory only. Never alter submitted claims or initiate a financial action."""
        with self._transaction() as db:
            self._require_review()
            row = db.execute("""SELECT max(p.retired) FROM evidence e JOIN fact_history p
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
        scope = self.peer.scope
        history = _ReceivedHistory(db, scope)
        # A later request cannot prove membership for an earlier withdrawal.
        # Still apply independent guards that belong to this authenticated read.
        pending, guarded = set(), set()
        for key, request in db.execute(
                """SELECT p.ref,p.nonce FROM provisional p JOIN pending q ON p.nonce=q.nonce
                   WHERE q.scope=? AND q.encounter=?""", (scope, _hash(encounter))):
            pending.add(key)
            if request == nonce:
                guarded.add(key)
        blocked = False
        for ref, content, previous in snapshot_rows(payload):
            key = _hash(identity(ref))
            if key in pending and key not in guarded:
                blocked = True
                continue
            if not history.observe(ref, _hash(encounter), content, previous, guarded=key in guarded):
                blocked = True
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

    def _finish(self, db, nonce):
        # A provisional candidate proves nothing until an authenticated read
        # binds it. Record unresolved targets only after the last candidate ends.
        scope = self.peer.scope
        targets = db.execute("SELECT ref FROM provisional WHERE nonce=?", (nonce,)).fetchall()
        db.execute("DELETE FROM provisional WHERE nonce=?", (nonce,))
        db.execute("DELETE FROM pending WHERE nonce=?", (nonce,))
        for (key,) in targets:
            waiting = db.execute("""SELECT 1 FROM provisional JOIN pending USING(nonce)
                                    WHERE scope=? AND ref=?""", (scope, key)).fetchone()
            confirmed = db.execute("""SELECT 1 FROM fact_history WHERE scope=? AND ref=?
                                      AND withdrawn=1""", (scope, key)).fetchone()
            if not waiting and not confirmed:
                db.execute("INSERT OR IGNORE INTO unresolved_withdrawals VALUES(?,?)", (scope, key))

    def _withdraw(self, db, ref):
        key, scope = _hash(identity(ref)), self.peer.scope
        if History(db, scope).withdraw(key):
            return True
        matches = db.execute("SELECT nonce,encounter FROM pending WHERE scope=?", (scope,)).fetchall()
        candidates = [(nonce, key) for nonce, encounter in matches
                      if ref["resource_type"] != "Encounter" or _hash(ref["id"]) == encounter]
        if candidates:
            db.executemany("INSERT OR IGNORE INTO provisional VALUES(?,?)", candidates)
        else:
            db.execute("INSERT OR IGNORE INTO unresolved_withdrawals VALUES(?,?)", (scope, key))
        # The immutable receipt counts only proven matches at acceptance time.
        return False

    def receive(self, packet, *, on_withdrawal=None, on_final=None):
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
        event = str(UUID(message["message_id"]))
        message["message_id"] = event
        issuer = _hash([peer.tenant, peer.chart])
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
                outcome = self._first_delivery(db, issuer, message, content, unknown)
                if kind == FINAL and on_final is not None:
                    on_final(peer, message)
                if kind == RETRACT and on_withdrawal is not None:
                    on_withdrawal(peer, message)
            peer.require(kind)
            return peer.pack("receipt/" + event, outcome)

    def _first_delivery(self, db, issuer, message, content, unknown):
        event = message["message_id"]
        waiting = db.execute("SELECT content FROM pending_deliveries WHERE issuer=? AND event=?",
                             (issuer, event)).fetchone()
        if waiting and waiting[0] != content:
            raise Refused("event_conflict")
        outcome = self._apply(db, message["message_type"], message["payload"])
        if outcome.get("retry"):
            db.execute("INSERT OR IGNORE INTO pending_deliveries VALUES(?,?,?)", (issuer, event, content))
            return outcome
        now = datetime.now(timezone.utc)
        if unknown:
            db.execute("""INSERT INTO reason_counts VALUES(?,?,1)
                          ON CONFLICT(tenant,day) DO UPDATE SET total=total+1""",
                       (_hash(self.peer.tenant), now.date().isoformat()))
        db.execute("DELETE FROM pending_deliveries WHERE issuer=? AND event=?", (issuer, event))
        db.execute("INSERT INTO receipts VALUES(?,?,?,?,?)",
                   (issuer, event, content, json.dumps(outcome), now.isoformat()))
        if message["message_type"] == CORRECT:
            index_correction(db, self.peer.scope, issuer, event, content, message["payload"])
        elif message["message_type"] == RETRACT:
            index_withdrawal(db, self.peer.scope, issuer, event, content, message["payload"], now.isoformat())
        return outcome

    def _apply(self, db, kind, payload):
        refs, old = payload["resource_refs"], payload.get("supersedes", [])
        if kind == CORRECT:
            predecessors(refs, old)
            index = {identity(ref)[:2]: ref for ref in refs}
            history = _ReceivedHistory(db, self.peer.scope)
            # Commit all holds and outstanding edges together. Never stop at
            # the first missing predecessor or acknowledge a partial batch.
            verified = True
            for ref in old:
                if not history.apply_notice(index[identity(ref)[:2]], ref):
                    verified = False
            if not verified:
                return {"action": "read_corrected_facts", "retry": True, "count": 0}
            return {"action": "read_corrected_facts", "count": len(old)}
        if kind == FINAL:
            if old:
                raise Refused("unexpected_predecessor")
            return {"action": "read_final_facts"}
        reason = payload["retraction_reason"]
        targets = withdrawal_refs(payload)
        if old and reason == "entered_in_error":
            # Legacy extra pointers require reconciliation only. They must
            # never install a guard or become evidence for a claim action.
            for key in {_hash(identity(ref)) for ref in old}:
                db.execute("INSERT OR IGNORE INTO unresolved_withdrawals VALUES(?,?)", (self.peer.scope, key))
        count = sum(self._withdraw(db, ref) for ref in targets)
        return {"action": "review_withdrawal", "reason": reason, "count": count,
                "reconcile": count != len(targets) or bool(old and reason != "withdrawn")}
