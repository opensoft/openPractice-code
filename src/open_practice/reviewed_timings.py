"""Persist synthetic timing observations and read them for advisory Rebalance.

A trusted practice adapter supplies immutable observations with opaque keys,
the current calendar snapshot and comparable contact cohorts. No raw addresses,
automatic calendar writes, compensation decisions or scheduled job.
"""

from contextlib import closing
from dataclasses import asdict, replace
from datetime import date, datetime, time, timezone
import json
import sqlite3

from .rebalance import WeekInputs
from .rounds_simulator import learned_minutes
from .timing_history import Observation, _group_samples, _reference, _validate


def _decode(body):
    fields = json.loads(body)
    fields["key"] = tuple(fields["key"])
    for name in ("start", "end", "planned_start", "planned_end"):
        if fields[name] is not None:
            fields[name] = datetime.fromisoformat(fields[name])
    return Observation(**fields)


class ReviewedTimings:
    def __init__(self, database, practice, *, authorize):
        _reference(practice)
        self._practice = practice
        self._authorize = authorize
        self._database = database
        with closing(self._connect()) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS round_observations(
                    practice TEXT NOT NULL, reference TEXT NOT NULL, body TEXT NOT NULL,
                    recorder TEXT NOT NULL, PRIMARY KEY(practice, reference)
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS round_receipts(
                    practice TEXT NOT NULL, occurrence TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    PRIMARY KEY(practice, occurrence)
                )
            """)

    def _connect(self):
        return sqlite3.connect(self._database, timeout=10)

    def _check(self, actor, practice, operation):
        _reference(actor)
        if practice != self._practice or self._authorize(actor, practice, operation) is not True:
            raise PermissionError("Current practice timing authority required.")

    def record(self, actor: str, sample: Observation):
        """Append once. A conflicting observation needs explicit correction review."""
        self._append(actor, self._practice, (sample,))

    def _append(self, actor, practice, samples, *, receipt=None, recheck=None):
        self._check(actor, practice, "record")
        if not samples or not all(type(sample) is Observation for sample in samples):
            raise ValueError("Supply timing observations.")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check(actor, practice, "record")
            if any(sample.approved for sample in samples):
                self._check(actor, practice, "approve")
            if receipt:
                occurrence, fingerprint = receipt
                db.execute("INSERT OR IGNORE INTO round_receipts VALUES(?,?,?)", (practice, occurrence, fingerprint))
                prior = db.execute("SELECT fingerprint FROM round_receipts WHERE practice=? AND occurrence=?",
                                   (practice, occurrence)).fetchone()
                if prior != (fingerprint,):
                    raise ValueError("Review the changed closeout before correcting history.")
            for sample in samples:
                self._insert(db, actor, sample)
            if recheck:
                recheck()
                self._check(actor, practice, "record")
                self._check(actor, practice, "approve")

    def _insert(self, db, actor, sample):
        body = json.dumps(asdict(sample), default=datetime.isoformat, sort_keys=True)
        prior = db.execute("SELECT body FROM round_observations WHERE practice=? AND reference=?",
                           (self._practice, sample.id)).fetchone()
        if prior is None:
            db.execute("INSERT INTO round_observations VALUES(?,?,?,?)",
                       (self._practice, sample.id, body, actor))
        elif prior[0] != body:
            raise ValueError("Review the changed observation before correcting history.")

    def _snapshot(self, week):
        # This isolated profile uses UTC weeks. Keep the revision inclusive
        # of excluded rows so that a changed feed invalidates old proposals.
        cutoff = datetime.combine(week, time.min, tzinfo=timezone.utc)
        records = {}
        count = 0
        with closing(self._connect()) as db:
            rows = db.execute("SELECT body FROM round_observations WHERE practice=? ORDER BY rowid",
                              (self._practice,))
            for (body,) in rows:
                count += 1
                sample = _decode(body)
                if sample.start is None or sample.start >= cutoff:
                    continue
                # A spanning interval can conflict with Sunday observations
                # but is not a completed sample for this forecast.
                if sample.end is not None and sample.end > cutoff:
                    sample = replace(sample, approved=False)
                records[sample.id] = sample
        groups, _ = _group_samples(records)
        return groups, count

    def week(self, actor: str, practice: str, week: date, calendar: WeekInputs, *, contacts, period: str):
        """Apply comparable prior observations without shortening required contact time."""
        self._check(actor, practice, "forecast")
        _reference(period)
        if type(week) is not date or week.weekday() != 0:
            raise ValueError("Supply the Monday of the requested week.")
        if contacts.keys() - {visit.id for visit in calendar.visits}:
            raise ValueError("A contact cohort must refer to a current visit.")
        groups, count = self._snapshot(week)
        visits = []
        for visit in calendar.visits:
            if visit.id in contacts and visit.minutes is not None:
                key = contacts[visit.id]
                if not isinstance(key, tuple) or len(key) != 3 or key[0] != "contact":
                    raise ValueError("Supply a patient and visit type for each contact cohort.")
                _validate(key)
                minutes = learned_minutes(groups.get(key, ()), visit.minutes, minimum=visit.minutes)
                visit = replace(visit, minutes=minutes)
            visits.append(visit)
        travel = {(a, b): learned_minutes(groups.get(("travel", a, b, period), ()), minutes)
                  for (a, b), minutes in calendar.travel.items()}
        overhead = {site: learned_minutes(groups.get(("setup", site), ()), minutes)
                    for site, minutes in calendar.overhead.items()}
        self._check(actor, practice, "forecast")
        return replace(calendar, visits=tuple(visits), travel=travel, overhead=overhead,
                       timing_revision=count)
