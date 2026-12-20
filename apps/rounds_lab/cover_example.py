"""A callout on the first Monday of Willow Court's synthetic standing rounds."""
from datetime import datetime, time, timedelta, timezone
from uuid import uuid4

from open_practice.cover_candidates import compare_cover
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
OPTIONS = (("Dr. Kim", "north", 15, 15), ("Dr. Choi", "west", 25, 20),
           ("Dr. Patel", "east", 10, 10))


class DayCover:
    def __init__(self, standing):
        self.rounds = standing
        self.lab = standing.lab
        self.day = standing.start
        self.book = CoverBook(authorize=self._authorized)
        self.reassigned = False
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

    def _options(self, originals):
        if not originals or not self.absent:
            return ()
        providers, drives, credentials = [], [], []
        for provider, office, out, back in OPTIONS:
            block = Block(provider, MINUTES, office, office, frozenset({SITE}), buffer=10)
            providers.append(Candidate(block, DEPARTURE, True))
            drives.extend((Drive(office, SITE, self.day, DEPARTURE, DEPARTURE + MINUTES, out),
                           Drive(SITE, office, self.day, DEPARTURE, DEPARTURE + MINUTES, back)))
            credentials.append(Credential(self.rounds.practice, SITE, "rounds", provider, self.day))
        return compare_cover(self.rounds.practice, SITE, "rounds", originals, providers, credentials,
                             drives, leave=self.rounds.leave, busy=self.busy)

    def _visits(self, originals, provider):
        return tuple(self.rounds._visit(r.need, r.service_start, provider, r.start) for r in originals)

    def current_visits(self, visits):
        periods = self.lab.roster.active_periods(
            self.rounds.practice, OPERATOR, SITE, tuple(v.resident for v in visits))
        return tuple(v for v in visits if v.within(periods[v.resident]))

    def _current(self, originals):
        visits = self._visits(originals, self.rounds.provider)
        return self.current_visits(visits) == visits

    def _permitted(self, grant, originals):
        return (bool(originals) and self.lab.now <= self._at(DEPARTURE)
                and (grant.expires_at is None or self._at(originals[-1].end) <= grant.expires_at))

    def _authorized(self, actor, action, originals, segment):
        # The book holds its lock here. Only look up the standing baseline.
        check = self.lab.wednesday.provider_access if action == "propose" else self.lab.wednesday.facility_access
        grant = check()
        selection = self.lab.selection
        busy, leave = self.busy, frozenset(self.rounds.leave)
        return (actor == grant.id and any(o.segment == segment for o in self._options(originals))
                and self.originals() == originals and self._current(originals)
                and self._permitted(grant, originals) and busy == self.busy and leave == self.rounds.leave
                and self.lab.selection == selection and check() == grant)

    def staff_options(self):
        grant = self.lab.wednesday.provider_access()
        originals = self.originals()
        options = self._options(originals)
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
        selected = next((o for o in options if o.segment and action == "substitute-" + o.provider), None)
        if not selected:
            raise PermissionError
        self.book.propose(grant.id, originals, selected.segment, uuid4().hex)

    def _proposed(self, grant):
        proposal = self.book.current
        if not proposal or proposal.status != "proposed":
            return None
        if not self._authorized(grant.id, "accept", proposal.originals, proposal.segment):
            return None
        return proposal.reference, self._visits(proposal.originals, proposal.segment.provider)

    def listing(self):
        grant = self.lab.wednesday.facility_access()
        result = self._proposed(grant)
        if not result:
            return None
        reference, visits = result
        token = self.review.prepare(self.lab.session, self.lab.selection, reference, visits)
        return token, visits

    def respond(self, action):
        grant = self.lab.wednesday.facility_access()
        selection = self.lab.selection
        verb, _, token = action.removeprefix("cover-").partition("-")
        result = self._proposed(grant)
        if not result or verb not in ("accept", "decline"):
            raise PermissionError
        reference, visits = result
        self.review.resolve(self.lab.session, selection, token, reference, visits)
        decision = self.book.respond(grant.id, reference, verb, current=lambda: self.lab.selection == selection)
        if decision.status == "accepted":
            self.reassigned = True
            return "Replacement confirmed. Visit times are unchanged."
        return "Replacement declined. Visits remain on hold."

    def replacements(self):
        offer = self.book.current
        if not offer or offer.status != "accepted" or self.originals() != offer.originals:
            return ()
        if not any(o.segment == offer.segment for o in self._options(offer.originals)):
            return ()
        return self.current_visits(self._visits(offer.originals, offer.segment.provider))
