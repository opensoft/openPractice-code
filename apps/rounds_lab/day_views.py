"""Role-specific views of one synthetic round day."""
from collections import Counter

from components import button, grid, line, panel, title
from day_example import STAFF_DAY
from follow_up_example import controls as follow_up_controls
from rebook_example import OUTCOMES

READINESS = {True: "Ready", False: "Unavailable", None: "Not reported"}


def _staff_trip(day, run, trip, estimate, clock):
    name = run.segment.provider
    if not trip:
        on_time = day.report_action("depart", run, estimate.departure)
        late = day.report_action("depart", run, estimate.departure + 15)
        return (line("Planned departure", clock(estimate.departure))
                + button(f"{name} left on time", on_time)
                + button(f"{name} left 15 min late", late, "secondary"))
    content = line("Reported departure", clock(trip.departed))
    if estimate.overrun:
        content += line("Beyond booked capacity", f"{estimate.overrun} min · Review needed")
    if trip.arrived is None:
        minute = trip.departed + run.outbound
        report = day.report_action("arrive", run, minute)
        content += button(f"{name} arrived at {clock(minute)}", report)
    return content


def _patient(visit, start, ready, token, status, clock):
    booked = f"{visit.start:%H:%M}"
    label = f"Resident {visit.resident} · {booked}"
    if status == "in_contact":
        return line(label, "In progress")
    if status in OUTCOMES:
        return line(label, OUTCOMES[status])
    content = line(label, READINESS[ready])
    if status == "skipped":
        content += line("Visit", "Return requested" if ready else "Skipped for now")
    if start is not None and start > visit.start.hour * 60 + visit.start.minute:
        content += line("Expected start", clock(start))
    if token:
        if ready is not True:
            content += button(f"Mark {visit.resident} ready at {booked}", "ready-" + token)
        if ready is not False:
            content += button(f"Mark {visit.resident} unavailable at {booked}", "unavailable-" + token, "secondary")
    return content


def _actions(desk, work, clock):
    if work.active:
        visit, = (v for v in work.visits if v.reference == work.active.reference)
        return button(f"End {visit.resident} at {clock(work.active.end)}", desk.action(work, "end", visit))
    counts = Counter(v.resident for v in work.visits)
    actions = ""
    for visit in work.visits:
        if work.next_slot and work.next_slot.reference == visit.reference:
            verb = "Return to" if visit.status == "skipped" else "Start"
            actions += button(f"{verb} {visit.resident} at {clock(work.next_slot.start)}",
                              desk.action(work, "start", visit))
        elif visit.status == "waiting" and _can_skip(visit, work):
            label = f"Skip {visit.resident} for now"
            if counts[visit.resident] > 1:
                label += f" · {desk.bookings[visit.reference].start:%H:%M}"
            actions += button(label, desk.action(work, "skip", visit), "secondary")
    return actions


def _can_skip(visit, work):
    return not visit.ready or visit.reference in work.review or (work.overrun and not work.next_slot)


def _worklist(day, run, ready, statuses, clock):
    work = day.worklist(run, ready)
    if not work:
        return ""
    desk = day.onsite
    closeout = "" if work.active else desk.closeout.render(work, statuses)
    if desk.closeout.closed:
        return closeout + follow_up_controls(desk, work) if day.reviewed_run() == desk.run else closeout
    if desk.closeout.pending:
        return closeout
    content = ("<h3>Dr. Lee’s worklist</h3><p>Simulate each visit at the time shown. "
               "The original bookings stay in place.</p>")
    for ref in work.review:
        booked = desk.bookings[ref]
        content += line(f"{booked.resident} · {booked.start:%H:%M}", "Check service and access window")
    if work.overrun:
        content += line("Ready visits beyond capacity", f"{work.overrun} min · Review needed")
    content += _actions(desk, work, clock)
    return content + _waiting(work) + closeout


def _waiting(work):
    if work.next_slot or work.active or work.overrun or work.review:
        return ""
    if all(v.status == "seen" for v in work.visits):
        return "<p>All visits seen. Documentation and billing holds remain open.</p>"
    if any(v.status in ("waiting", "skipped") for v in work.visits):
        return "<p>Waiting for readiness.</p>"
    return ""


def _arrival(trip, estimate, clock):
    if trip and trip.arrived is not None:
        return line("On site", clock(trip.arrived))
    return line("En route" if trip else "Expected arrival",
                f"{clock(estimate.earliest)} – {clock(estimate.latest)}")


def progress(lab, clock):
    day = lab.round_day
    staff = lab.page == STAFF_DAY
    rows, ready, tokens, statuses = day.board(staff)
    replacements = "" if staff else day.rebooking.render(statuses)
    intro = ("Report each trip separately. Review delays before changing any appointment." if staff else
             "Update readiness for each visit. Arrival estimates do not change appointment times.")
    cards = ""
    for run, trip in rows:
        estimate = run.estimate(trip)
        body = _arrival(trip, estimate, clock)
        if staff:
            body += _staff_trip(day, run, trip, estimate, clock)
        body += "<h3>Scheduled visits</h3>"
        onsite = day.onsite is not None and day.onsite.run.segment == run.segment
        for visit, start in zip(run.visits, estimate.starts, strict=True):
            body += _patient(visit, None if onsite else start, ready[visit],
                             tokens.get(visit), statuses[visit], clock)
        if staff and onsite:
            body += _worklist(day, run, ready, statuses, clock)
        cards += panel(run.segment.provider, body)
    return (title("Willow Court · Monday, January 11", "Round progress", intro)
            + grid(cards) + replacements
            + button("Back to standing rounds" if staff else "Back to calendar", "back", "secondary"))
