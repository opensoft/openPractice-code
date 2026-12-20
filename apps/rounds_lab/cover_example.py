"""A callout on the first Monday of Willow Court's synthetic standing rounds."""
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from uuid import uuid4

from open_practice.cover_candidates import Option, SplitOption, best_split_cover, compare_cover
from open_practice.group_scheduling import Segment
from open_practice.patient_portal.cover_review import CoverReview
from open_practice.relief_coverage import Candidate
from open_practice.rounds_eligibility import Credential
from open_practice.rounds_simulator import Block
from open_practice.rounds_travel import Drive
from open_practice.standing_cover import CoverBook
from published_example import OPERATOR, SITE

DEPARTURE = 540
MINUTES = 180
KIM = "Dr. Kim"
CHOI = "Dr. Choi"
OPTIONS = ((KIM, "north", 15, 15), (CHOI, "west", 25, 20), ("Dr. Patel", "east", 10, 10))
# Kim must return by 10:10 including buffer. Choi can depart at 9:15.
SHORT_WINDOWS = {KIM: (540, 70), CHOI: (555, 165)}
TEAM = "substitute-team"
WINDOWS = "substitute-windows"


@dataclass(frozen=True)
class Comparison:
    individuals: tuple[Option, ...] = ()
    team: SplitOption | None = None

    def choices(self):
        choices = {"substitute-" + o.provider: o.segment for o in self.individuals if o.segment}
        if self.team:
            choices[TEAM] = self.team.segments
        return choices


class DayCover:
    def __init__(self, standing):
        self.rounds = standing
        self.lab = standing.lab
        self.day = standing.start
        self.book = CoverBook(authorize=self._authorized)
        self.reassigned = False
        self.short_windows = False
        self.review = CoverReview(self.lab.store, self.lab.roster, clock=lambda: self.lab.now)
        # Another appointment overlaps Patel's outbound drive.
        self.busy = (Segment(self.day, "Dr. Patel", 15, confirmed=True, start=535),)

    def _at(self, minute):
        return datetime.combine(self.day, time.min, timezone.utc) + timedelta(minutes=minute)

    @property
    def unavailable(self):
        # A return from leave cannot reopen an already reassigned block.
        if self.reassigned:
            return self.rounds.leave | {(self.rounds.provider, self.day)}
        return self.rounds.leave

    @property
    def absent(self):
        return (self.rounds.provider, self.day) in self.unavailable

    def originals(self):
        if not self.rounds.book:
            return ()
        return tuple(r for r in self.rounds.book.bookings if r.need.day == self.day)

    def _options(self, originals, only=None):
        if not originals or not self.absent:
            return Comparison()
        providers, drives, credentials = [], [], []
        windows = SHORT_WINDOWS if self.short_windows else {}
        for provider, office, out, back in OPTIONS:
            if only and provider != only:
                continue
            start, minutes = windows.get(provider, (DEPARTURE, MINUTES))
            block = Block(provider, minutes, office, office, frozenset({SITE}), buffer=10)
            providers.append(Candidate(block, start, True))
            drives.extend((Drive(office, SITE, self.day, DEPARTURE, DEPARTURE + MINUTES, out),
                           Drive(SITE, office, self.day, DEPARTURE, DEPARTURE + MINUTES, back)))
            credentials.append(Credential(self.rounds.practice, SITE, "rounds", provider, self.day))
        inputs = (self.rounds.practice, SITE, "rounds", originals, providers, credentials, drives)
        leave, busy = frozenset(self.rounds.leave), self.busy
        singles = compare_cover(*inputs, leave=leave, busy=busy)
        if only or any(o.segment for o in singles):
            return Comparison(singles)
        return Comparison(singles, best_split_cover(*inputs, leave=leave, busy=busy, cap=2))

    def _calendar_state(self):
        return self.busy, frozenset(self.rounds.leave), self.short_windows

    def available(self, originals, assignment):
        # A newly available alternative cannot invalidate an existing offer.
        # Check each reserved trip against its own appointments.
        state = self._calendar_state()
        slots = assignment if isinstance(assignment, tuple) else (assignment,) * len(originals)
        for segment in dict.fromkeys(slots):
            visits = tuple(r for r, slot in zip(originals, slots, strict=True) if slot == segment)
            if segment not in self._options(visits, segment.provider).choices().values():
                return False
        return self._calendar_state() == state

    def assigned_visits(self, originals, assignment=None):
        slots = assignment if isinstance(assignment, tuple) else (assignment,) * len(originals)
        return tuple(self.rounds._visit(r.need, r.service_start, slot.provider if slot else r.provider, r.start)
                     for r, slot in zip(originals, slots, strict=True))

    def current_visits(self, visits):
        periods = self.lab.roster.active_periods(
            self.rounds.practice, OPERATOR, SITE, tuple(v.resident for v in visits))
        return tuple(v for v in visits if v.within(periods[v.resident]))

    def _current(self, originals):
        visits = self.assigned_visits(originals)
        return self.current_visits(visits) == visits

    def _permitted(self, grant, originals):
        return (bool(originals) and not self.lab.round_day.started and self.lab.now <= self._at(DEPARTURE)
                and (grant.expires_at is None or self._at(originals[-1].end) <= grant.expires_at))

    def _authorized(self, actor, action, originals, segment):
        # The book holds its lock here. Only look up the standing baseline.
        check = self.lab.wednesday.provider_access if action == "propose" else self.lab.wednesday.facility_access
        grant = check()
        selection = self.lab.selection
        state = self._calendar_state()
        return (actor == grant.id and self.available(originals, segment)
                and self.originals() == originals and self._current(originals)
                and self._permitted(grant, originals) and self._calendar_state() == state
                and self.lab.selection == selection and check() == grant)

    def staff_options(self):
        grant = self.lab.wednesday.provider_access()
        originals = self.originals()
        offer = self.book.current
        options = self._options(originals) if not offer or offer.status == "declined" else Comparison()
        allowed = self._permitted(grant, originals) and (not self.absent or self._current(originals))
        if self.lab.wednesday.provider_access() != grant:
            raise PermissionError
        return originals, options, allowed

    def staff_action(self, action):
        grant = self.lab.wednesday.provider_access()
        originals, options, allowed = self.staff_options()
        if not allowed or self.lab.wednesday.provider_access() != grant:
            raise PermissionError
        if action == "callout" and not self.absent:
            self.rounds.leave.add((self.rounds.provider, self.day))
            return
        offer = self.book.current
        if offer and offer.status != "declined":
            raise PermissionError
        if action == WINDOWS and self.absent and len(originals) > 1:
            self.short_windows = not self.short_windows
            return
        selected = options.choices().get(action)
        if not selected:
            raise PermissionError
        self.book.propose(grant.id, originals, selected, uuid4().hex)

    def _proposed(self, grant):
        proposal = self.book.current
        if not proposal or proposal.status != "proposed":
            return None
        if not self._authorized(grant.id, "accept", proposal.originals, proposal.segment):
            return None
        return proposal, self.assigned_visits(proposal.originals, proposal.segment)

    def listing(self):
        grant = self.lab.wednesday.facility_access()
        result = self._proposed(grant)
        if not result:
            return None
        proposal, visits = result
        token = self.review.prepare(self.lab.session, self.lab.selection, proposal.reference, visits,
                                    allow_split=isinstance(proposal.segment, tuple))
        return token, visits

    def respond(self, action):
        grant = self.lab.wednesday.facility_access()
        selection = self.lab.selection
        verb, _, token = action.removeprefix("cover-").partition("-")
        result = self._proposed(grant)
        if not result or verb not in ("accept", "decline"):
            raise PermissionError
        proposal, visits = result
        self.review.resolve(self.lab.session, selection, token, proposal.reference, visits,
                            allow_split=isinstance(proposal.segment, tuple))
        decision = self.book.respond(grant.id, proposal.reference, verb,
                                     current=lambda: self.lab.selection == selection)
        if decision.status == "accepted":
            self.reassigned = True
            return "Replacement confirmed. Visit times are unchanged."
        return "Replacement declined. Visits remain on hold."

    def replacements(self):
        offer = self.book.current
        if not offer or offer.status != "accepted" or self.originals() != offer.originals:
            return ()
        state = self._calendar_state()
        if not self.available(offer.originals, offer.segment):
            return ()
        visits = self.current_visits(self.assigned_visits(offer.originals, offer.segment))
        return visits if self._calendar_state() == state else ()
