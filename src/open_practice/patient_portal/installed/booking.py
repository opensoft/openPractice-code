"""Transactional staff booking of reviewed visits in the disposable practice."""

from datetime import date, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import frappe

from ... import frappe_session_desk as desk
from ...group_scheduling import GroupSchedule, Need
from ...registry import audit, lifecycle, patients, sessions
from . import rounds, store
from .api import section


def _resources(v, facility, provider):
    """Recheck the exact site, contract and named clinician under their registry locks."""
    office = v.policy["office"]
    location = facility["location"]
    sites = sessions._location_rows(office, selected=location)
    if not any(row.location_id == location and row.kind == "alf" for row in sites):
        return None
    agreement = frappe.db.get_value(
        sessions.SESSION_LOCATION,
        {"office": office, "name": location, "alf_key": ["is", "set"]},
        ("alf_label", "alf_contract_status", "alf_revision"),
        as_dict=True,
        for_update=True,
    )
    if (
        not agreement
        or agreement.alf_label != facility["label"]
        or agreement.alf_contract_status != "contracted"
    ):
        return None
    providers = sessions._clinicians(v.db.practice, selected=provider)
    if len(providers) != 1 or providers[0]["provider_id"] != provider:
        return None
    return providers[0]["label"], agreement.alf_revision


def _appointment(v, item):
    return {
        "registry_practice": v.db.practice,
        "registry_office": v.policy["office"],
        "registry_patient": item["patient"],
        "registry_provider": item["provider"],
        "location": item["location"],
        "mode": "in-person",
        "day": item["day"],
        "slot": item["slot"],
        "roster": "[]",
        "visit_type": desk.STANDARD_VISIT,
    }


def _active_patient(v, patient, day, activity):
    if (patient, day) not in activity:
        try:
            activity[patient, day] = lifecycle.allows_activity(
                v.db.practice, patient, day, office=v.policy["office"]
            )
        except patients.PatientNotFound:
            activity[patient, day] = False
    return activity[patient, day]


def _allocate(v, site, requests, members, windows, booked):
    planner = GroupSchedule(
        v.db.practice,
        authorize=lambda actor, scope, ref: actor == v.user and scope == site and ref in members,
        windows=lambda: (),
    )
    planner.add_to_rounds(
        v.user,
        site,
        [
            Need(
                row["resident"],
                key,
                row["minutes"],
                day=date.fromisoformat(row["day"]) if row.get("day") else None,
            )
            for key, row in requests.items()
        ],
    )
    zone = ZoneInfo(v.zone)
    authorized_until = min(v.account["expires"], v.account["sites"].get(site, 0))
    snapshot, candidates, activity = {}, {}, {}
    occupied = {(item["patient"], item["day"]) for item in booked.values()}

    busy = set()

    def eligible(need, shift, first, last):
        busy.discard(need.reference)
        member = members[need.patient]
        patient = member.get("patient")
        start = sessions._elapsed_start(shift.day, first, zone)
        end = sessions._elapsed_start(shift.day, last, zone)
        if (
            not patient
            or not 15 <= need.minutes <= 60
            or not start
            or not end
            or end - start != timedelta(minutes=need.minutes)
            or start.timestamp() <= v.db.now
            or start.timestamp() < member["start"]
            or end.timestamp() > min(member["until"], authorized_until)
        ):
            return False
        day = shift.day.isoformat()
        if (patient, day) in occupied:
            return False
        if not _active_patient(v, patient, day, activity):
            return False
        item = {
            "resident": need.patient,
            "admission": member["start"],
            "patient": patient,
            "day": day,
            "slot": f"{first // 60:02d}:{first % 60:02d}",
            "minutes": need.minutes,
            "provider": shift.provider,
            "location": v.policy["sites"][site]["location"],
        }
        booking = {**_appointment(v, item), "portal_minutes": need.minutes}
        if not sessions.capacity_available(frappe.db, booking, zone=v.zone, snapshot=snapshot):
            busy.add(need.reference)
            return False
        occupied.add((patient, day))
        candidates[need.reference] = item
        return True

    result = planner.plan_rounds(
        v.user, site, windows, eligible=eligible, retry_busy=lambda need: need.reference in busy
    )
    return {need.reference: candidates[need.reference] for need, _ in result.assigned}


def proposal(v, site, requests, *, preview=None):
    """Recompute the precise reviewed set. A new call never reuses a capacity snapshot."""
    facility = v.policy["sites"][site]
    if (
        not requests
        or not facility.get("location")
        or not desk.enabled()
        or not sessions.shared_schedule(v.db.practice)
    ):
        return None
    try:
        if store.site() != v.db.practice:
            return None
    except frappe.DoesNotExistError:
        return None
    (window,) = facility["capacity"]
    resources = _resources(v, facility, window["provider"])
    if not resources:
        return None
    booked = v.db.get("bookings", site, {})
    members = rounds.active(v.db, v.policy, site)
    if booked.keys() & requests.keys() or any(
        r["resident"] not in members or members[r["resident"]]["start"] != r["admission"]
        for r in requests.values()
    ):
        return None
    windows, _, state = preview if preview is not None else rounds.site_windows(v, site, [], None)
    assigned = _allocate(v, site, requests, members, windows, booked)
    if not assigned:
        return None
    digest = store.fingerprint(
        [
            v.user,
            v.db.practice,
            v.policy["office"],
            site,
            facility,
            v.zone,
            resources,
            state,
            requests,
            booked,
            v.db.get("counter", "calendar", 0),
            assigned,
        ]
    )
    lines = [f"{resources[0]} · {v.zone}"]
    for item in assigned.values():
        label = members[item["resident"]]["label"]
        lines.append(f"{item['day']} · {item['slot']} · {label} · {item['minutes']} min")
    lines.append(f"{len(assigned)} to book · {len(requests) - len(assigned)} still pending")
    return digest, lines, assigned


def offer(v, site, requests, actions, *, preview=None):
    """Called from the authorized practice plan. No button for unlinked facilities."""
    result = proposal(v, site, requests, preview=preview)
    if result:
        label = v.policy["sites"][site]["label"]
        actions.append(
            v.button(f"Review visits · {label}", "book_review", {"site": site, "digest": result[0]})
        )


def _save(v, site, actor, assigned):
    booked = v.db.get("bookings", site, {})
    if booked.keys() & assigned.keys():
        raise frappe.PermissionError
    for key, item in assigned.items():
        name = "group-" + uuid4().hex
        if desk.save_session_booking(name, _appointment(v, item)) != name:
            raise frappe.PermissionError
        v.db.put("duration", name, item["minutes"])
        if v.db.get("duration", name) != item["minutes"]:
            raise frappe.PermissionError
        booked[key] = dict(item, name=name)
        audit.record_event(
            actor,
            action="book_session",
            request_id=uuid4().hex,
            subjects=[item["patient"], name],
            after={
                "day": item["day"],
                "slot": item["slot"],
                "minutes": item["minutes"],
                "provider": item["provider"],
                "location": item["location"],
            },
        )
    v.db.put("bookings", site, booked)
    if v.db.get("bookings", site) != booked:
        raise frappe.PermissionError
    (window,) = v.policy["sites"][site]["capacity"]
    for day in sorted({item["day"] for item in assigned.values()}):
        store.reserve_shift(v, site, day, window)
    v.db.revise()


def handle(v, command, data):
    actor = v.staff("plan")
    site = data["site"]
    if site not in v.policy["sites"] or command not in {"book_review", "book_confirm"}:
        raise frappe.PermissionError
    result = proposal(v, site, rounds.current(v, site))
    if not result or result[0] != data["digest"]:
        raise frappe.PermissionError
    _, lines, assigned = result
    label = v.policy["sites"][site]["label"]
    if command == "book_review":
        actions = [
            v.button("Keep requests", "plan"),
            v.button(f"Confirm visits · {label}", "book_confirm", data),
        ]
        return v.render("Review rounds visits", [section(label, lines, actions)])
    # The authenticated transport owns commit and rollback for the whole site.
    _save(v, site, actor, assigned)
    count = len(assigned)
    noun = "visit" if count == 1 else "visits"
    v.message = f"Booked {count} {noun} for {label}."
    return rounds.plan(v)
