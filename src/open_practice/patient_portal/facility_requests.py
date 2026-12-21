"""Site-bound, invitation-independent rounds requests in the isolated SQL host.

Only roster selections travel from the facility. The owner resolves stable
need references and scheduling minutes. No provider, date or reservation is
needed to submit. Never load clinical details or use a previous admission.
"""

from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import json
import sqlite3
from uuid import uuid4

from ..group_scheduling import Need
from .accounts import _references
from .facility_calendar import _authorize


@dataclass(frozen=True, repr=False)
class Request:
    id: str
    need: Need


@dataclass(frozen=True, repr=False)
class Demand:
    requests: tuple[Request, ...]

    @property
    def known_minutes(self):
        return sum(row.need.minutes for row in self.requests if row.need.minutes is not None)

    @property
    def unresolved(self):
        return sum(row.need.minutes is None for row in self.requests)


@dataclass(frozen=True, repr=False)
class Draft:
    revision: str
    residents: tuple[str, ...]
    needs_review: bool


class DurationChanged(ValueError):
    """The host's saved preview differs from the newly resolved durations."""


class DraftConflict(ValueError):
    def __init__(self, current):
        super().__init__("Review the current selection before saving or submitting.")
        self.current = current


def _scope(grant):
    return grant.practice, grant.subject, grant.site


class FacilityRequests:
    def __init__(self, database, store, roster, *, resolve):
        self.database = database
        self.store = store
        self.roster = roster
        self.resolve = resolve
        with closing(sqlite3.connect(database)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS facility_requests(
                    id TEXT PRIMARY KEY, practice TEXT NOT NULL, organization TEXT NOT NULL, site TEXT NOT NULL,
                    resident TEXT NOT NULL, admission TEXT NOT NULL, reference TEXT NOT NULL, minutes INTEGER,
                    requester TEXT NOT NULL, grant_id TEXT NOT NULL, created TEXT NOT NULL,
                    UNIQUE(practice,organization,site,resident,admission,reference)
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS facility_drafts(
                    practice TEXT NOT NULL, organization TEXT NOT NULL, site TEXT NOT NULL,
                    version TEXT NOT NULL, entries TEXT NOT NULL, editor TEXT NOT NULL, edited TEXT NOT NULL,
                    PRIMARY KEY(practice,organization,site)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS facility_submissions(
                    practice TEXT NOT NULL, organization TEXT NOT NULL, site TEXT NOT NULL,
                    revision TEXT NOT NULL, actor TEXT NOT NULL, grant_id TEXT NOT NULL,
                    PRIMARY KEY(practice,organization,site,revision)
                )
            """)

    def _grant(self, session, selection):
        if session._store is not self.store:
            raise PermissionError("Select a current facility account.")
        return _authorize(session, selection)

    def _periods(self, grant, residents):
        scope = grant.practice, grant.subject, grant.site
        periods = self.roster.active_periods(*scope, residents)
        if None in periods.values():
            raise PermissionError("Refresh the resident roster.")
        return periods

    def _check(self, session, selection, grant, periods):
        if (self._periods(grant, tuple(periods)) != periods or self._grant(session, selection) != grant):
            raise PermissionError("Refresh the resident roster.")

    @staticmethod
    def _save(db, period, need, actor, grant, created):
        if type(need) is not Need or need.patient != period.resident or need.day or need.provider:
            raise ValueError("Use an undated, unassigned need for the current resident.")
        key = (period.practice, period.organization, period.site, period.resident,
               period.start.isoformat(), need.reference)
        row = db.execute("SELECT id,minutes FROM facility_requests WHERE practice=? AND organization=? "
                         "AND site=? AND resident=? AND admission=? AND reference=?", key).fetchone()
        if row:
            ref, minutes = row
            if minutes is None and need.minutes is not None:
                db.execute("UPDATE facility_requests SET minutes=? WHERE id=?", (need.minutes, ref))
            elif minutes is not None and need.minutes not in (None, minutes):
                raise ValueError("Review the changed duration before replacing a request.")
            return
        db.execute("INSERT INTO facility_requests VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (uuid4().hex, *key, need.minutes, actor, grant.id, created))

    def _draft(self, db, session, selection, grant):
        residents = self.roster.residents(session, selection)
        periods = self._periods(grant, residents)
        scope = _scope(grant)
        row = db.execute("SELECT version,entries FROM facility_drafts WHERE practice=? AND organization=? AND site=?",
                         scope).fetchone()
        version, entries = (row[0], json.loads(row[1])) if row else (None, [])
        admissions = {ref: p.start.isoformat() for ref, p in periods.items()}
        visible = tuple(ref for ref, start in entries if admissions.get(ref) == start)
        # Bind even an unsaved selection to the admissions the editor saw.
        # The request log is append-only. A direct request also invalidates an
        # open roster form, even when it never passed through a saved draft.
        count = db.execute("SELECT count(*) FROM facility_requests WHERE practice=? AND organization=? AND site=?",
                           scope).fetchone()[0]
        key = json.dumps((scope, version, admissions, count), sort_keys=True)
        current = Draft(sha256(key.encode()).hexdigest(), visible, len(visible) != len(entries))
        self._check(session, selection, grant, periods)
        return current, periods

    def draft(self, session, selection):
        grant = self._grant(session, selection)
        with closing(sqlite3.connect(self.database)) as db:
            return self._draft(db, session, selection, grant)[0]

    def _write_draft(self, db, grant, actor, entries):
        db.execute("INSERT INTO facility_drafts VALUES(?,?,?,?,?,?,?) "
                   "ON CONFLICT(practice,organization,site) DO UPDATE SET version=excluded.version, "
                   "entries=excluded.entries,editor=excluded.editor,edited=excluded.edited",
                   (*_scope(grant), uuid4().hex, json.dumps(entries), actor, self.roster._clock().isoformat()))

    def save_draft(self, session, selection, residents, *, revision):
        """Share a selection without requesting time. An empty selection clears it."""
        grant = self._grant(session, selection)
        if type(residents) is not tuple or len(set(residents)) != len(residents):
            raise ValueError("Select distinct residents.")
        _references(revision, *residents)
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current, periods = self._draft(db, session, selection, grant)
            if revision != current.revision:
                raise DraftConflict(current)
            if not set(residents) <= periods.keys():
                raise PermissionError("Refresh the resident roster.")
            entries = [(ref, periods[ref].start.isoformat()) for ref in residents]
            self._write_draft(db, grant, session._actor, entries)
            updated, _ = self._draft(db, session, selection, grant)
            self._check(session, selection, grant, periods)
            return updated

    @staticmethod
    def _submitted(db, grant, actor, revision):
        return db.execute("SELECT 1 FROM facility_submissions WHERE practice=? AND organization=? AND site=? "
                          "AND revision=? AND actor=? AND grant_id=?",
                          (*_scope(grant), revision, actor, grant.id)).fetchone() is not None

    def submit_draft(self, session, selection, *, revision, expected_minutes=None):
        """Consume a reviewed draft once. A retry returns the current authorized queue."""
        grant = self._grant(session, selection)
        _references(revision)
        periods = self._draft_periods(session, selection, grant, revision)
        if periods is None:
            return self.current(session, selection)
        return self._submit(session, selection, grant, periods, revision, expected_minutes=expected_minutes)

    def _draft_periods(self, session, selection, grant, revision):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN")
            if self._submitted(db, grant, session._actor, revision):
                return None
            current, roster = self._draft(db, session, selection, grant)
            if current.revision != revision or current.needs_review:
                raise DraftConflict(current)
            if not current.residents:
                raise ValueError("Select at least one resident.")
            return {ref: roster[ref] for ref in current.residents}

    def submit(self, session, selection, residents, *, empty_revision=None, expected_minutes=None):
        """Create all selected requests together. Duplicate shifts share a single need."""
        grant = self._grant(session, selection)
        if type(residents) is not tuple or not residents or len(set(residents)) != len(residents):
            raise ValueError("Select distinct residents.")
        _references(*residents)
        if empty_revision is not None:
            _references(empty_revision)
        return self._submit(session, selection, grant, self._periods(grant, residents),
                            empty_revision=empty_revision, expected_minutes=expected_minutes)

    def _submit(self, session, selection, grant, periods, revision=None, *, empty_revision=None,
                expected_minutes=None):
        # Resolve outside the write transaction. Compare the draft again under the lock.
        needs = []
        for resident, period in periods.items():
            self._check(session, selection, grant, {resident: period})
            needs.append(self.resolve(period))
        # A host preview is only a precondition. It cannot supply or override duration.
        if expected_minutes is not None:
            actual = {need.patient: need.minutes for need in needs if type(need) is Need}
            if actual != expected_minutes:
                self._check(session, selection, grant, periods)
                raise DurationChanged("Review the current minutes before submitting.")
        self._commit(session, selection, grant, periods, revision, needs, empty_revision)
        # Close both initial and replay transactions before reading fresh demand.
        self._check(session, selection, grant, periods)
        return self.current(session, selection)

    def _commit(self, session, selection, grant, periods, revision, needs, empty_revision):
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check(session, selection, grant, periods)
            if empty_revision is not None:
                current, _ = self._draft(db, session, selection, grant)
                if current.revision != empty_revision or current.needs_review or current.residents:
                    raise DraftConflict(current)
            if revision is not None:
                if self._submitted(db, grant, session._actor, revision):
                    return
                current, _ = self._draft(db, session, selection, grant)
                if revision != current.revision or current.needs_review:
                    raise DraftConflict(current)
                db.execute("INSERT INTO facility_submissions VALUES(?,?,?,?,?,?)",
                           (*_scope(grant), revision, session._actor, grant.id))
                self._write_draft(db, grant, session._actor, [])
            created = self.roster._clock().isoformat()
            for period, need in zip(periods.values(), needs):
                self._save(db, period, need, session._actor, grant, created)
            self._check(session, selection, grant, periods)

    def current(self, session, selection):
        grant = self._grant(session, selection)
        residents = self.roster.residents(session, selection)
        periods = self._periods(grant, residents)
        scope = grant.practice, grant.subject, grant.site
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("BEGIN")
            rows = []
            # Each lookup uses the unique index through admission. Sort only active
            # requests, preserving submission order even for a reordered roster.
            for resident, period in periods.items():
                rows.extend(db.execute("SELECT rowid,id,resident,reference,minutes FROM facility_requests "
                                       "WHERE practice=? AND organization=? AND site=? AND resident=? AND admission=?",
                                       (*scope, resident, period.start.isoformat())))
            requests = tuple(Request(ref, Need(patient, series, minutes))
                             for _, ref, patient, series, minutes in sorted(rows))
        self._check(session, selection, grant, periods)
        return Demand(requests)
