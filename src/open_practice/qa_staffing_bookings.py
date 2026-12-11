"""Demand for a live staffing rehearsal with two saved procedures."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from open_practice.session_desk import local_booking_minute
from open_practice.session_desk_staffing import PROCEDURE_VISIT, SCHEDULE_ZONE, demand_for_bookings
from open_practice.staffing_variance import TimeWindow


FLOAT_DELAY = timedelta(minutes=2)


def procedure_demand(bookings):
    if len(bookings) != 2 or len({row["name"] for row in bookings}) != 2:
        raise ValueError("Select two different saved procedure bookings.")
    first_slot, second_slot = (local_booking_minute(row["slot"]) for row in bookings)
    if (first_slot is None or first_slot != second_slot
            or any(row["visit_type"] != PROCEDURE_VISIT for row in bookings)
            or len({(row["day"], row["location"]) for row in bookings}) != 1):
        raise ValueError("Choose two procedure bookings at the same location, date, and time.")
    intervals = demand_for_bookings(bookings)
    if len(intervals) != 1 or len(intervals[0].booking_ids) != len(bookings):
        raise ValueError("Choose two saved procedures with matching staffing windows.")
    return intervals[0]


def rehearsal_period(interval):
    padding = timedelta(minutes=10)
    return TimeWindow(interval.starts_at - padding, interval.ends_at + padding)


def rehearsal_date(interval, day):
    """Keep the saved local start and duration when Teams needs another QA date."""
    clock = interval.starts_at.astimezone(SCHEDULE_ZONE).timetz()
    local_start = datetime.combine(day, clock)
    start = local_start.astimezone(timezone.utc)
    if start.astimezone(SCHEDULE_ZONE).replace(tzinfo=None) != local_start.replace(tzinfo=None):
        return None
    return replace(interval, starts_at=start, ends_at=start + (interval.ends_at - interval.starts_at))


def local_time(value):
    return value.astimezone(SCHEDULE_ZONE).strftime("%H:%M")
