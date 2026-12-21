"""Review Monday's synthetic visit dispositions before explicitly closing the round."""
from dataclasses import replace
from datetime import timedelta

from components import button, choice, dropdown, line
from open_practice.round_reconciliation import reconcile
from rebook_example import OUTCOMES

REASONS = {
    "away": "Resident unavailable",
    "later": "Requested another day",
    "window": "Time window exhausted",
}


def _reason_key(visit):
    return "missed-" + visit.reference


def _reasons(work, fields):
    skipped = {_reason_key(v): v.reference for v in work.visits if v.status == "skipped"}
    if {key for key in fields if key.startswith("missed-")} != skipped.keys():
        raise ValueError
    return {ref: REASONS[choice(fields, key, REASONS)] for key, ref in skipped.items()}


def _instructions(desk, work, reasons):
    controls = ""
    for visit in work.visits:
        booked = desk.bookings[visit.reference]
        label = f"{visit.resident} · {booked.start:%H:%M}"
        if visit.status == "seen":
            controls += button(f"Wrap {label}", desk.action(work, "wrap", visit), "secondary")
        elif visit.status == "wrapped":
            controls += line(label, "Wrapped")
        elif visit.status == "skipped":
            controls += dropdown(_reason_key(visit), f"Reason for {label}", {"": "Choose a reason", **REASONS},
                                 reasons.get((visit.reference, visit.ready)))
    if all(v.status in ("seen", "wrapped", "skipped") for v in work.visits):
        controls += ("<p>Assign unfinished documentation to Dr. Lee. Return missed visits to the "
                     "sample queue for scheduling. No chart is signed or claim sent.</p>"
                     + button("Review closeout", desk.action(work, "review")))
    return controls


def _summary(desk, report, timing, statuses=None):
    # Preview returns every skipped visit. After closeout use only the board's
    # validated snapshot, without consulting the roster or schedule again.
    outcomes = {v.reference: statuses[desk.bookings[v.reference]] if statuses is not None else "queued"
                for v in report.returned}
    waiting = (desk.bookings[ref] for ref, status in outcomes.items() if status != "rebooked")
    remaining = sum((visit.end - visit.start) // timedelta(minutes=1) for visit in waiting)
    content = (line("Visits seen", f"{report.seen} of {report.total}")
               + line("Wrapped", report.wrapped)
               + line("Billing holds preserved", report.holds)
               + line("Booked patient time", f"{timing.booked_minutes} min")
               + line("Simulated contact", f"{timing.contact_minutes} min")
               + line("Between contacts", f"{timing.gap_minutes} min")
               + line("Returned at closeout", f"{timing.returned_minutes} min")
               + line("Still to schedule", f"{remaining} min"))
    if timing.overrun:
        content += line("Beyond patient window", f"{timing.overrun} min")
    for visit in report.outstanding + report.returned:
        booked = desk.bookings[visit.reference]
        if visit.status == "seen":
            detail = "Documentation · " + visit.owner
        else:
            status = outcomes[visit.reference]
            detail = ("Queue" if status == "queued" else OUTCOMES[status]) + " · " + visit.reason
        content += line(f"{visit.resident} · {booked.start:%H:%M}", detail)
    return content


class RoundCloseout:
    def __init__(self, desk):
        self.desk = desk
        self.pending = None
        self.closed = None
        self.selection = None
        self.draft = {}

    def remember(self, work, fields):
        self.selection = self.desk.day.lab.selection
        self.draft = {}
        for visit in work.visits:
            values = fields.get(_reason_key(visit), ())
            if visit.status == "skipped" and len(values) == 1 and values[0] in REASONS:
                self.draft[visit.reference, visit.ready] = values[0]

    def _matches(self, work):
        return self.pending is not None and self.pending[:2] == (self.desk.day.lab.selection, work)

    def _totals(self, work):
        # Preview the final disposition without changing the original booking.
        bookings = tuple(replace(v, status="queued") if v.status == "skipped" else v for v in work.visits)
        return reconcile(self.desk.run.segment, tuple(map(self.desk._slot, bookings)), tuple(self.desk.contacts))

    def act(self, verb, work, fields):
        desk = self.desk
        if self.closed or work.active or desk.day.reviewed_run() != desk.run:
            raise PermissionError
        actor = desk.day.clinician.id
        if verb == "review":
            reasons = _reasons(work, fields)
            totals = self._totals(work)
            review = desk.session.review_close(actor, owner=desk.run.segment.provider, missed=reasons)
            self.pending = desk.day.lab.selection, work, review, totals
        elif verb in ("confirm", "revise") and self._matches(work):
            _, _, review, totals = self.pending
            self.pending = None
            if verb == "confirm":
                self.closed = desk.session.confirm_close(actor, review), totals
        else:
            raise PermissionError

    def render(self, work, statuses):
        desk = self.desk
        if desk.day.reviewed_run() != desk.run:
            self.pending = None
            return "<p>The visit list changed. The practice must reconcile this round.</p>"
        if self.closed:
            return "<h3>Monday round closed</h3>" + _summary(desk, *self.closed, statuses=statuses)
        if not self._matches(work):
            self.pending = None
            reasons = self.draft if self.selection == desk.day.lab.selection else {}
            return _instructions(desk, work, reasons)
        _, _, review, totals = self.pending
        return ("<h3>Review before closing</h3>" + _summary(desk, review.report, totals)
                + "<p>Check the assignments and reasons. Closing keeps the original times and billing holds.</p>"
                + button("Confirm closeout", desk.action(work, "confirm"))
                + button("Back to visits", desk.action(work, "revise"), "secondary"))
