"""Offer a missed Monday visit against the same published book as recurring rounds."""
from dataclasses import dataclass, replace
from uuid import uuid4

from components import button, line, panel
from open_practice.group_scheduling import Segment
from open_practice.patient_portal.facility_calendar import CalendarVisit
from open_practice.patient_portal.rebooking import RebookingReview
from open_practice.round_rebooking import options
from open_practice.standing_book import Reservation

# The weekly example requires two days between visits for the same resident.
SPACING = 2
OUTCOMES = {"queued": "Needs scheduling", "seen": "Seen",
            "rebooked": "Rebooked", "held": "Replacement on hold"}


@dataclass(frozen=True)
class Offer:
    source: Reservation
    original: CalendarVisit
    segment: Segment
    candidate: CalendarVisit


class Rebooking:
    """One local review at a time. A suggestion reserves no capacity."""

    def __init__(self, day):
        self.day = day
        self.lab = day.lab
        self.rounds = day.rounds
        self.review = RebookingReview(self.lab.store, self.lab.roster, day.readiness)
        self.actions = {}
        self.pending = None
        self.committing = None

    def _visit(self, row):
        return self.rounds._visit(row.need, row.service_start, row.provider, row.start)

    def _source(self, visit):
        for row in self.rounds.cover.originals():
            if self._visit(row) == visit:
                return row
        raise PermissionError

    def outcome(self, visit):
        replacement = self.rounds.book.replacement(self._source(visit))
        if not replacement:
            return "queued"
        booked = self._visit(replacement)
        covered = any(row.segment for row in self.rounds.schedule(only=replacement.need.day))
        period = self.lab.roster.active_period(booked.practice, booked.organization, booked.site, booked.resident)
        return "rebooked" if covered and booked.within(period) else "held"

    def _requested_dates(self, visit):
        # Dated requests stay independent. Do not consume one or offer its
        # date as a replacement. Undated requests do not block the calendar.
        requests = self.lab.schedule.demand(self.lab.actor, visit.site)
        return {r.day for r in requests if r.patient == visit.resident and r.day is not None}

    def authorized(self, actor, original, segment):
        # Inside StandingBook's lock. Neither this callback nor the schedule
        # lookup can re-enter the book or read the clinician session.
        if not self.committing or actor != self.lab.actor:
            return False
        selection, grant, offer = self.committing
        if (original, segment) != (offer.source, offer.segment):
            return False
        desk = self.day.onsite
        if not desk or not desk.closeout.closed:
            return False
        report, _ = desk.closeout.closed
        returned = any(desk.bookings[v.reference] == offer.original for v in report.returned)
        covered = any(row.segment == desk.run.segment for row in self.rounds.schedule(only=self.rounds.start))
        return (returned and covered and segment.day not in self._requested_dates(offer.original)
                and self.lab.selection == selection and self.day._access(False) == grant)

    def _next(self, visit):
        source = self._source(visit)
        windows = self.rounds._windows()
        requested = self._requested_dates(visit)
        remaining, bookings = self.rounds.book.snapshot()
        available = tuple(s for s in remaining if s.day not in requested and self.rounds._current(s, windows))
        for slot in options(source, available, bookings, min_days=SPACING):
            need = replace(source.need, day=slot.day)
            if self.rounds._authorized(self.lab.actor, need, source.service_start, slot):
                candidate = self.rounds._visit(need, source.service_start, slot.provider, slot.start)
                return Offer(source, visit, slot, candidate)
        return None

    def cancel(self):
        self.actions.clear()
        self.pending = None
        self.review.cancel()

    def act(self, action, grant):
        session, selection = self.lab.session, self.lab.selection
        if action == "rebook-cancel":
            self.cancel()
            return
        if self.pending:
            self._confirm(action, grant)
            return
        if action not in self.actions:
            raise PermissionError
        prior, offer = self.actions[action]
        self.cancel()
        if prior != selection or self._next(offer.original) != offer:
            raise PermissionError
        token = self.review.prepare(session, selection, offer.original, offer.candidate)
        self.pending = selection, token, offer

    def _confirm(self, action, grant):
        selection, token, offer = self.pending
        self.pending = None
        if selection != self.lab.selection or action != "rebook-confirm-" + token:
            self.cancel()
            raise PermissionError
        original, candidate = self.review.take(self.lab.session, selection, token)
        if (original, candidate) != (offer.original, offer.candidate) or self._next(original) != offer:
            raise PermissionError
        self.committing = selection, grant, offer
        try:
            self.rounds.book.rebook(self.lab.actor, offer.source, offer.segment, min_days=SPACING)
        finally:
            self.committing = None

    def _preview(self, statuses):
        selection, token, offer = self.pending
        if (selection != self.lab.selection or statuses.get(offer.original) != "queued"
                or self._next(offer.original) != offer):
            self.cancel()
            return ""
        return panel("Review replacement", line("Missed visit", _description(offer.original))
                     + line("New appointment", _description(offer.candidate))
                     + "<p>Only this visit will be added. Other dates stay booked. "
                       "Availability is checked again at confirmation.</p>"
                     + button("Confirm replacement", "rebook-confirm-" + token)
                     + button("Keep waiting", "rebook-cancel", "secondary"))

    def render(self, statuses):
        selection = self.lab.selection
        content = self._suggestions(statuses)
        if "queued" in statuses.values():
            # Recheck all outcomes after the planning and duration lookups.
            expected = {v: state for v, state in statuses.items() if state in OUTCOMES}
            current = self.day.readiness.outcomes(self.lab.session, selection)
            if self.lab.selection != selection or current != expected:
                self.cancel()
                raise PermissionError
        return content

    def _suggestions(self, statuses):
        self.actions.clear()
        if self.pending:
            preview = self._preview(statuses)
            if preview:
                return preview
        content = ""
        for visit, status in statuses.items():
            if status != "queued":
                continue
            offer = self._next(visit)
            label = f"{visit.resident} · {visit.start:%H:%M}"
            if offer:
                action = "rebook-" + uuid4().hex
                self.actions[action] = self.lab.selection, offer
                content += line("Next available", _description(offer.candidate))
                content += button(f"Review replacement for {label}", action)
            else:
                content += line(label, "No eligible time · Still queued")
        if not content:
            return ""
        return panel("Missed visits", "<p>Review one visit at a time. These times are not reserved.</p>" + content)


def _description(visit):
    return f"{visit.resident} · {visit.start:%a %b %d, %H:%M} – {visit.end:%H:%M} · {visit.provider}"
