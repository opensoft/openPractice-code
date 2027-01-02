"""One local synthetic practice. No credentials, email delivery or real identities."""

from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3

from open_practice.group_scheduling import Need, Visit
from open_practice.rebalance import WeekInputs
from open_practice.reviewed_timings import ReviewedTimings
from open_practice.rounds_simulator import Block, Visit as RoundVisit
from weekly_requests import DemoRequests
from open_practice.patient_portal.accounts import Member, PortalAccounts
from open_practice.patient_portal.family_intake import Answers, family_forms
from open_practice.patient_portal.identity import Keycloak
from open_practice.patient_portal.registry_family_access import FamilyAccess
from open_practice.patient_portal.registry_family_booking import FamilyBooking, SearchWindow, _chains, _day
from open_practice.patient_portal.roster import FacilityRoster, ServicePeriod
from open_practice.patient_portal.workflows import Held, Portal, SCHEMA, current_reservation, require

NOW = datetime(2027, 1, 4, 8, tzinfo=timezone.utc)
PRACTICE = "Cedar Grove"
OFFICE = "West"
IDP = Keycloak("https://identity.invalid/realms/demo", "synthetic-portal")
ACCESS = FamilyAccess(PRACTICE, OFFICE)
FAMILIES = {"maya": ("Maya", "Nia", "Eli", "Theo"), "lea": ("Lea", "Jo", "Finn", "Liv")}
NAMES = {n.lower(): n for family in FAMILIES.values() for n in family}
SITES = {"N1": "Willow Court", "N2": "Oak Terrace", "S1": "Pine House", "S2": "River Grove"}
ROSTERS = {site: tuple(f"{site}-{i}" for i in range(1, 5)) for site in SITES}


PERIODS = {"Morning": (0, 720), "Afternoon": (720, 1440)}
CLINIC_HOURS = {"Dr. Aspen": 9, "Dr. Lake": 14}
DAYS = tuple(NOW.replace(day=day, hour=0) for day in (5, 6, 7, 8))


@dataclass(frozen=True)
class FamilyFilter:
    """Only the host's published demo days and providers can become search criteria."""
    day: datetime | None = None
    provider: str | None = None
    period: str | None = None
    through: datetime | None = None

    def __post_init__(self):
        require(self.period in (None, *PERIODS))
        require(self.provider in (None, *CLINIC_HOURS))
        for endpoint in (self.day, self.through):
            if endpoint is not None:
                require(type(endpoint) is datetime and endpoint.tzinfo is timezone.utc and endpoint in DAYS)
        if self.through is not None:
            require(self.day is not None and self.through > self.day)

    def window(self):
        start = self.day or DAYS[0]
        end = (self.through or self.day or DAYS[-1]) + timedelta(days=1)
        return SearchWindow(int(start.timestamp()), int(end.timestamp()), provider=self.provider,
                            daily_utc_minutes=PERIODS.get(self.period))

    def summary(self):
        day = self.day.strftime("%a, %b %-d") if self.day else "Any day"
        if self.through:
            day += self.through.strftime(" through %a, %b %-d")
        label = f"{day} · {self.provider or 'Any provider'}"
        return f"{label} · {self.period} UTC" if self.period else label

    def choices(self):
        yield "Find appointments", self
        for period in (*PERIODS, None):
            if period != self.period:
                yield period or "Any time", replace(self, period=period)
        for name in (*CLINIC_HOURS, None):
            if name != self.provider:
                yield name or "Any provider", replace(self, provider=name)
        for day in (*DAYS, None):
            if day != self.day or self.through:
                yield day.strftime("%a, %b %-d") if day else "Any day", replace(self, day=day, through=None)
        if self.day:
            for end in DAYS:
                if end > self.day and end != self.through:
                    yield end.strftime("Through %a, %b %-d"), replace(self, through=end)


def duration(ref):
    return 30 if ref in FAMILIES else 20


def selected(values, options):
    require(values and len(set(values)) == len(values) and set(values) <= set(options))
    return tuple(x for x in options if x in values)


def clock():
    return int(NOW.timestamp())


class Practice:
    def __init__(self, directory, *, display_name=PRACTICE):
        # Display branding never changes the synthetic practice key, grants or records.
        require(isinstance(display_name, str) and 0 < len(display_name.strip()) <= 60)
        self.display_name = display_name.strip()
        self.path = Path(directory) / "practice.sqlite"
        with self.connection() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                self.seed(db)
            require(db.execute("PRAGMA user_version").fetchone()[0] == 1)
            ACCESS.install(db)  # Apply additive intake columns to previously saved rehearsals.
            db.execute("CREATE TABLE IF NOT EXISTS renewal_source("
                       "receipt TEXT PRIMARY KEY REFERENCES family_intake(receipt), "
                       "prior_grant TEXT NOT NULL REFERENCES family_access(id))")
            db.execute("""
                CREATE TABLE IF NOT EXISTS friday_coverage(
                    revision INTEGER PRIMARY KEY AUTOINCREMENT, practice TEXT NOT NULL, provider TEXT NOT NULL,
                    day TEXT NOT NULL, minutes INTEGER NOT NULL CHECK(minutes IN (0,60,120)),
                    actor TEXT NOT NULL, created TEXT NOT NULL
                )
            """)
        self.accounts = PortalAccounts(clock=lambda: NOW)
        self.roster = FacilityRoster(clock=lambda: NOW)
        self.booking = FamilyBooking(self.accounts, PRACTICE, OFFICE)
        # Independent, synthetic permission for the staff planner and this provider only.
        self.home_permissions = {("planner", "Dr. Choi")}
        actor = IDP.actor(self.principal("maya"))
        self.accounts.add_login(actor, PRACTICE, "staff", "planner", evidence="demo-planner",
                                operations=("schedule", "conduct_rounds", "review"))
        for site, residents in ROSTERS.items():
            org = "group-" + site
            self.accounts.add_login(actor, PRACTICE, "facility", org, site=site,
                                    evidence="membership-" + site, operations=("roster", "coordinate", "schedule"))
            for resident in residents:
                self.roster.admit("admit-" + resident, ServicePeriod(PRACTICE, org, site, resident, NOW))

        self.requests = DemoRequests(self.path, self.accounts, self.roster, resolve=self._need, initial=NOW)

    def forecast(self, site, residents):
        """Use the same reviewed contact history for roster display and submitted minutes."""
        store = ReviewedTimings(self.path, PRACTICE, authorize=lambda a, p, op: (
            a == "planner" and p == PRACTICE and op == "forecast"))
        visits = tuple(RoundVisit(r, site, 15) for r in residents)
        block = Block("Dr. Choi", 180, "office", "office", frozenset((site,)))
        data = WeekInputs(block, block, visits, {}, {}, ((site,), ()), revision=1)
        inputs = store.week("planner", PRACTICE, NOW.date(), data, period="morning",
                            contacts={r: ("contact", r, "follow-up") for r in residents})
        return inputs.visits

    def _need(self, period):
        visit, = self.forecast(period.site, (period.resident,))
        return Need(visit.id, "follow-up", visit.minutes)

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.create_function("portal_now", 0, clock)
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    @contextmanager
    def command(self):
        with self.connection() as db:
            def no_delivery(*_):
                raise PermissionError("No external delivery in the demo.")
            owner = Portal(db, clock, no_delivery, registry_email=None, keycloak=IDP)
            with owner.command() as api:
                yield api

    def seed(self, db):
        db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        FamilyBooking.install(db)
        db.execute("CREATE TABLE logins (id TEXT PRIMARY KEY)")
        db.execute("INSERT INTO logins VALUES ('maya')")
        db.execute("CREATE TABLE demand (resident TEXT PRIMARY KEY)")
        db.executemany("INSERT INTO demand VALUES (?)", [(refs[0],) for refs in ROSTERS.values()])
        db.execute("""CREATE TABLE comparisons (
            calendar INTEGER, timings INTEGER, trigger TEXT, result TEXT, status TEXT,
            PRIMARY KEY (calendar, timings))""")
        db.execute("INSERT INTO practices VALUES (?,1,'demo')", (PRACTICE,))
        for actor, right in [("registry", "review_intake"), ("reviewer", "review_representation")]:
            db.execute("INSERT INTO grants VALUES(?,?,?,?)", (actor, PRACTICE, OFFICE, right))
        # Each published block has a 30-minute adult slot and three child slots.
        for provider, hour in CLINIC_HOURS.items():
            db.execute("INSERT INTO clinicians VALUES (?,?,1,1,1)", (PRACTICE, provider))
            for day in DAYS:
                start = int(day.replace(hour=hour).timestamp())
                for minutes in (30, 20, 20, 20):
                    end = start + minutes * 60
                    db.execute("INSERT INTO slots VALUES (?,?,?,?,?,?,?,'UTC',1,0,?,'Demo',1)",
                               (str(start), PRACTICE, OFFICE, provider, "West clinic", start, end, start-3600))
                    start = end
        db.execute("PRAGMA user_version=1")

    def registered(self, who):
        with self.connection() as db:
            return db.execute("SELECT 1 FROM logins WHERE id=?", (who,)).fetchone() is not None

    def verify(self):
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO logins VALUES ('lea')")

    def principal(self, who):
        require(who in FAMILIES and self.registered(who))
        return IDP._verified_subject("fixture-" + who)

    def login(self, who):
        return ACCESS.session(self.accounts, self.principal(who), self.command, self.connection)

    def intake(self, who):
        actor = IDP.actor(self.principal(who))
        with self.connection() as db:
            return {json.loads(r["form"])["ref"]: r for r in db.execute(
                "SELECT i.form,i.receipt,i.patient,a.id,i.actor,a.revoked,a.closed_by, "
                "EXISTS(SELECT 1 FROM retired_matches r WHERE r.receipt=i.receipt) AS retired "
                "FROM family_intake i "
                "LEFT JOIN family_access a ON i.receipt=a.receipt WHERE i.actor=? AND i.practice=? "
                "AND i.office=? AND i.purpose='register' AND i.withdrawn IS NULL ORDER BY i.rowid",
                (actor, PRACTICE, OFFICE))}

    def pending(self, who):
        return {ref: row["receipt"] for ref, row in self.intake(who).items() if row["id"] is None}

    def available(self, who):
        current = self.intake(who)
        return [n.lower() for n in FAMILIES[who] if n.lower() not in current]

    def renewable(self, who):
        # Use only this login's own latest submitted forms. A registry retirement
        # or a pending review cannot start this synthetic renewal path.
        household = {name.lower() for name in FAMILIES[who]}
        return {ref: row["id"] for ref, row in self.intake(who).items()
                if ref in household and not row["retired"]
                and row["revoked"] is not None and row["closed_by"] == "reviewer"}

    def request_review(self, who, session, ref, previous, revision):
        """Request a fresh match and representation decision without restoring the old grant."""
        require(session._store is self.accounts)
        principal = self.principal(who)
        with self.command() as api, self.accounts._lock:
            session._check_session()
            actor = api.identity_key(principal)
            require(actor == session._actor and previous and self.renewable(who).get(ref) == previous)
            require(self.registration_revision(who) == revision)
            member = Member(ref, "self" if ref == who else "dependent")
            forms = family_forms([member], defaults=Answers(contact="contact-" + who, confirmed=True))
            key = f"recheck-{previous}-{revision}"
            receipt, = ACCESS.submit(api, principal, key, forms)
            api.sql("INSERT INTO renewal_source VALUES(?,?)", receipt, previous)
            api.audit(actor, None, "registration", "requested_review")

    def registration_revision(self, who):
        actor = IDP.actor(self.principal(who))
        with self.connection() as db:
            return db.execute("SELECT count(*) FROM family_intake WHERE actor=? AND practice=? AND office=? "
                              "AND withdrawn IS NOT NULL", (actor, PRACTICE, OFFICE)).fetchone()[0]

    def register(self, who, session, refs, *, expected=None):
        refs = selected(refs, self.available(who))
        members = [Member(ref, "self" if ref == who else "dependent") for ref in refs]
        forms = family_forms(members, defaults=Answers(contact="contact-" + who, confirmed=True))
        actor = IDP.actor(self.principal(who))
        require(session._actor == actor)
        # Submitting again after withdrawal is a fresh request, never a replay.
        prior = self.registration_revision(who)
        require(expected is None or expected == prior)
        session.register_family(PRACTICE, f"family-{prior}-" + "-".join(refs), forms)

    @staticmethod
    def _match_fixture(api, actor, receipt, ref):
        # Revalidate the original match under the same write lock as the new match.
        source = api.sql("SELECT prior_grant FROM renewal_source WHERE receipt=?", receipt).fetchone()
        if source:
            api.one("SELECT 1 FROM family_access a JOIN family_intake i ON i.receipt=a.receipt "
                    "WHERE a.id=? AND a.actor=? AND a.practice=? AND a.office=? AND a.patient=? "
                    "AND a.revoked IS NOT NULL AND a.closed_by='reviewer' AND i.withdrawn IS NULL "
                    "AND NOT EXISTS (SELECT 1 FROM retired_matches r WHERE r.receipt=i.receipt)",
                    source["prior_grant"], actor, PRACTICE, OFFICE, ref)
        else:
            # A normal registration may reuse this household's withdrawn match,
            # never a retired match or a renewal missing its source grant.
            scope = actor, PRACTICE, OFFICE, ref
            require(not api.sql("SELECT 1 FROM family_access WHERE actor=? AND practice=? AND office=? "
                                "AND patient=?", *scope).fetchone())
            previous = api.sql("SELECT receipt FROM family_intake WHERE actor=? AND practice=? AND office=? "
                               "AND patient=? AND withdrawn IS NOT NULL AND purpose='register' "
                               "ORDER BY rowid DESC LIMIT 1", *scope).fetchone()
            if previous:
                require(not api.sql("SELECT 1 FROM retired_matches WHERE receipt=?", previous["receipt"]).fetchone())
            else:
                require(not api.sql("SELECT 1 FROM people WHERE id=?", ref).fetchone())
                api.sql("INSERT INTO people VALUES(?,?,?,?,1,NULL,NULL,1,1)", ref, PRACTICE, OFFICE, NAMES[ref])
        ACCESS.match(api, "registry", receipt, ref, evidence="synthetic-match-" + receipt)

    def simulate_review(self, who, stage, refs, *, expected=None):
        # Separate synthetic registry and representation staff. The portal identity
        # never supplies an actor, patient ID, grant, receipt or evidence string.
        rows = self.intake(who)
        pending = [ref for ref, row in rows.items() if row["id"] is None
                   and (row["patient"] is None) == (stage == "match")]
        with self.command() as api:
            for ref in selected(refs, pending):
                receipt = rows[ref]["receipt"]
                require(expected is None or expected.get(ref) == receipt)
                if stage == "match":
                    self._match_fixture(api, rows[ref]["actor"], receipt, ref)
                else:
                    require(stage in ("approve", "view"))
                    ACCESS.approve(api, "reviewer", receipt, evidence="synthetic-review-" + receipt,
                                   scheduling=stage == "approve", expires=clock() + 86400 * 60)

    def simulate_revocation(self, who, session, grant):
        """Act as the fixture reviewer, scoped to one active relationship of this login."""
        require(session._store is self.accounts)
        principal = self.principal(who)
        with self.command() as api, self.accounts._lock:
            require(api.identity_key(principal) == session._actor)
            require(connected(session._accounts(NOW)).get(grant.subject) == grant)
            ACCESS.revoke(api, "reviewer", grant.id)

    def search(self, who, session, refs, *, filters=FamilyFilter(), order=None, limit=10):
        require(type(filters) is FamilyFilter)
        patients = schedulable(session)
        refs = selected(refs, patients)
        if order is not None:
            require(type(order) is tuple and selected(order, patients) == refs)
            refs = order
        active = session.switch(patients[refs[0]].id)
        visits = tuple(Visit(ref, duration(ref)) for ref in refs)
        offers = self.booking.search(self.command, self.principal(who), session, active, visits,
                                     window=filters.window(), limit=limit)
        return active, offers

    def upcoming(self, session, selection, grant):
        """Read one authorized patient's confirmed visits, including individual bookings."""
        require(session._store is self.accounts and grant.kind == "patient" and grant.practice == PRACTICE)
        require(session.require(selection, "schedule") == grant)
        with self.connection() as db:
            rows = db.execute(
                "SELECT v.id AS thread,v.version,v.eligible,s.id AS slot,s.revision,s.starts,s.ends,"
                "s.clinician,s.location,s.review,s.cutoff,s.enabled FROM visits v JOIN slots s ON v.slot=s.id "
                "WHERE v.patient=? AND v.state='confirmed' AND s.practice=? AND s.office=? "
                "AND s.starts>=portal_now() ORDER BY s.starts,v.id", (grant.subject, PRACTICE, OFFICE)).fetchall()
        require(session.require(selection, "schedule") == grant)
        return rows

    @staticmethod
    def cancellable(row):
        # Only future fixture appointments with no review requirement allow immediate cancellation.
        return (row["eligible"] and row["enabled"] and row["review"] == 0
                and all(type(row[k]) is int for k in ("starts", "ends", "cutoff"))
                and row["ends"] > row["starts"] and (row["ends"] - row["starts"]) % 60 == 0
                and row["starts"] > clock() and row["cutoff"] > clock())

    def move_options(self, who, session, selection, grant, row, *, target=None, key=None):
        """Preview, or atomically accept, an exact replacement for this one appointment."""
        require((target is None) == (key is None))
        with self.command() as api:
            actor = api.identity_key(self.principal(who))
            require(actor == session._actor)
            # The owner holds the writer lock before the source and targets are read.
            current = self.upcoming(session, selection, grant)
            if row not in current or not self.cancellable(row):
                return None
            person = api.patient(grant.subject)
            require((person["practice"], person["office"]) == (PRACTICE, OFFICE))
            visit = api._visit(grant.subject, row["thread"])
            options = api._booking_choices_for(person, (visit,)).get(row["thread"], ())
            choices = tuple(s for s in options if s["review"] == 0
                            and s["ends"] - s["starts"] == row["ends"] - row["starts"])
            if target is not None:
                if target not in choices:
                    return None
                result = api._reserve(person, key, target["id"], row["thread"], row["version"],
                                      actor, "", target["revision"])
                require(result == ("confirmed", row["thread"]))
            require(session.require(selection, "schedule") == grant)
        require(session.require(selection, "schedule") == grant)
        return choices

    def family_groups(self, who, session, selection, grant, rows):
        """Read the actor's receipts once for the displayed visits. Recheck on each action."""
        require(session._store is self.accounts and grant.kind == "patient" and grant.practice == PRACTICE)
        with self.command() as api:
            actor = api.identity_key(self.principal(who))
            require(actor == session._actor and session.require(selection, "schedule") == grant)
            groups = self._groups(api, actor, session, selection, grant, rows)
        require(session.require(selection, "schedule") == grant)
        return groups

    def _groups(self, api, actor, session, selection, grant, rows):
        anchors = {r["thread"]: r for r in rows if self.cancellable(r)}
        groups = {}
        receipts = api.sql("SELECT visits FROM family_bookings WHERE practice=? AND actor=?", PRACTICE, actor)
        for receipt in receipts:
            threads = json.loads(receipt["visits"])
            if len(threads) < 2:
                continue
            for thread in anchors.keys() & set(threads):
                try:
                    groups[thread] = self._booking_members(api, session, selection, grant, anchors[thread], threads)
                except Held:
                    # An invalid sibling slot must not prevent individual appointment management.
                    require(session.require(selection, "schedule") == grant)
        return groups

    def _booking_members(self, api, session, selection, grant, anchor, threads):
        subjects = [api.one("SELECT patient FROM visits WHERE id=?", key)["patient"] for key in threads]
        if not set(subjects) <= schedulable(session).keys():
            return ()
        grants = session.require_patients(PRACTICE, subjects, "schedule", selection=selection)
        members = tuple((g, api._visit(g.subject, key)) for g, key in zip(grants, threads))
        if not any(g == grant and v["thread"] == anchor["thread"] and v["version"] == anchor["version"]
                   and v["id"] == anchor["slot"] and v["revision"] == anchor["revision"] for g, v in members):
            return ()
        if any(v["state"] != "confirmed" or not self.cancellable(v) for _, v in members):
            return ()
        first = members[0][1]
        if any(v["practice"] != PRACTICE or v["office"] != OFFICE or _day(v) != _day(first)
               or v["clinician"] != first["clinician"] or v["location"] != first["location"]
               for _, v in members):
            return ()
        if any(a["ends"] != b["starts"] for (_, a), (_, b) in zip(members, members[1:])):
            return ()
        return members

    @staticmethod
    def _replacements(api, members, patients):
        visits = tuple(Visit(g.subject, (v["ends"] - v["starts"]) // 60) for g, v in members)
        grants = tuple(g for g, _ in members)
        for offer in _chains(api, visits, patients, grants, 100):
            slots = tuple(api._published(p, choice.slot)[0] for p, choice in zip(patients, offer.choices))
            if all(s["review"] == 0 and s["ends"] - s["starts"] == v["ends"] - v["starts"]
                   for s, (_, v) in zip(slots, members)):
                yield slots

    def family_move(self, who, session, selection, grant, anchor, *, expected=None, target=None, key=None):
        """Read the current group or move every reviewed visit in one owner transaction."""
        require(session._store is self.accounts and grant.kind == "patient" and grant.practice == PRACTICE)
        require((target is None) == (key is None) and (target is None or expected))
        with self.command() as api:
            actor = api.identity_key(self.principal(who))
            require(actor == session._actor and session.require(selection, "schedule") == grant)
            groups = self._groups(api, actor, session, selection, grant, (anchor,))
            members = groups.get(anchor["thread"])
            if not members or (expected is not None and expected != members):
                return (), ()
            people = [api.patient(g.subject) for g, _ in members]
            choices = () if expected is None else tuple(self._replacements(api, members, people))
            if target is not None:
                if target not in choices:
                    return (), ()
                for person, (_, old), new in zip(people, members, target):
                    result = api._reserve(person, key, new["id"], old["thread"], old["version"],
                                          actor, "", new["revision"])
                    require(result == ("confirmed", old["thread"]))
                # Check the full block before committing even if a write was silently ignored.
                for (member, old), new in zip(members, target):
                    moved = api._visit(member.subject, old["thread"])
                    require(current_reservation(moved, new["id"], old["version"] + 1, new["revision"]))
            subjects = [g.subject for g, _ in members]
            grants = tuple(g for g, _ in members)
            require(session.require_patients(PRACTICE, subjects, "schedule", selection=selection) == grants)
        require(session.require_patients(PRACTICE, subjects, "schedule", selection=selection) == grants)
        return members, choices

    def cancel_family(self, who, session, selection, grant, anchor, *, expected, key, selected=None):
        """Cancel the selected visits only if the complete booking still matches."""
        require(session._store is self.accounts and grant.kind == "patient" and grant.practice == PRACTICE)
        require(expected and any(g == grant and v["thread"] == anchor["thread"] for g, v in expected))
        subjects = [g.subject for g, _ in expected]
        grants = tuple(g for g, _ in expected)

        if selected is None:
            selected = subjects
        chosen = tuple((g, v) for g, v in expected if g.subject in selected)
        require(chosen and len(chosen) == len(selected) == len(set(selected)))

        def authorized():
            return session.require_patients(PRACTICE, subjects, "schedule", selection=selection) == grants

        with self.command() as api:
            actor = api.identity_key(self.principal(who))
            require(actor == session._actor and session.require(selection, "schedule") == grant)
            snapshot = tuple((g.id, g.subject, v["thread"], v["version"], v["id"], v["revision"])
                             for g, v in expected)
            command = ("cancel-family", actor, grant.id, snapshot)
            if chosen != expected:
                command += (tuple(g.subject for g, _ in chosen),)
            intent = repr(command)
            previous = [api._retry(p, key, intent) for p in subjects]
            if not any(previous):
                groups = self._groups(api, actor, session, selection, grant, (anchor,))
                if groups.get(anchor["thread"]) != expected:
                    return False
                for g, old in chosen:
                    person = api.patient(g.subject)
                    require((person["practice"], person["office"]) == (PRACTICE, OFFICE))
                    api._finish(g.subject, old["thread"], actor, "requested")
                    api.sql("INSERT INTO commands VALUES(?,?,?,?,?)",
                            g.subject, key, intent, "cancelled", old["thread"])
                for g, old in expected:
                    if g.subject not in selected:
                        require(api._visit(g.subject, old["thread"]) == old)
            require(authorized())
            for g, old in chosen:
                require(api._retry(g.subject, key, intent) == ("cancelled", old["thread"]))
                receipt = api.one("SELECT actor,reason,disposition FROM cancellations WHERE visit=?", old["thread"])
                require(tuple(receipt) == (actor, "requested", "no_fee"))
                visit = api._visit(g.subject, old["thread"])
                require(visit["state"] == "cancelled" and visit["id"] == old["id"]
                        and visit["version"] == old["version"] + 1)
        require(authorized())
        return True

    def cancel_visit(self, who, session, selection, grant, row, key):
        """Retire one reviewed fixture appointment using the owner's transaction and audit."""
        require(session._store is self.accounts and grant.kind == "patient" and grant.practice == PRACTICE)
        patient, thread = grant.subject, row["thread"]
        with self.command() as api:
            actor = api.identity_key(self.principal(who))
            require(actor == session._actor and session.require(selection, "schedule") == grant)
            person = api.patient(patient)
            require((person["practice"], person["office"]) == (PRACTICE, OFFICE))
            intent = repr(("family-cancel", actor, grant.id, thread, row["version"], row["slot"], row["revision"]))
            previous = api._retry(patient, key, intent)
            visit = api._visit(patient, thread)
            if previous:
                require(previous == ("cancelled", thread) and visit["state"] == "cancelled")
            else:
                require(visit["state"] == "confirmed" and visit["id"] == row["slot"])
                reviewed = ("version", "revision", "starts", "ends", "clinician", "location", "cutoff")
                require(all(visit[k] == row[k] for k in reviewed))
                require(self.cancellable(row) and self.cancellable(visit))
                api._finish(patient, thread, actor, "requested")
                api.sql("INSERT INTO commands VALUES(?,?,?,?,?)", patient, key, intent, "cancelled", thread)
            require(session.require(selection, "schedule") == grant)
        require(session.require(selection, "schedule") == grant)

    def appointments(self, session):
        require(session._store is self.accounts)
        patients = schedulable(session)
        with self.connection() as db:
            return [r for r in db.execute(
                "SELECT v.patient,s.starts,s.ends,s.clinician,s.location FROM visits v "
                "JOIN slots s ON s.id=v.slot WHERE v.state='confirmed' ORDER BY s.starts")
                    if r["patient"] in patients]


def connected(grants):
    current = {g.subject: g for g in grants
               if g.kind == "patient" and g.practice == PRACTICE and "view" in g.operations}
    return {ref: current[ref] for ref in NAMES if ref in current}


def schedulable(session):
    return {ref: g for ref, g in connected(session.my_accounts()).items() if "schedule" in g.operations}


def select_role(session, kind, site=None):
    match = next((g for g in session.my_accounts() if g.kind == kind and g.site == site), None)
    if match is None:
        raise PermissionError
    return session.switch(match.id)
