"""Scoped fact history shared by the two independently installed adapters.

Callers serialize changes in the same transaction as delivery or acceptance.
Only hashes and lifecycle flags are persisted. A correction can introduce a
successor before a signed read establishes the successor's content.
"""
from hashlib import sha256

from .ehr_wire import Refused, encode, identity, pointer, predecessors


def fingerprint(value):
    return sha256(encode(value)).hexdigest()


def initialize(db):
    # Pre-release ledgers lack the information needed to reconstruct provenance
    # or canonicalize hashed link IDs. Never silently reopen them as empty.
    if db.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
                     AND name IN ('published','pointers')""").fetchone():
        raise Refused("legacy_ledger_requires_reconciliation")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS fact_history(
            scope TEXT, ref TEXT, resource TEXT, encounter TEXT, previous TEXT,
            content TEXT, retired INTEGER DEFAULT 0, withdrawn INTEGER DEFAULT 0,
            PRIMARY KEY(scope,ref));
        CREATE UNIQUE INDEX IF NOT EXISTS current_fact
            ON fact_history(scope,resource) WHERE retired=0;
        CREATE INDEX IF NOT EXISTS encounter_facts ON fact_history(scope,encounter);
        CREATE UNIQUE INDEX IF NOT EXISTS successor ON fact_history(scope,previous) WHERE previous IS NOT NULL;
    """)


def snapshot_rows(payload):
    # Documentation signs the encounter. The individual conditions and
    # procedures each have their own version and immutable content.
    encounter = payload["encounter"]
    yield pointer("Encounter", encounter), fingerprint([encounter, payload["documentation_final"]]), None
    for kind, group in (("Condition", "conditions"), ("Procedure", "procedures")):
        for row in payload.get(group, []):
            yield pointer(kind, row), fingerprint(row), row.get("supersedes")


class History:
    def __init__(self, db, scope):
        self.db = db
        self.scope = scope

    def _get(self, key):
        return self.db.execute("""SELECT encounter,previous,content,retired FROM fact_history
                                  WHERE scope=? AND ref=?""", (self.scope, key)).fetchone()

    def _has_successor(self, key):
        return self.db.execute("SELECT 1 FROM fact_history WHERE scope=? AND previous=?",
                               (self.scope, key)).fetchone() is not None

    def _insert(self, ref, encounter, previous, content):
        if self._has_successor(fingerprint(identity(ref))):
            raise Refused("stale_fact")
        resource = fingerprint(identity(ref)[:2])
        current = self.db.execute("""SELECT 1 FROM fact_history
                                     WHERE scope=? AND resource=? AND retired=0""",
                                  (self.scope, resource)).fetchone()
        if current:
            raise Refused("missing_predecessor")
        self.db.execute("""INSERT INTO fact_history(scope,ref,resource,encounter,previous,content)
                           VALUES(?,?,?,?,?,?)""",
                        (self.scope, fingerprint(identity(ref)), resource, encounter, previous, content))

    def _match_existing(self, row, new, prior, encounter):
        if encounter is not None and row[0] != encounter:
            raise Refused("invalid_scope")
        if row[1] == prior:
            return
        # An Encounter snapshot has no supersedes field. A verified signed
        # version can acquire a single missing edge from a later notification.
        if (new["resource_type"] != "Encounter" or row[1] is not None
                or row[0] != fingerprint(new["id"]) or row[2] is None or self._has_successor(prior)):
            raise Refused("invalid_predecessor")
        self.db.execute("UPDATE fact_history SET previous=? WHERE scope=? AND ref=?",
                        (prior, self.scope, fingerprint(identity(new))))

    def correct(self, new, old, encounter=None, *, signed_read=False):
        predecessors([new], [old])
        prior = fingerprint(identity(old))
        original = self._get(prior)
        existing = self._get(fingerprint(identity(new)))
        if existing:
            self._match_existing(existing, new, prior, encounter)
            return
        if self._has_successor(prior):
            raise Refused("invalid_predecessor")
        if original:
            if encounter is not None and original[0] != encounter:
                raise Refused("invalid_scope")
            encounter = original[0]
            self.db.execute("UPDATE fact_history SET retired=1 WHERE scope=? AND ref=?", (self.scope, prior))
        elif not signed_read:
            raise Refused("unknown_predecessor")
        # A verified first snapshot may cite an unseen version. Retain its
        # predecessor hash only. Never manufacture a received or billable row.
        self._insert(new, encounter, prior, None)

    def observe(self, ref, encounter, content, previous, *, guarded=False):
        """Bind a signed row once. Return False for an already retired or guarded version."""
        key = fingerprint(identity(ref))
        if previous:
            self.correct(ref, previous, encounter, signed_read=True)
        row = self._get(key)
        if row:
            self._check_row(row, ref, encounter, content, previous)
            if row[3]:
                return False
            if row[2] is None:
                self.db.execute("UPDATE fact_history SET content=? WHERE scope=? AND ref=?",
                                (content, self.scope, key))
        else:
            self._insert(ref, encounter, None, content)
        if guarded:
            self.withdraw(key)
        return not guarded

    @staticmethod
    def _check_row(row, ref, encounter, content, previous):
        if row[0] != encounter:
            raise Refused("invalid_scope")
        # Encounter predecessors travel in the notification only.
        if row[1] and ref["resource_type"] != "Encounter" and not previous:
            raise Refused("invalid_predecessor")
        if row[2] is not None and row[2] != content:
            raise Refused("changed_fact")

    def withdraw(self, key):
        # A superseded version remains retractable even if the correction
        # never reached the recipient. Withdrawals never reactivate it.
        return self.db.execute("""UPDATE fact_history SET retired=1,withdrawn=1
                                  WHERE scope=? AND ref=?""", (self.scope, key)).rowcount == 1
