"""A dated follow-up request from a seen appointment on the closed Monday round."""
from collections import Counter
from dataclasses import dataclass

from components import button, line
from open_practice.group_scheduling import Need, Segment
from open_practice.patient_portal.facility_calendar import CalendarVisit
from open_practice.patient_portal.follow_up import require_follow_up
from open_practice.round_rebooking import follow_up_options
from rebook_example import SPACING


@dataclass(frozen=True)
class Suggestion:
    original: CalendarVisit
    candidate: CalendarVisit
    window: Segment
    need: Need


def _reference(visit):
    # One source occurrence per appointment on the assigned clinician's trip.
    return "follow-up-" + visit.start.isoformat()


def _check(desk, selection, proposal):
    # Final check while the standing book and demand queue are locked.
    # Never re-enter either book or the clinician session here.
    day = desk.day
    lab = day.lab
    windows = day.rounds._windows()
    # A future discharge can shorten this admission without changing its start.
    # Check both complete visits and the exact staff grant after all other reads.
    require_follow_up(lab.session, selection, day.clinician, lab.roster,
                      proposal.original, proposal.candidate)
    return (lab.selection == selection and day.onsite is desk and desk.closeout.closed is not None
            and day.rounds._current(proposal.window, windows)
            and not day.rounds.cover.absent and proposal.original.provider == day.rounds.provider)


def _choices(desk, work, snapshot):
    day = desk.day
    lab, rounds = day.lab, day.rounds
    selection = lab.selection
    if not desk.closeout.closed or day.reviewed_run() != desk.run:
        raise PermissionError
    remaining, bookings = snapshot
    windows = rounds._windows()
    active = tuple(s for s in remaining if rounds._current(s, windows))
    requests = lab.schedule.demand(lab.actor, desk.run.visits[0].site)
    sources = {rounds._visit(r.need, r.service_start, r.provider, r.start): r for r in bookings
               if r.need.day == rounds.start}
    result = {}
    for row in work.visits:
        if row.status not in ("seen", "wrapped"):
            continue
        original = desk.bookings[row.reference]
        source = sources.get(original)
        if source is None:
            raise PermissionError
        result[row] = _suggest(desk, selection, original, source, active, bookings, requests)
    if day.runs() != (desk.run,) or lab.selection != selection or day._access(True) != day.clinician:
        raise PermissionError
    return result


def _suggest(desk, selection, original, source, active, bookings, requests):
    resident = original.resident
    ref = _reference(original)
    for pending in requests:
        if (pending.patient, pending.reference) == (resident, ref):
            return pending
    slots = follow_up_options(source, active, bookings, requested=requests, min_days=SPACING)
    if not slots:
        return None
    slot = slots[0]
    need = Need(resident, ref, source.need.minutes, slot.day, slot.provider)
    candidate = desk.day.rounds._visit(need, source.service_start, slot.provider, slot.start)
    proposal = Suggestion(original, candidate, slot, need)
    # Later dates cannot fit a grant or admission ending before this one.
    try:
        day = desk.day
        require_follow_up(day.lab.session, selection, day.clinician, day.lab.roster, original, candidate)
        return proposal
    except PermissionError:
        return None


def request(desk, work, row, proposal):
    lab = desk.day.lab
    selection = lab.selection
    book = desk.day.rounds.book
    snapshot = book.snapshot()
    if type(proposal) is not Suggestion or _choices(desk, work, snapshot).get(row) != proposal:
        raise PermissionError

    def enqueue():
        return lab.schedule.request_follow_up(
            lab.actor, proposal.original.site, proposal.need, service_start=proposal.original.service_start,
            authorize=lambda: lab.selection == selection and desk.day._access(True) == desk.day.clinician,
            current=lambda: _check(desk, selection, proposal), min_days=SPACING)

    book.queue_if_current(snapshot, enqueue)


def controls(desk, work):
    content = ""
    choices = _choices(desk, work, desk.day.rounds.book.snapshot())
    counts = Counter(row.resident for row in choices)
    for row, option in choices.items():
        label = f"{row.resident} · {desk.bookings[row.reference].start:%H:%M}"
        if option is None:
            content += line(label, "No eligible date · Review later")
        elif isinstance(option, Need):
            content += line(label, f"Pending · {option.day:%a %b %d} · {option.minutes} min")
        else:
            need = option.need
            content += line(label, f"{need.provider} · {need.minutes} min")
            source = label if counts[row.resident] > 1 else row.resident
            content += button(f"Request follow-up for {source} · {need.day:%a %b %d}",
                              desk.action(work, "follow-up", row, option))
    if not content:
        return ""
    return ("<h3>Follow-up requests</h3><p>Choose the next eligible round with the same clinician. "
            "Each request adds work to the queue without reserving time.</p>" + content)
