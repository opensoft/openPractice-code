"""Fictional planning inputs. No practice calendars or address lookups."""
from datetime import datetime, time, timedelta

from open_practice.group_scheduling import Segment
from open_practice.timing_history import Observation, TimingHistory
from open_practice.weekly_capacity import Shift, split_week


# Each series uses comparable Monday mornings from the same practice.
SAMPLES = {
    "drive": (("travel", "home", "A", "Mon-AM"), 10, (14, 16, 15)),
    "setup": (("setup", "A"), 5, (8, 10, 9)),
    "contact": (("contact", "A1", "checkup"), 15, (18, 19, 20)),
    "east_west": (("travel", "E1", "W1", "Mon-AM"), 35, (39, 40, 41)),
}


def forecast_examples(practice, now):
    history = TimingHistory(practice)
    for index, (name, (key, default, samples)) in enumerate(SAMPLES.items()):
        for week, minutes in enumerate(samples, 1):
            start = now - timedelta(weeks=week) + timedelta(hours=index)
            history.record(Observation(f"{name}-{week}", key, start, start + timedelta(minutes=minutes),
                                       provider="Dr. Choi", approved=True, planned_start=start,
                                       planned_end=start + timedelta(minutes=default)))
    start = now - timedelta(weeks=4)
    history.record(Observation("interrupted", SAMPLES["contact"][0], start,
                               start + timedelta(minutes=45), provider="Dr. Choi",
                               approved=True, interrupted=True))
    return {name: history.forecast(key, default=default, minimum=default)
            for name, (key, default, _) in SAMPLES.items()}


def forecast_duration(need, estimates):
    # Preserve longer requested durations and never supply a missing estimate.
    if estimates and (need.patient, need.reference) == ("A1", "checkup") and need.minutes is not None:
        return max(need.minutes, estimates["contact"].minutes)
    return need.minutes


def split_requests(needs, friday, monday, now, current_grant, period_for):
    """Each site is an alternative preview with one clinician, never a reservation."""
    shifts = []
    for offset, mode, minutes, committed in ((0, "fixed", 180, 90), (2, "flexible", 120, 45),
                                             (4, "on-demand", 90, 0)):
        window = Segment(monday + timedelta(days=offset), "Dr. Lee", minutes, mode,
                         confirmed=mode != "on-demand" or friday, start=540)
        shifts.append(Shift(window, inbound=20, outbound=20, setup=10, committed=committed, buffer=10))

    def covered(window, end):
        start = datetime.combine(window.day, time.min, tzinfo=now.tzinfo) + timedelta(minutes=window.start)
        return start >= now and (end is None or start + timedelta(minutes=window.minutes) <= end)

    def in_service(need, window):
        period = period_for(need.patient)
        return period is not None and covered(window, period.end)

    return split_week(needs, shifts, authorize=lambda need, window: covered(window, current_grant().expires_at),
                      in_service=in_service)
