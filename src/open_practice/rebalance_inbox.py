"""Durable weekly notices for the isolated SQL scheduling host.

Persist review keys, an opaque comparison fingerprint and staff read receipts.
Rebuild the proposal from the current board before display. A read receipt
does not approve a proposal and never changes an appointment.
"""

from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date
from hashlib import sha256
import json
import sqlite3

from .rebalance_scheduler import ReviewKey, ReviewTarget
from .round_events import WeeklyRebalance


@dataclass(frozen=True)
class Notice:
    key: ReviewKey
    saved_minutes: int
    read: bool


def _fingerprint(result):
    return sha256(json.dumps(asdict(result), sort_keys=True).encode()).hexdigest()


class ReviewInbox:
    """One practice board per adapter. Independent workers may share the database."""

    def __init__(self, path, board):
        self._path, self._board = path, board
        with closing(sqlite3.connect(path)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS weekly_notices(
                    practice TEXT NOT NULL, monday TEXT NOT NULL,
                    calendar INTEGER NOT NULL, timing INTEGER NOT NULL, comparison TEXT NOT NULL,
                    PRIMARY KEY(practice,monday)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS weekly_reads(
                    practice TEXT NOT NULL, monday TEXT NOT NULL,
                    calendar INTEGER NOT NULL, timing INTEGER NOT NULL, actor TEXT NOT NULL,
                    PRIMARY KEY(practice,monday,calendar,timing,actor)
                )
            """)

    def target(self, actor, *, enabled=False):
        def enqueue(key, proposal):
            with closing(sqlite3.connect(self._path, timeout=10)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                current = self._board.propose(actor, proposal.week)
                if current != proposal or current.status != "pending":
                    raise ValueError("The proposal changed before delivery.")
                scope = key.practice, key.monday
                revisions = key.calendar_revision, key.timing_revision
                prior = self._latest(db, scope)
                fingerprint = _fingerprint(current.result)
                if prior:
                    if prior[0] > revisions[0] or prior[1] > revisions[1]:
                        raise ValueError("A newer weekly notice already exists.")
                    if prior[:2] == revisions and prior[2] != fingerprint:
                        raise ValueError("Changed comparison requires a new revision.")
                self._board._check(actor)
                db.execute("INSERT INTO weekly_notices VALUES(?,?,?,?,?) ON CONFLICT(practice,monday) "
                           "DO UPDATE SET calendar=excluded.calendar,timing=excluded.timing,"
                           "comparison=excluded.comparison", (*scope, *revisions, fingerprint))

        return ReviewTarget(actor, WeeklyRebalance(self._board, enabled), enqueue)

    @staticmethod
    def _latest(db, scope):
        return db.execute("SELECT calendar,timing,comparison FROM weekly_notices "
                          "WHERE practice=? AND monday=?", scope).fetchone()

    def notice(self, actor, monday, *, acknowledge=None):
        """Return only the current week's matching notice. Mark read by exact key."""
        self._board._check(actor)
        if type(monday) is not date or monday.weekday() != 0:
            raise ValueError("Choose the Monday of the review week.")
        scope = self._board.practice, monday.isoformat()
        with closing(sqlite3.connect(self._path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._latest(db, scope)
            if row is None:
                if acknowledge is not None:
                    raise ValueError("Refresh the weekly inbox.")
                return None
            key = ReviewKey(*scope, *row[:2])
            comparison = self._board.comparison(actor, monday, *row[:2])
            if comparison is None or _fingerprint(comparison) != row[2]:
                if acknowledge is not None:
                    raise ValueError("Refresh the weekly inbox.")
                return None
            receipt = (*scope, *row[:2], actor)
            if acknowledge is not None:
                if acknowledge != key:
                    raise ValueError("Refresh the weekly inbox.")
                db.execute("INSERT OR IGNORE INTO weekly_reads VALUES(?,?,?,?,?)", receipt)
            seen = db.execute("SELECT 1 FROM weekly_reads WHERE practice=? AND monday=? "
                              "AND calendar=? AND timing=? AND actor=?", receipt).fetchone()
            self._board._check(actor)
            return Notice(key, comparison.saved_minutes, bool(seen))
