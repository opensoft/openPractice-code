"""Facility acknowledgment of existing, practice-booked visits. Never alter the Desk calendar."""

from datetime import date, timedelta
from zoneinfo import ZoneInfo

import frappe

from ... import frappe_session_desk as desk
from ...registry import lifecycle, patients, sessions
from . import rounds
from .api import section
from .store import fingerprint


def _eligible(v, site, member, booking):
    if (
        not member
        or not member.get("patient")
        or member["patient"] != booking["patient"]
        or member["start"] != booking["admission"]
        or not member["start"] <= v.db.now < member["until"]
        or not booking["provider"]
        or not booking["slot"]
        or desk.local_booking_minute(booking["slot"]) != booking["slot"]
        or type(booking["minutes"]) is not int
        or not 15 <= booking["minutes"] <= 60
    ):
        return False
    day = date.fromisoformat(booking["day"])
    minute = sessions._minute(booking["slot"])
    zone = ZoneInfo(v.zone)
    start = sessions._elapsed_start(day, minute, zone)
    end = sessions._elapsed_start(day, minute + booking["minutes"], zone)
    until = min(v.account["expires"], v.account["sites"][site], member["until"])
    if (
        not start
        or not end
        or start.timestamp() <= v.db.now
        or end.timestamp() > until
        or end - start != timedelta(minutes=booking["minutes"])
    ):
        return False
    try:
        return lifecycle.allows_activity(
            v.db.practice, booking["patient"], booking["day"], office=v.policy["office"]
        )
    except patients.PatientNotFound:
        return False


def _upcoming(v, site, members):
    bookings = v.db.get("bookings", site, {})
    if not bookings:
        return {}
    location = v.policy["sites"][site].get("location")
    if not location or site not in v.account["sites"]:
        return {}
    sites = sessions._location_rows(v.policy["office"], selected=location)
    if not any(row.location_id == location and row.kind == "alf" for row in sites):
        return {}
    link = frappe.db.get_value(
        sessions.SESSION_LOCATION,
        {
            "name": location,
            "office": v.policy["office"],
            "alf_label": v.policy["sites"][site]["label"],
            "alf_contract_status": "contracted",
        },
        "alf_key",
        for_update=True,
    )
    if not link:
        return {}

    upcoming = {}
    for booking in sorted(bookings.values(), key=lambda item: (item["day"], item["slot"], item["resident"])):
        member = members.get(booking["resident"])
        if booking["location"] != location or not _eligible(v, site, member, booking):
            continue
        filters = {
            "name": booking["name"],
            "registry_practice": v.db.practice,
            "registry_office": v.policy["office"],
            "registry_patient": booking["patient"],
            "registry_provider": booking["provider"],
            "location": location,
            "day": booking["day"],
            "slot": booking["slot"],
            "stage": "scheduled",
            "mode": "in-person",
            "visit_type": desk.STANDARD_VISIT,
        }
        row = frappe.db.get_value(
            desk.APPOINTMENT, filters, ("modified", "events", "roster"), as_dict=True, for_update=True
        )
        if not row or row.roster != "[]" or v.db.get("duration", booking["name"]) != booking["minutes"]:
            continue
        # Bind a receipt to this occurrence, independent of the coordinator or login session.
        key = fingerprint(
            [site, filters, booking["admission"], booking["minutes"], str(row.modified), row.events]
        )
        label = f"{member['label']} · {booking['day']} {booking['slot']} · {booking['minutes']} min"
        upcoming[key] = (label, booking, v.db.get("acknowledgment", key))
    return upcoming


def append_visits(v, site, members, sections):
    visits = _upcoming(v, site, members)
    if not visits:
        return
    lines, pending = [v.zone], []
    for key, (label, _, receipt) in visits.items():
        if receipt:
            lines.append(label + " · Acknowledged")
        elif site in v.account.get("ack_sites", ()):
            pending.append((key, label))
        else:
            lines.append(label)
    actions, choices = [], []
    if pending:
        options, choices = v.select(pending, checked=False)
        actions.append(v.button("Review acknowledgment", "ack_review", {"site": site}, options=options))
    sections.append(section("Upcoming visits", lines, actions, choices))


def handle(v, command, data):
    site = data["site"]
    if command not in {"ack_review", "ack_confirm"} or site not in v.account.get("ack_sites", ()):
        raise frappe.PermissionError
    members = rounds._roster(v, site)
    visits = _upcoming(v, site, members)
    keys = v.selections if command == "ack_review" else data["keys"]
    if not keys or len(keys) != len(set(keys)) or any(key not in visits or visits[key][2] for key in keys):
        raise frappe.PermissionError
    if command == "ack_review":
        subjects = {visits[key][1]["resident"] for key in keys}
        rounds._audit_roster(v, site, sorted(subjects))
        actions = [
            v.button("Back to roster", "site", site),
            v.button("Confirm acknowledgment", "ack_confirm", {"site": site, "keys": keys}),
        ]
        lines = [
            v.zone,
            *(visits[key][0] for key in keys),
            "Acknowledging receipt does not change these appointments.",
        ]
        return v.render("Review selected visits", [section(v.policy["sites"][site]["label"], lines, actions)])

    # Revalidate the whole selection above before writing the first receipt under the practice lock.
    for key in keys:
        booking = visits[key][1]
        receipt = {"site": site, "name": booking["name"], "actor": v.user, "at": v.db.now}
        v.db.put("acknowledgment", key, receipt)
        if v.db.get("acknowledgment", key) != receipt:
            raise frappe.PermissionError
    v.message = "Acknowledged 1 visit." if len(keys) == 1 else f"Acknowledged {len(keys)} visits."
    return rounds.facility(v, "site", site)
