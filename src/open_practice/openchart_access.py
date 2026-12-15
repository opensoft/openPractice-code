"""Provider eligibility shared by the dashboard and clinician-access-v1."""

from .openchart_reservation import destination


def eligible(*, active, member, bound, connected):
    return bool(active and member and bound and connected)


def same_launch(intent, identity, pair):
    return bool(intent and intent == {"identity": identity, "pair": pair})


def site_origin(row):
    if row.hostname != destination(row.request_ref)[0]:
        raise ValueError("unbound_workspace")
    return "http://" + row.hostname + ":18245"
