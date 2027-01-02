"""Dated demand for review in the synthetic host. No provider time is reserved."""

from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from secrets import token_urlsafe
import sqlite3

from open_practice.patient_portal.facility_requests import DraftConflict, DurationChanged, FacilityRequests
from open_practice.patient_portal.workflows import require
from open_practice.recurring_rounds import Pattern


PENDING = "Dated requests awaiting review"
ROUND_DAYS = (0, 2, 4)
INTERVALS = (1, 2, 4)
TWICE_WEEKLY = "monday-wednesday"


def dated_totals(visible):
    """Summarize only the occurrences returned for this site and coordinator."""
    if not visible:
        return []
    totals = {}
    for row in visible:
        visits, minutes = totals.get(row.day, (0, 0))
        totals[row.day] = visits + 1, minutes + row.minutes

    def summary(count, minutes):
        visits = "1 visit" if count == 1 else f"{count} visits"
        return f"{visits} · {minutes} patient minutes"

    total = summary(len(visible), sum(row.minutes for row in visible))
    lines = [f"Pending by date · {total} at submission. No time is reserved."]
    for day, (visits, minutes) in sorted(totals.items()):
        lines.append(f"{day:%a %b %d} · {summary(visits, minutes)}")
    return lines


def weekly_pattern(today, weekday, *, every_weeks=1):
    require(type(every_weeks) is int and every_weeks in INTERVALS)
    if weekday == TWICE_WEEKLY:
        require(every_weeks == 1)
        return Pattern(today, (0, 2), count=6, min_days=2)
    require(type(weekday) is int and weekday in ROUND_DAYS)
    return Pattern(today, (weekday,), count=3, every_weeks=every_weeks)


def request_days(today, weekday):
    return sorted({day for interval in INTERVALS
                   for day in weekly_pattern(today, weekday, every_weeks=interval).dates()})


def _covered(period, day, minutes, expires=None):
    """A request needs room for the visit, without reserving a specific start."""
    start = datetime.combine(day, time(9), timezone.utc)
    end = start + timedelta(minutes=minutes)
    return (period.contains(start) and (period.end is None or end <= period.end)
            and (expires is None or end <= expires))


@dataclass(frozen=True)
class Occurrence:
    resident: str
    day: date
    minutes: int
    revision: str = field(repr=False)
    destinations: tuple[date, ...] = field(default=(), repr=False, compare=False)

    def alternatives(self):
        weekday = self.day.weekday()
        require(weekday in ROUND_DAYS)
        return tuple(self.day + timedelta(days=d - weekday) for d in ROUND_DAYS if d != weekday)

    def alternate(self):
        # Retain the original Monday/Friday default for existing host callers.
        return self.alternatives()[0 if self.day.weekday() == 4 else -1]

    def move_label(self, target=None):
        return f"Move {self.resident} · {self.day:%b %d} to {target or self.alternate():%b %d}"

    def withdrawal_label(self):
        return f"Withdraw {self.resident} · {self.day:%b %d}"

    def label(self):
        mode = "On-demand" if self.day.weekday() == 4 else "Flexible"
        return f"{self.day:%a %b %d} · Resident {self.resident} · {self.minutes} min · {mode}"


class DemoRequests(FacilityRequests):
    def __init__(self, *args, initial, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial = initial
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS weekly_requests(
                    practice TEXT NOT NULL, organization TEXT NOT NULL, site TEXT NOT NULL,
                    resident TEXT NOT NULL, admission TEXT NOT NULL, day TEXT NOT NULL,
                    minutes INTEGER NOT NULL, revision TEXT NOT NULL, actor TEXT NOT NULL,
                    grant_id TEXT NOT NULL, created TEXT NOT NULL,
                    PRIMARY KEY(practice,organization,site,resident,admission,day)
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS superseded_weekly_requests(
                    practice TEXT NOT NULL, organization TEXT NOT NULL, site TEXT NOT NULL,
                    resident TEXT NOT NULL, admission TEXT NOT NULL, day TEXT NOT NULL,
                    minutes INTEGER NOT NULL, revision TEXT NOT NULL, actor TEXT NOT NULL,
                    grant_id TEXT NOT NULL, created TEXT NOT NULL, service_end TEXT NOT NULL,
                    superseded_by TEXT NOT NULL, replacement_grant TEXT NOT NULL, superseded_at TEXT NOT NULL,
                    PRIMARY KEY(practice,organization,site,resident,admission,day,revision)
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS withdrawn_weekly_requests(
                    practice TEXT NOT NULL, organization TEXT NOT NULL, site TEXT NOT NULL,
                    resident TEXT NOT NULL, admission TEXT NOT NULL, day TEXT NOT NULL,
                    minutes INTEGER NOT NULL, revision TEXT NOT NULL, requester TEXT NOT NULL,
                    original_grant TEXT NOT NULL, created TEXT NOT NULL, withdrawn_by TEXT NOT NULL,
                    grant_id TEXT NOT NULL, withdrawn_at TEXT NOT NULL,
                    PRIMARY KEY(practice,organization,site,resident,admission,day,revision)
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS weekly_request_moves(
                    practice TEXT NOT NULL, organization TEXT NOT NULL, site TEXT NOT NULL,
                    resident TEXT NOT NULL, admission TEXT NOT NULL, minutes INTEGER NOT NULL,
                    original_day TEXT NOT NULL, original_revision TEXT NOT NULL, new_day TEXT NOT NULL,
                    new_revision TEXT PRIMARY KEY, moved_by TEXT NOT NULL, grant_id TEXT NOT NULL,
                    moved_at TEXT NOT NULL
                )
            """)

    def move_weekly(self, session, selection, row, target=None):
        target = row.alternate() if target is None else target
        return self._move(session, selection, (row,), target)

    def move_date(self, session, selection, rows, target):
        """Move exactly the displayed date group or keep every pending request intact."""
        require(len(rows) > 1)
        return self._move(session, selection, rows, target)

    @staticmethod
    def resident_options(rows):
        """Shift the same weekday in each week. Do not collapse multiple visits into one."""
        if len(rows) < 2 or len({r.day.weekday() for r in rows}) != 1:
            return
        for alternative in rows[0].destinations:
            offset = alternative - rows[0].day
            targets = tuple(row.day + offset for row in rows)
            if all(day in row.destinations for row, day in zip(rows, targets)):
                yield targets

    def move_resident(self, session, selection, rows, targets):
        require(len(rows) > 1 and type(targets) is tuple and len(rows) == len(targets))
        return self._move(session, selection, rows, targets, by_resident=True)

    def _move(self, session, selection, rows, target, *, by_resident=False):
        grant = self._grant(session, selection)
        session.require(selection, "coordinate")
        periods = self._periods(grant, tuple(dict.fromkeys(row.resident for row in rows)))
        targets = target if by_resident else (target,) * len(rows)
        require(all(type(d) is date and d in row.alternatives() for row, d in zip(rows, targets)))
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check(session, selection, grant, periods)
            if len(rows) > 1:
                # The write lock protects this fresh read against additions and withdrawals.
                visible, _ = self.weekly_state(session, selection)
                current = self.request_group(visible, rows[0], by_resident=by_resident)
                require(current == rows)
                if by_resident:
                    require(targets in self.resident_options(current))
                else:
                    require(all(target in row.destinations for row in current))
            now = self.roster._clock()
            for row, destination in zip(rows, targets):
                self._move_one(db, session._actor, grant, periods[row.resident], now, row, destination)
            session.require(selection, "coordinate")
            self._check(session, selection, grant, periods)
        return target

    @staticmethod
    def _move_one(db, actor, grant, period, now, row, target):
        scope = grant.practice, grant.subject, grant.site, row.resident, period.start.isoformat()
        for day in (row.day, target):
            require(datetime.combine(day, time(9), timezone.utc) >= now)
            require(_covered(period, day, row.minutes, grant.expires_at))
        revision = token_urlsafe(24)
        # Never overwrite another pending request or accept a button from an earlier move.
        changed = db.execute("UPDATE OR IGNORE weekly_requests SET day=?,revision=? WHERE practice=? "
                             "AND organization=? AND site=? AND resident=? AND admission=? AND day=? "
                             "AND minutes=? AND revision=?",
                             (target.isoformat(), revision, *scope, row.day.isoformat(), row.minutes, row.revision))
        require(changed.rowcount == 1)
        recorded = db.execute("INSERT INTO weekly_request_moves VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              (*scope, row.minutes, row.day.isoformat(), row.revision, target.isoformat(), revision,
                               actor, grant.id, now.isoformat()))
        require(recorded.rowcount == 1)

    def withdraw_weekly(self, session, selection, row):
        self._withdraw(session, selection, (row,))

    def withdraw_date(self, session, selection, rows):
        require(len(rows) > 1)
        self._withdraw(session, selection, rows)

    def withdraw_resident(self, session, selection, rows):
        """Archive the reviewed dates for this resident within the selected coordinator's scope."""
        require(len(rows) > 1)
        self._withdraw(session, selection, rows, by_resident=True)

    @staticmethod
    def request_group(visible, anchor, *, by_resident):
        if by_resident:
            return tuple(item for item in visible if item.resident == anchor.resident)
        return tuple(item for item in visible if item.day == anchor.day)

    def _withdraw(self, session, selection, rows, *, by_resident=False):
        grant = self._grant(session, selection)
        session.require(selection, "coordinate")
        periods = self._periods(grant, tuple(dict.fromkeys(row.resident for row in rows)))
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check(session, selection, grant, periods)
            if len(rows) > 1:
                visible, _ = self.weekly_state(session, selection)
                require(rows == self.request_group(visible, rows[0], by_resident=by_resident))
            actor = session._actor, grant.id, self.roster._clock().isoformat()
            for row in rows:
                self._withdraw_one(db, actor, grant, periods[row.resident], row)
            session.require(selection, "coordinate")
            self._check(session, selection, grant, periods)

    @staticmethod
    def _withdraw_one(db, actor, grant, period, row):
        require(_covered(period, row.day, row.minutes, grant.expires_at))
        key = (grant.practice, grant.subject, grant.site, row.resident, period.start.isoformat(),
               row.day.isoformat(), row.minutes, row.revision)
        where = ("WHERE practice=? AND organization=? AND site=? AND resident=? AND admission=? "
                 "AND day=? AND minutes=? AND revision=?")
        moved = db.execute("INSERT INTO withdrawn_weekly_requests "
                           "SELECT practice,organization,site,resident,admission,day,minutes,revision,"
                           "actor,grant_id,created,?,?,? FROM weekly_requests " + where, actor + key)
        require(moved.rowcount == 1)
        require(db.execute("DELETE FROM weekly_requests " + where, key).rowcount == 1)

    def seeded(self, db, period):
        """Only the original demo admission owns an undated request from the seed table."""
        return period.start == self.initial and db.execute(
            "SELECT 1 FROM demand WHERE resident=?", (period.resident,)).fetchone() is not None

    @staticmethod
    def _supersede_outside_service(db, period, actor, grant, created):
        """Keep invalidated dates as history in the replacement's write transaction."""
        key = (period.practice, period.organization, period.site, period.resident, period.start.isoformat())
        where = "WHERE practice=? AND organization=? AND site=? AND resident=? AND admission=?"
        rows = db.execute("SELECT day,minutes FROM weekly_requests " + where, key).fetchall()
        if not rows:
            return
        # A valid request hidden by the coordinator's own expiry still blocks duplicates.
        require(not any(_covered(period, date.fromisoformat(day), minutes) for day, minutes in rows))
        require(period.end is not None)
        db.execute("INSERT INTO superseded_weekly_requests "
                   "SELECT practice,organization,site,resident,admission,day,minutes,revision,actor,grant_id,created,"
                   "?,?,?,? FROM weekly_requests " + where, (period.end.isoformat(), actor, grant.id, created, *key))
        require(db.execute("DELETE FROM weekly_requests " + where, key).rowcount == len(rows))

    @staticmethod
    def _save(db, period, need, actor, grant, created):
        DemoRequests._supersede_outside_service(db, period, actor, grant, created)
        FacilityRequests._save(db, period, need, actor, grant, created)

    def request_dates(self, session, selection, draft, minutes):
        """Offer only dates in scope for every selected resident, independent of provider capacity."""
        grant = self._grant(session, selection)
        session.require(selection, "coordinate")
        periods = self._periods(grant, draft.residents)
        now = self.roster._clock()
        dates = {day for weekday in ROUND_DAYS for day in request_days(now.date(), weekday)
                 if datetime.combine(day, time(9), timezone.utc) >= now
                 and all(_covered(period, day, minutes[ref], grant.expires_at) for ref, period in periods.items())}
        self._check(session, selection, grant, periods)
        return dates

    def additional_dates(self, session, selection, rows):
        """Offer one more date for this admission, excluding all pending dates."""
        grant = self._grant(session, selection)
        require(rows)
        ref = rows[0].resident
        visible, _ = self.weekly_state(session, selection)
        if self.request_group(visible, rows[0], by_resident=True) != rows:
            return None, ()
        periods = self._periods(grant, (ref,))
        period = periods[ref]
        need = self.resolve(period)
        require(need.patient == ref and need.reference == "follow-up")
        if not need.minutes:
            return None, ()
        # Shorter estimates can fit dates that still have an older, now hidden request.
        key = (grant.practice, grant.subject, grant.site, ref, period.start.isoformat())
        with closing(sqlite3.connect(self.database)) as db:
            stored = db.execute("SELECT day FROM weekly_requests WHERE practice=? AND organization=? "
                                "AND site=? AND resident=? AND admission=?", key)
            occupied = {date.fromisoformat(day) for day, in stored}
        now = self.roster._clock()
        dates = sorted(day for weekday in ROUND_DAYS for day in request_days(now.date(), weekday)
                       if day not in occupied and datetime.combine(day, time(9), timezone.utc) >= now
                       and _covered(period, day, need.minutes, grant.expires_at))
        session.require(selection, "coordinate")
        self._check(session, selection, grant, periods)
        return need.minutes, tuple(dates)

    def add_date(self, session, selection, rows, target, minutes):
        """Append one reviewed request without moving prior dates or consuming a shared draft."""
        grant = self._grant(session, selection)
        require(rows and type(target) is date and type(minutes) is int and minutes > 0)
        ref = rows[0].resident
        periods = self._periods(grant, (ref,))
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current, choices = self.additional_dates(session, selection, rows)
            require(minutes == current and target in choices)
            period = periods[ref]
            key = (grant.practice, grant.subject, grant.site, ref, period.start.isoformat())
            undated = db.execute("SELECT 1 FROM facility_requests WHERE practice=? AND organization=? "
                                 "AND site=? AND resident=? AND admission=?", key)
            require(undated.fetchone() is None and not self.seeded(db, period))
            now = self.roster._clock()
            require(datetime.combine(target, time(9), timezone.utc) >= now)
            entry = (*key, target.isoformat(), minutes, token_urlsafe(24), session._actor, grant.id, now.isoformat())
            result = db.execute("INSERT OR IGNORE INTO weekly_requests VALUES(?,?,?,?,?,?,?,?,?,?,?)", entry)
            require(result.rowcount == 1)
            session.require(selection, "coordinate")
            self._check(session, selection, grant, periods)

    def submit_weekly(self, session, selection, draft, weekday, expected, *, single_date=None, every_weeks=1):
        """Consume one reviewed draft, or leave the entire selection untouched."""
        grant = self._grant(session, selection)
        session.require(selection, "coordinate")
        require(draft.residents and not draft.needs_review)
        scope = grant.practice, grant.subject, grant.site
        periods = self._periods(grant, draft.residents)
        now = self.roster._clock()
        dates = weekly_pattern(now.date(), weekday, every_weeks=every_weeks).dates()
        if single_date is not None:
            require(every_weeks == 1)
            require(weekday != TWICE_WEEKLY and type(single_date) is date)
            require(single_date in request_days(now.date(), weekday))
            dates = (single_date,)
        require(datetime.combine(dates[0], time(9), timezone.utc) >= now)
        entries = []
        for ref, period in periods.items():
            self._check(session, selection, grant, periods)
            need = self.resolve(period)
            require(need.patient == ref and need.reference == "follow-up" and need.minutes is not None)
            if expected.get(ref) != need.minutes:
                raise DurationChanged("Review current visit lengths.")
            for day in dates:
                require(_covered(period, day, need.minutes, grant.expires_at))
                entries.append((*scope, ref, period.start.isoformat(), day.isoformat(), need.minutes,
                                draft.revision, session._actor, grant.id, now.isoformat()))
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current, _ = self._draft(db, session, selection, grant)
            if current != draft:
                raise DraftConflict(current)
            self._check(session, selection, grant, periods)
            for ref, period in periods.items():
                key = (*scope, ref, period.start.isoformat())
                existing = db.execute("SELECT 1 FROM facility_requests WHERE practice=? AND organization=? "
                                      "AND site=? AND resident=? AND admission=?", key)
                require(existing.fetchone() is None and not self.seeded(db, period))
                self._supersede_outside_service(db, period, session._actor, grant, now.isoformat())
            db.executemany("INSERT INTO weekly_requests VALUES(?,?,?,?,?,?,?,?,?,?,?)", entries)
            self._write_draft(db, grant, session._actor, [])
            session.require(selection, "coordinate")
            self._check(session, selection, grant, periods)

    def _pending(self, scope, periods):
        with closing(sqlite3.connect(self.database)) as db:
            rows = db.execute("SELECT resident,admission,day,minutes,revision FROM weekly_requests "
                              "WHERE practice=? AND organization=? AND site=? ORDER BY day,resident", scope)
            result = []
            for ref, admission, value, minutes, revision in rows:
                period = periods.get(ref)
                day = date.fromisoformat(value)
                if period and period.start.isoformat() == admission and _covered(period, day, minutes):
                    result.append(Occurrence(ref, day, minutes, revision))
            return tuple(result)

    def weekly_state(self, session, selection):
        grant = self._grant(session, selection)
        session.require(selection, "coordinate")
        periods = self._periods(grant, self.roster.residents(session, selection))
        rows = self._pending((grant.practice, grant.subject, grant.site), periods)
        existing = {(row.resident, row.day) for row in rows}
        now = self.roster._clock()

        def can_move(row, target):
            return ((row.resident, target) not in existing
                    and datetime.combine(min(row.day, target), time(9), timezone.utc) >= now
                    and _covered(periods[row.resident], target, row.minutes, grant.expires_at))

        def moves(row):
            return tuple(day for day in row.alternatives() if can_move(row, day))

        visible = tuple(replace(row, destinations=moves(row)) for row in rows
                        if _covered(periods[row.resident], row.day, row.minutes, grant.expires_at))
        self._check(session, selection, grant, periods)
        session.require(selection, "coordinate")
        return visible, {row.resident for row in rows}

    def for_review(self, planner, practice, rosters, names):
        return [f"{names[site]} · {row.label()}" for site, row, _ in self.review_rows(planner, practice, rosters)]

    def review_rows(self, planner, practice, rosters):
        require(planner.practice.requests is self and planner.check("schedule") and planner.check("review"))
        result = []
        for site, residents in rosters.items():
            scope = practice, "group-" + site, site
            periods = self.roster.active_periods(*scope, residents)
            for row in self._pending(scope, periods):
                result.append((site, row, periods[row.resident]))
            require(periods == self.roster.active_periods(*scope, residents))
        require(planner.check("schedule") and planner.check("review"))
        return result
