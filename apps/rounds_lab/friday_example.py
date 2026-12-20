"""One synthetic Friday follow-up for requests that Wednesday could not cover."""
from datetime import datetime, time, timedelta, timezone
from functools import partial
from uuid import uuid4

from open_practice.patient_portal.facility_calendar import CalendarVisit
from open_practice.patient_portal.facility_offers import FacilityOffers
from open_practice.relief_coverage import Candidate, compare
from open_practice.rounds_eligibility import Credential
from open_practice.rounds_offers import OfferBook
from open_practice.rounds_simulator import Block
from open_practice.rounds_travel import Drive
from published_example import OPERATOR, SITE

KIM = "Dr. Kim"
LEE = "Dr. Lee"
START = 780
WINDOW = 90


class FridayRound:
    """One site and one clinician per session. The original Wednesday stays fixed."""

    def __init__(self, lab, practice, day):
        self.lab = lab
        self.practice = practice
        self.day = day
        self.confirmed = False
        self.book = None
        self.portal = FacilityOffers(lab.store, lab.roster, self._proposals, clock=lambda: lab.now)

    def _at(self, minute):
        return datetime.combine(self.day, time.min, timezone.utc) + timedelta(minutes=minute)

    def _options(self, needs):
        candidates, estimates, credentials = [], [], []
        for name, office, outbound, inbound in ((LEE, "west", 25, 20), (KIM, "north", 10, 15)):
            block = Block(name, WINDOW, office, office, frozenset({SITE}), buffer=10)
            candidates.append(Candidate(block, START, self.confirmed))
            estimates.extend((Drive(office, SITE, self.day, START, START + WINDOW, outbound),
                              Drive(SITE, office, self.day, START, START + WINDOW, inbound)))
            credentials.append(Credential(self.practice, SITE, "rounds", name, self.day))
        return compare(self.practice, SITE, self.day, "rounds", candidates, needs, credentials, estimates)

    def _source(self):
        # Read the original demand directly. The combined queue also reads this
        # offer book and must never be called under its lock.
        needs = self.lab.schedule.demand(self.lab.actor, SITE)
        return set(self.lab.operations.duration.apply(needs))

    def _eligible(self, need, admission):
        if self.lab.now > self._at(START) or need.minutes is None:
            return False
        period = self.lab.roster.active_period(self.practice, OPERATOR, SITE, need.patient)
        return (period is not None and period.start == admission
                and (period.end is None or period.end >= self._at(START + WINDOW)))

    def _overflow(self):
        source = self._source()
        return {r.need.patient: r for r in self.lab.wednesday.book.receipts
                if r.status == "requested" and r.need in source and self._eligible(r.need, r.service_start)}

    def covers(self, grant, segment):
        return grant.expires_at is None or grant.expires_at >= self._at(segment.start + segment.minutes)

    def _authorized(self, segment, actor, action, need, admission):
        if actor != self.lab.actor:
            return False
        check = self.lab.wednesday.provider_access if action == "propose" else self.lab.wednesday.facility_access
        grant = check()
        if not self.covers(grant, segment):
            return False
        source = self._overflow().get(need.patient)
        if not source or source.need != need or source.service_start != admission:
            return False
        valid = any(o.segment == segment and need in o.fits for o in self._options([need]))
        return valid and check() == grant

    def _visit(self, offer):
        return CalendarVisit(self.practice, OPERATOR, SITE, offer.need.patient, offer.service_start,
                             self.book.segment.provider, self._at(offer.start), self._at(offer.end))

    @property
    def offers(self):
        return self.book.offers if self.book else ()

    def accepted(self):
        return tuple(self._visit(o) for o in self.offers if o.status == "accepted")

    def _proposals(self):
        return {o.reference: self._visit(o) for o in self.offers if o.status == "proposed"
                and self._authorized(self.book.segment, self.lab.actor, "accept", o.need, o.service_start)}

    def history(self):
        """Leave stale commitments reserved for staff without naming former residents."""
        grant = self.lab.wednesday.provider_access()
        history = []
        overflow = self._overflow()
        for offer in self.offers:
            period = self.lab.roster.active_period(self.practice, OPERATOR, SITE, offer.need.patient)
            covered = self._visit(offer).within(period)
            if offer.status == "proposed":
                request = overflow.get(offer.need.patient)
                covered = (covered and self.confirmed and request is not None
                           and request.need == offer.need and request.service_start == offer.service_start)
            history.append((offer, covered))
        if self.lab.wednesday.provider_access() != grant:
            raise PermissionError
        return history

    def comparison(self):
        grant = self.lab.wednesday.provider_access()
        if not self.lab.wednesday.book:
            raise PermissionError
        held = {(o.need.patient, o.service_start) for o in self.offers if o.status != "declined"}
        requests = {person: row for person, row in self._overflow().items()
                    if (person, row.service_start) not in held}
        options = self._options([r.need for r in requests.values()])
        if self.lab.wednesday.provider_access() != grant:
            raise PermissionError
        return options, requests

    def selected(self, options):
        if self.book:
            return next((o for o in options if o.segment == self.book.segment), None)
        return next((o for o in options if o.fits), None)

    def staff_action(self, action):
        self.lab.wednesday.provider_access()
        if not self.lab.wednesday.book:
            raise PermissionError
        if action == "friday":
            self.lab.page = "friday"
        elif action == "back":
            self.lab.page = "publication"
        elif action == "confirm" and not self.confirmed and self.lab.now <= self._at(START):
            self.confirmed = True
        elif action.startswith("offer-"):
            self._propose(action[6:])
        else:
            raise PermissionError

    def _propose(self, resident):
        options, requests = self.comparison()
        chosen = self.selected(options)
        row = requests.get(resident)
        if not row or not chosen or row.need not in chosen.fits:
            raise PermissionError
        if not self.covers(self.lab.wednesday.provider_access(), chosen.segment):
            raise PermissionError
        book = self.book or OfferBook(chosen.segment, authorize=partial(self._authorized, chosen.segment))
        book.propose(self.lab.actor, row.need, row.service_start, uuid4().hex)
        self.book = book

    def respond(self, action):
        self.lab.wednesday.facility_access()
        verb, _, token = action.partition("-")
        if not self.book or verb not in ("accept", "decline"):
            raise PermissionError
        reference = self.portal.resolve(self.lab.session, self.lab.selection, token)
        self.book.respond(self.lab.actor, reference, verb)
        return "Friday visit confirmed." if verb == "accept" else "Offer declined. Request still open."
