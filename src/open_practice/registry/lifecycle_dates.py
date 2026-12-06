"""Service eligibility for the current cutoff and completed inactive periods."""


def allows_activity(day, *, active, deactivated_on=None, closed_periods=()):
    day = str(day)
    if not active and (not deactivated_on or day > str(deactivated_on)):
        return False
    return all(not str(cutoff) < day < str(restored) for cutoff, restored in closed_periods)
