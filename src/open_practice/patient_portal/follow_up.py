"""Check scheduling authority for a synthetic clinician follow-up.

The round adapter verifies the seen visit, task reference and assigned provider.
This guard neither selects a slot nor creates an appointment.
"""

from dataclasses import replace

from .accounts import Grant, PortalSession, _DENIED
from .facility_calendar import CalendarVisit
from .roster import FacilityRoster


def _assigned(session: PortalSession, selection: str, clinician: Grant) -> Grant:
    if not isinstance(session, PortalSession) or type(clinician) is not Grant:
        raise PermissionError(_DENIED)
    current = session.require(selection, "conduct_rounds")
    if current.kind != "staff" or current != clinician or session.require(selection, "schedule") != current:
        raise PermissionError(_DENIED)
    return current


def require_follow_up(session: PortalSession, selection: str, clinician: Grant,
                      roster: FacilityRoster, original: CalendarVisit, candidate: CalendarVisit) -> Grant:
    """Only the date and time may change. Both visits must fit the same active admission."""
    grant = _assigned(session, selection, clinician)
    if type(original) is not CalendarVisit or type(candidate) is not CalendarVisit:
        raise ValueError("Provide the original visit and proposed follow-up.")
    expected = replace(original, start=candidate.start, end=candidate.end)
    if grant.practice != original.practice or candidate != expected:
        raise PermissionError(_DENIED)
    if (candidate.start.date() <= original.start.date() or candidate.start < original.end
            or candidate.end - candidate.start != original.end - original.start):
        raise ValueError("Choose a later date and keep the full visit duration.")
    if grant.expires_at is not None and candidate.end > grant.expires_at:
        raise PermissionError(_DENIED)

    period = roster.active_period(original.practice, original.organization, original.site, original.resident)
    if not original.within(period) or not candidate.within(period) or not roster.is_current(period):
        raise PermissionError(_DENIED)
    # The session may have switched, expired or lost authority during either roster read.
    return _assigned(session, selection, clinician)
