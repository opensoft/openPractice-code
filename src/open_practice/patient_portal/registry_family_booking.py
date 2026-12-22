"""Search and transactional confirmation of consecutive portal offers.

The trusted host owns the account store, practice, office and command scope.
No HTTP route. Install the receipt table only in an isolated synthetic site.
Existing Session Desk publication and capacity rules still apply per visit.
"""

from dataclasses import asdict, dataclass
from datetime import datetime
from hashlib import sha256
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..group_scheduling import Visit
from .accounts import PortalSession, _references
from .workflows import Held, SlotTaken, current_reservation, digest, opaque, require


@dataclass(frozen=True, repr=False)
class Choice:
    patient: str
    grant: str
    slot: str
    revision: int

    def __post_init__(self):
        _references(self.patient, self.grant, self.slot)
        require(type(self.revision) is int and self.revision > 0)


@dataclass(frozen=True, repr=False)
class FamilyOffer:
    """Keep choices on the server for confirmation. Display only the summary."""
    starts: int
    ends: int
    zone: str
    clinician: str
    location: str
    choices: tuple[Choice, ...]


def _day(offer):
    try:
        zone = ZoneInfo(offer["zone"])
        start, end = (datetime.fromtimestamp(offer[key], zone) for key in ("starts", "ends"))
    except (OverflowError, OSError, TypeError, ValueError, ZoneInfoNotFoundError) as exc:
        raise Held() from exc
    require(start.utcoffset() == end.utcoffset())
    require(all(t.replace(fold=0).utcoffset() == t.replace(fold=1).utcoffset() for t in (start, end)))
    require(start.date() == end.date() or end.time() == datetime.min.time()
            and end.date().toordinal() == start.date().toordinal() + 1)
    return start.date()


def _resource(api, offer):
    if api.schedule is None:
        return offer["clinician"], offer["location"]
    # Never group installed slots by matching display labels.
    publication = api.schedule.publications.get(offer["id"])
    require(publication is not None)
    return publication.provider_id, publication.location_id, publication.mode


@dataclass(frozen=True)
class SearchWindow:
    """Optional owner-time bounds in epoch seconds and native scheduling preferences."""
    start: int
    end: int
    provider: str | None = None
    location: str | None = None
    daily_utc_minutes: tuple[int, int] | None = None

    def __post_init__(self):
        require(type(self.start) is int and type(self.end) is int and self.start < self.end)
        _references(*(ref for ref in (self.provider, self.location) if ref is not None))

        bounds = self.daily_utc_minutes
        if bounds is not None:
            require(type(bounds) is tuple and len(bounds) == 2 and all(type(v) is int for v in bounds))
            require(0 <= bounds[0] < bounds[1] <= 1440)

    def includes(self, row, resource):
        # Apply daily bounds to every slot before grouping and limiting offers.
        if self.daily_utc_minutes is not None:
            first, last = self.daily_utc_minutes
            midnight = row["starts"] - row["starts"] % 86400
            if row["starts"] < midnight + first * 60 or row["ends"] > midnight + last * 60:
                return False
        return (self.start <= row["starts"] and row["ends"] <= self.end
                and self.provider in (None, resource[0]) and self.location in (None, resource[1]))


def _index(api, patient, minutes, window):
    """Index candidates by identity and instant, independent of display labels."""
    offers = api._booking_choices_for(patient, ())[""]
    by_start = {}
    for row in offers:
        if row["ends"] - row["starts"] != minutes * 60:
            continue
        try:
            identity = _resource(api, row), row["zone"], _day(row)
        except Held:
            continue
        if window and not window.includes(row, identity[0]):
            continue
        # The owner orders equivalent publications by slot id.
        by_start.setdefault((identity, row["starts"]), row)
    return by_start


def _chains(api, visits, patients, grants, limit, window=None):
    indexes = [_index(api, patient, visit.minutes, window) for visit, patient in zip(visits, patients)]
    result = []
    for (identity, start), first in indexes[0].items():
        end = start
        choices = []
        for index, grant in zip(indexes, grants):
            row = index.get((identity, end))
            if row is None:
                break
            choices.append(Choice(grant.subject, grant.id, row["id"], row["revision"]))
            end = row["ends"]
        else:
            result.append(FamilyOffer(start, end, first["zone"], first["clinician"],
                                      first["location"], tuple(choices)))
            if len(result) == limit:
                break
    return tuple(result)


class FamilyBooking:
    def __init__(self, accounts, practice, office):
        _references(practice, office)
        self.accounts, self.practice, self.office = accounts, practice, office

    @staticmethod
    def install(db):
        db.execute("""
            CREATE TABLE IF NOT EXISTS family_bookings(
                practice TEXT NOT NULL, actor TEXT NOT NULL, request TEXT NOT NULL,
                intent TEXT NOT NULL, group_id TEXT NOT NULL UNIQUE, visits TEXT NOT NULL,
                PRIMARY KEY(practice, actor, request)
            )
        """)

    def _grants(self, actor, session, selection, choices):
        require(isinstance(session, PortalSession) and session._store is self.accounts and session._actor == actor)
        current = session.require(selection, "schedule")
        require(current.kind == "patient" and current.practice == self.practice)
        grants = session.require_patients(self.practice, [c.patient for c in choices], "schedule", selection=selection)
        return current.id, grants

    def _authorize(self, actor, session, selection, choices):
        selected, grants = self._grants(actor, session, selection, choices)
        require(all(g.id == c.grant for g, c in zip(grants, choices)))
        return selected

    def search(self, command, principal, session, selection, visits, *, window=None, limit=10):
        """Project ordered standard visits from trusted durations. No capacity is held."""
        _references(selection)
        require(window is None or type(window) is SearchWindow)
        require(type(limit) is int and 1 <= limit <= 100)
        require(type(visits) is tuple and visits and all(
            type(v) is Visit and v.visit_type == "standard" and not v.resources for v in visits))
        require(len({v.patient for v in visits}) == len(visits))
        with command() as api:
            actor = api.identity_key(principal)
            selected, grants = self._grants(actor, session, selection, visits)
            patients = self._patients(api, visits)
            results = _chains(api, visits, patients, grants, limit, window)
        # A registry transfer can happen before delivery without revoking a session grant.
        with command() as api:
            require(api.identity_key(principal) == actor)
            require(self._grants(actor, session, selection, visits) == (selected, grants))
            self._patients(api, visits)
        require(self._grants(actor, session, selection, visits) == (selected, grants))
        return results

    def _patients(self, api, choices):
        patients = [api.patient(c.patient) for c in choices]
        require(all((p["practice"], p["office"]) == (self.practice, self.office) for p in patients))
        return patients

    def _place(self, api, actor, patients, choices):
        group = opaque()
        resource = previous_end = None
        visits = []
        for patient, choice in zip(patients, choices):
            offers = api._published(patient, choice.slot)
            if len(offers) != 1 or offers[0]["revision"] != choice.revision:
                raise SlotTaken()
            offer = offers[0]
            identity = (_resource(api, offer), offer["zone"], _day(offer))
            if resource is not None:
                require(identity == resource and offer["starts"] == previous_end)
            resource, previous_end = identity, offer["ends"]
            # _reserve rechecks the individual offer under the owner's lock,
            # writes the same calendar and history as an individual booking.
            outcome, thread = api._reserve(patient, digest(group), choice.slot, "", 0, actor, "", choice.revision)
            require(outcome == "confirmed")
            visits.append(thread)
        return group, tuple(visits)

    def confirm(self, command, principal, session, selection, key, choices):
        """Commit as a group, then check delivery using a fresh owner transaction.

        The host supplies a reusable command factory. A delivery failure never
        reverses the group. Reconcile with the original request key on retry.
        """
        _references(key, selection)
        require(type(choices) is tuple and choices and all(type(c) is Choice for c in choices))
        require(len({c.patient for c in choices}) == len(choices))
        with command() as api:
            actor = api.identity_key(principal)
            selected = self._authorize(actor, session, selection, choices)
            intent = json.dumps([self.office, selected, [asdict(c) for c in choices]], sort_keys=True)
            fingerprint = sha256(intent.encode()).hexdigest()
            patients = self._patients(api, choices)
            scope = self.practice, actor, digest(key)
            receipt = api.sql("SELECT intent,visits FROM family_bookings "
                              "WHERE practice=? AND actor=? AND request=?", *scope).fetchone()
            if receipt is None:
                group, visits = self._place(api, actor, patients, choices)
                api.sql("INSERT INTO family_bookings VALUES(?,?,?,?,?,?)",
                        *scope, fingerprint, group, json.dumps(visits))
            else:
                require(receipt["intent"] == fingerprint)
                visits = tuple(json.loads(receipt["visits"]))
            self._authorize(actor, session, selection, choices)

        # Both first delivery and replay must use current registry scope. A
        # transfer can invalidate a visit without changing the session grants.
        with command() as api:
            require(api.identity_key(principal) == actor)
            self._authorize(actor, session, selection, choices)
            self._patients(api, choices)
            require(len(visits) == len(choices))
            for choice, thread in zip(choices, visits):
                visit = api._visit(choice.patient, thread)
                require(current_reservation(visit, choice.slot, 1, choice.revision))
        self._authorize(actor, session, selection, choices)
        return visits
