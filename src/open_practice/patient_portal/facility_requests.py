"""Site-bound, invitation-independent rounds requests in the isolated SQL host.

Only roster selections travel from the facility. The owner resolves stable
need references and scheduling minutes. No provider, date or reservation is
needed to submit. Never load clinical details or use a previous admission.
"""

from contextlib import closing
from dataclasses import dataclass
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

    def submit(self, session, selection, residents):
        """Create all selected requests together. Duplicate shifts share a single need."""
        grant = self._grant(session, selection)
        if type(residents) is not tuple or not residents or len(set(residents)) != len(residents):
            raise ValueError("Select distinct residents.")
        _references(*residents)
        periods = self._periods(grant, residents)
        needs = []
        for resident, period in periods.items():
            self._check(session, selection, grant, {resident: period})
            needs.append(self.resolve(period))
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check(session, selection, grant, periods)
            created = self.roster._clock().isoformat()
            for period, need in zip(periods.values(), needs):
                self._save(db, period, need, session._actor, grant, created)
            self._check(session, selection, grant, periods)
        self._check(session, selection, grant, periods)
        return self.current(session, selection)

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
