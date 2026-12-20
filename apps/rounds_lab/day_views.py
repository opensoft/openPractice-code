"""Role-specific views of one synthetic round day."""
from components import button, grid, line, panel, title
from day_example import STAFF_DAY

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


def _patient(visit, start, ready, token, clock):
    booked = f"{visit.start:%H:%M}"
    content = line(f"Resident {visit.resident} · {booked}", READINESS[ready])
    if start > visit.start.hour * 60 + visit.start.minute:
        content += line("Expected start", clock(start))
    if token:
        if ready is not True:
            content += button(f"Mark {visit.resident} ready at {booked}", "ready-" + token)
        if ready is not False:
            content += button(f"Mark {visit.resident} unavailable at {booked}", "unavailable-" + token, "secondary")
    return content


def progress(lab, clock):
    day = lab.round_day
    staff = lab.page == STAFF_DAY
    rows, ready, tokens = day.board(staff)
    intro = ("Report each trip separately. Review delays before changing any appointment." if staff else
             "Update readiness for each visit. Arrival estimates do not change appointment times.")
    cards = ""
    for run, trip in rows:
        estimate = run.estimate(trip)
        if trip and trip.arrived is not None:
            body = line("On site", clock(trip.arrived))
        else:
            body = line("En route" if trip else "Expected arrival",
                        f"{clock(estimate.earliest)} – {clock(estimate.latest)}")
        if staff:
            body += _staff_trip(day, run, trip, estimate, clock)
        body += "<h3>Scheduled visits</h3>"
        for visit, start in zip(run.visits, estimate.starts, strict=True):
            body += _patient(visit, start, ready[visit], tokens.get(visit), clock)
        cards += panel(run.segment.provider, body)
    return (title("Willow Court · Monday, January 11", "Round progress", intro)
            + grid(cards) + button("Back to standing rounds" if staff else "Back to calendar", "back", "secondary"))
