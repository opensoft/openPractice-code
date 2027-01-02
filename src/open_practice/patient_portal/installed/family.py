"""Independent registration decisions and all-or-none Session Desk reservations."""

import json
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import frappe

from ... import frappe_session_desk as desk
from ...registry import audit, lifecycle, patients, sessions
from ...registry.api import v1
from ...session_desk import _event
from .api import section
from .store import fingerprint


def _active_patient(v, patient, day):
    try:
        return lifecycle.allows_activity(v.db.practice, patient, day, office=v.policy["office"])
    except patients.PatientNotFound:
        # A retired role must not prevent access to other members of the household.
        return False


def people(view, operation):
    records = view.db.get("grant", view.user, {})
    return {
        ref: row
        for ref, row in records.items()
        if row["expires"] > view.db.now
        and operation in row["rights"]
        and _active_patient(view, row["patient"], view.policy["day"])
    }


def intake(v, command, data):
    forms = v.account["forms"]
    queue = v.db.get("intake", "pending", {})
    approved = v.db.get("grant", v.user, {})
    waiting = {r["ref"] for r in queue.values() if r["owner"] == v.user}
    available = {
        k: form
        for k, form in forms.items()
        if k not in waiting and k not in approved and form["until"] > v.db.now
    }
    if command == "submit":
        if not v.selections or not set(v.selections) <= available.keys():
            raise frappe.PermissionError
        for ref in v.selections:
            queue[uuid4().hex] = dict(owner=v.user, ref=ref, form=available[ref], submitted=v.db.now)
        v.db.put("intake", "pending", queue)
        v.message = "Submitted for independent review. Registration does not grant access."
        return home(v)
    options, choices = v.select((ref, item["label"]) for ref, item in available.items())
    actions = [v.button("Register selected", "submit", options=options)] if choices else []
    return v.render(
        "Add Login",
        [
            section(
                "Confirm household details",
                ["Review each registration separately.", f"{len(waiting)} awaiting review."],
                actions,
                choices,
            )
        ],
    )


def decisions(v, command, data):
    v.staff("review")
    queue = v.db.get("intake", "pending", {})
    if command == "approve":
        ticket = queue.get(data)
        if (
            not ticket
            or ticket["owner"] == v.user
            or not frappe.db.get_value("User", ticket["owner"], "enabled", for_update=True)
        ):
            raise frappe.PermissionError
        account = v.db.get("account", ticket["owner"])
        ref, form = ticket["ref"], ticket["form"]
        if (
            not account
            or account["expires"] <= v.db.now
            or account["forms"].get(ref) != form
            or not form.get("evidence")
            or form["until"] <= v.db.now
        ):
            raise frappe.PermissionError
        query = dict(practice_id=v.db.practice, legal_name={"single": form["name"]}, birth_date=form["dob"])
        lookup = v1._search(query, v.db.practice, uuid4().hex)
        if lookup["items"]:
            v.message = "Further identity review required."
        else:
            request = dict(
                **query,
                office_id=v.policy["office"],
                administrative_sex="unknown",
                registration_mode="new_party",
                match_check=lookup["match_check"],
            )
            registered = v1._register(request, v.db.practice, uuid4().hex)
            grants = v.db.get("grant", ticket["owner"], {})
            grants[ref] = dict(
                patient=registered["patient_id"],
                expires=form["until"],
                evidence=form["evidence"],
                reviewer=v.user,
                rights=form["rights"],
                label=form["label"],
                minutes=form["minutes"],
            )
            v.db.put("grant", ticket["owner"], grants)
            v.db.put("decision", data, dict(**ticket, reviewer=v.user, reviewed=v.db.now))
            del queue[data]
            v.db.put("intake", "pending", queue)
            v.message = "Registration approved."
    sections = []
    for key, ticket in queue.items():
        if ticket["owner"] == v.user:
            continue
        item = ticket["form"]
        sections.append(
            section(
                item["label"],
                [item["name"], item["dob"], item["relationship"], item["evidence"]],
                [v.button("Approve " + item["label"], "approve", key)],
            )
        )
    return v.render("Registration review", sections or [section("No pending registrations")])


def _viewer(v, row):
    return audit.PortalViewer(
        v.db.practice, v.policy["office"], fingerprint([v.user, row["evidence"]]), "activation"
    )


def _scope(v, row, booking):
    return dict(
        name=booking["name"],
        registry_practice=v.db.practice,
        registry_patient=row["patient"],
        registry_office=v.policy["office"],
    )


def _published(v):
    return sorted(set(v.policy.get("move_days", ())))


def _change_key(v, row, booking, appt):
    if not desk.enabled() or not sessions.shared_schedule(v.db.practice):
        return None
    minutes = booking["minutes"]
    if (
        str(appt.day) not in (v.policy["day"], *_published(v))
        or appt.registry_provider != v.policy["provider"]
        or appt.location != v.policy["clinic"]
        or appt.mode != "in-person"
        or appt.visit_type != desk.STANDARD_VISIT
        or appt.roster != "[]"
        or not appt.slot
        or desk.local_booking_minute(appt.slot) != appt.slot
        or type(minutes) is not int
        or not 15 <= minutes <= 60
        or v.db.get("duration", booking["name"]) != minutes
    ):
        return None
    start = sessions._elapsed_start(
        datetime.fromisoformat(str(appt.day)).date(), sessions._minute(appt.slot), ZoneInfo(v.zone)
    )
    if not start or start.timestamp() <= v.db.now:
        return None
    if start.timestamp() + minutes * 60 > min(v.account["expires"], row["expires"]):
        return None
    return fingerprint([_scope(v, row, booking), start.timestamp(), minutes, str(appt.modified), appt.events])


def _scheduled_visits(v):
    fields = (
        "stage",
        "day",
        "slot",
        "registry_provider",
        "location",
        "mode",
        "visit_type",
        "modified",
        "events",
        "roster",
    )
    for row in v.db.get("grant", v.user, {}).values():
        if "visits" not in row["rights"] or row["expires"] <= v.db.now:
            continue
        for booking in v.db.get("visits", row["patient"], []):
            appt = frappe.db.get_value(
                desk.APPOINTMENT, _scope(v, row, booking), fields, as_dict=True, for_update=True
            )
            if not appt or appt.stage != "scheduled":
                continue
            if _active_patient(v, row["patient"], str(appt.day)):
                yield row, booking, appt


def _calendar(v):
    appointments, cancellable, movable = [], {}, {}
    for row, booking, appt in _scheduled_visits(v):
        line = f"{row['label']} · {appt.day} {appt.slot} · {booking['minutes']} min · {appt.stage}"
        appointments.append((line, row))
        rights = row["rights"]
        can_move = (
            "move" in rights and "schedule" in rights and any(day > str(appt.day) for day in _published(v))
        )
        if "cancel" not in rights and not can_move:
            continue
        key = _change_key(v, row, booking, appt)
        if not key:
            continue
        entry = (line, row, booking, appt)
        if "cancel" in rights:
            cancellable[key] = entry
        if can_move:
            movable[key] = entry
    return appointments, cancellable, movable


def _record_calendar(v, items):
    # Only subjects actually shown in the prepared response are calendar reads.
    for row in {row["patient"]: row for _, row, *_ in items}.values():
        audit.record_portal_response(
            _viewer(v, row),
            practice_id=v.db.practice,
            office_id=v.policy["office"],
            action="calendar",
            subjects=[row["patient"]],
        )


def _retirement_events(v, appt, reason):
    events = json.loads(appt.events or "[]")
    if not isinstance(events, list) or not events or not isinstance(events[-1], dict):
        raise frappe.PermissionError
    if events[-1].get("stage") != "scheduled":
        raise frappe.PermissionError
    events.append({**_event("cancelled"), "recorded_by": v.user, "reason": reason})
    return json.dumps(events)


def _retire(v, selected, replacements=None):
    # The practice and all reviewed Desk rows remain locked until the transport commits.
    reason = "moved" if replacements else "requested"
    pending = [(row, booking, _retirement_events(v, appt, reason)) for _, row, booking, appt in selected]
    for row, booking, events in pending:
        frappe.db.set_value(desk.APPOINTMENT, booking["name"], {"stage": "cancelled", "events": events})
        subjects = [row["patient"], booking["name"]]
        if replacements:
            subjects.append(replacements[booking["name"]])
        audit.record_event(
            _viewer(v, row),
            action="move_session" if replacements else "cancel_session",
            request_id=uuid4().hex,
            subjects=subjects,
            before={"stage": "scheduled"},
            after={"stage": "cancelled"},
        )
    for row, booking, events in pending:
        saved = frappe.db.get_value(
            desk.APPOINTMENT, _scope(v, row, booking), ("stage", "events"), as_dict=True, for_update=True
        )
        if not saved or saved.stage != "cancelled" or saved.events != events:
            raise frappe.PermissionError
    v.db.revise()


def changes(v, command, data):
    _, choices, _ = _calendar(v)
    if command == "cancel_pick" and choices:
        _record_calendar(v, choices.values())
        options, boxes = v.select(((key, item[0]) for key, item in choices.items()), checked=False)
        actions = [v.button("Review cancellation", "cancel_review", options=options)]
        return v.render("Choose visits to cancel", [section("Select appointments", [v.zone], actions, boxes)])
    keys = v.selections if command == "cancel_review" else data
    if not keys or len(set(keys)) != len(keys) or not set(keys) <= choices.keys():
        v.message = "Select current appointments to cancel. No visits changed."
        return home(v)
    selected = [choices[key] for key in keys]
    if command == "cancel_review":
        _record_calendar(v, selected)
        actions = [
            v.button("Keep appointments", "home"),
            v.button("Confirm cancellation", "cancel_confirm", keys),
        ]
        lines = [item[0] for item in selected]
        return v.render(
            "Review selected visits", [section(f"Cancel these visits? · {v.zone}", lines, actions)]
        )
    if command != "cancel_confirm":
        raise frappe.PermissionError
    _retire(v, selected)
    count = len(selected)
    v.message = "Cancelled 1 appointment." if count == 1 else f"Cancelled {count} appointments."
    return home(v)


def home(v):
    grants = people(v, "view")
    actions = [v.button("Add Login", "intake")] if v.account["forms"] else []
    if people(v, "schedule"):
        actions.append(v.button("Schedule family", "family"))
    sections = []
    if actions or grants:
        names = [row["label"] for row in grants.values()]
        if v.account["forms"] and not names:
            names.append("Choose Add Login to submit household registrations for review.")
        sections.append(section("Family", names, actions))
    sites = [
        v.button(v.policy["sites"][s]["label"], "site", s)
        for s, until in v.account["sites"].items()
        if until > v.db.now and s in v.policy["sites"]
    ]
    if sites:
        sections.append(section("Facility rosters", actions=sites))
    tasks = [
        v.button(label, op)
        for grant, label, op in (
            ("review", "Review registrations", "review"),
            ("plan", "Plan rounds", "plan"),
        )
        if grant in v.account["staff"]
    ]
    if tasks:
        sections.append(section("Practice", actions=tasks))
    appointments, cancellable, movable = _calendar(v)
    if appointments:
        _record_calendar(v, appointments)
        actions = [v.button("Choose visits to cancel", "cancel_pick")] if cancellable else []
        if movable:
            actions.append(v.button("Choose visits to move", "move_pick"))
        sections.append(section("Confirmed appointments", [line for line, _ in appointments], actions))
    return v.render("My Accounts", sections)


def clock(minute):
    return f"{minute // 60:02d}:{minute % 60:02d}"


def terms(v, refs):
    grants = people(v, "schedule")
    if not refs or len(set(refs)) != len(refs) or not set(refs) <= grants.keys():
        raise frappe.PermissionError
    return [
        (grants[ref]["patient"], grants[ref]["minutes"], grants[ref]["evidence"], grants[ref]["expires"])
        for ref in refs
    ]


def candidate(v, visits, *, day=None):
    p = v.policy
    office = p["office"]
    if (
        not sessions.shared_schedule(v.db.practice)
        or not desk.enabled()
        or not sessions._clinicians(v.db.practice, selected=p["provider"])
        or not sessions._location_rows(office, selected=p["clinic"])
    ):
        return None
    # Search once per contiguous block. Revalidate the same reviewed block on confirmation.
    if any(type(minutes) is not int or not 15 <= minutes <= 60 for _, minutes, _, _ in visits):
        return None
    total = sum(minutes for _, minutes, _, _ in visits)
    snapshot = {}
    for start in range(p["start"], min(p["end"], 1440) - total + 1, 5):
        items = block(v, visits, start, snapshot, day=day)
        if items:
            return items
    return None


def block(v, visits, cursor, snapshot, *, day=None):
    p = v.policy
    office = p["office"]
    items = []
    day = datetime.fromisoformat(day or p["day"]).date()
    zone = ZoneInfo(v.zone)
    for patient, minutes, _, expires in visits:
        start = sessions._elapsed_start(day, cursor, zone)
        end = sessions._elapsed_start(day, cursor + minutes, zone)
        if (
            not start
            or not end
            or start.timestamp() <= v.db.now
            or end.timestamp() > min(expires, v.account["expires"])
            or end - start != timedelta(minutes=minutes)
        ):
            return None
        item = dict(
            registry_practice=v.db.practice,
            registry_office=office,
            registry_patient=patient,
            registry_provider=p["provider"],
            location=p["clinic"],
            mode="in-person",
            day=day.isoformat(),
            slot=clock(cursor),
            roster="[]",
            visit_type=desk.STANDARD_VISIT,
        )
        if not sessions.capacity_available(
            frappe.db, {**item, "portal_minutes": minutes}, zone=v.zone, snapshot=snapshot
        ):
            return None
        items.append(item)
        cursor += minutes
    return items


def _save_visits(v, items, visits):
    references = []
    for item, (patient, minutes, evidence, _) in zip(items, visits):
        reference = "group-" + uuid4().hex
        if desk.save_session_booking(reference, item) != reference:
            raise frappe.PermissionError
        v.db.put("duration", reference, minutes)
        prior = v.db.get("visits", patient, [])
        v.db.put("visits", patient, prior + [dict(name=reference, minutes=minutes)])
        viewer = audit.PortalViewer(
            v.db.practice, v.policy["office"], fingerprint([v.user, evidence]), "activation"
        )
        audit.record_event(
            viewer,
            action="book_session",
            request_id=uuid4().hex,
            subjects=[patient, reference],
            after=dict(minutes=minutes, day=item["day"], slot=item["slot"]),
        )
        references.append(reference)
    return references


def schedule(v, command, data):
    grants = people(v, "schedule")
    if not grants:
        raise frappe.PermissionError
    if command == "family":
        options, choices = v.select(
            (ref, g["label"] + " · " + str(g["minutes"]) + " min") for ref, g in grants.items()
        )
        return v.render(
            "Schedule family",
            [
                section(
                    "Select patients",
                    actions=[v.button("Find appointments", "find", options=options)],
                    choices=choices,
                )
            ],
        )
    refs = v.selections if command == "find" else data["refs"]
    visits = terms(v, refs)
    items = candidate(v, visits)
    signature = fingerprint([v.zone, items, visits])
    if not items or (command == "confirm" and signature != data["signature"]):
        v.message = "That block is unavailable. No appointments were added."
        return home(v)
    if command == "find":
        lines = [
            f"{item['slot']} · {grants[ref]['label']} · {grants[ref]['minutes']} min"
            for item, ref in zip(items, refs)
        ]
        lines.append(f"Same clinician · {v.zone}. No time is reserved until confirmation.")
        return v.render(
            "Consecutive appointments",
            [
                section(
                    v.policy["day"],
                    lines,
                    [v.button("Confirm appointments", "confirm", dict(refs=refs, signature=signature))],
                )
            ],
        )
    if len({patient for patient, *_ in visits}) != len(visits):
        raise frappe.PermissionError
    _save_visits(v, items, visits)
    v.db.revise()
    v.message = f"{len(items)} appointments confirmed together."
    return home(v)


def _replacement(v, selected):
    visits = [
        (row["patient"], booking["minutes"], row["evidence"], row["expires"])
        for _, row, booking, _ in selected
    ]
    # A patient may have two distinct appointments. Each source can be replaced only once.
    if len({booking["name"] for _, _, booking, _ in selected}) != len(selected):
        return None
    last = max(str(appt.day) for _, _, _, appt in selected)
    for day in _published(v):
        if day <= last or datetime.fromisoformat(day).weekday() != 0:
            continue
        if not all(_active_patient(v, patient, day) for patient, *_ in visits):
            continue
        items = candidate(v, visits, day=day)
        if items:
            return visits, items
    return None


def move(v, command, data):
    _, _, choices = _calendar(v)
    if command == "move_pick" and choices:
        _record_calendar(v, choices.values())
        options, boxes = v.select(((key, item[0]) for key, item in choices.items()), checked=False)
        actions = [v.button("Review new times", "move_review", options=options)]
        return v.render("Choose visits to move", [section("Select appointments", [v.zone], actions, boxes)])

    keys = v.selections if command == "move_review" else (data or {}).get("keys")
    if not keys or len(set(keys)) != len(keys) or not set(keys) <= choices.keys():
        v.message = "Select current appointments to move. No visits changed."
        return home(v)
    selected = [choices[key] for key in keys]
    proposal = _replacement(v, selected)
    if not proposal:
        v.message = "No later consecutive times are available. No visits changed."
        return home(v)
    visits, items = proposal
    signature = fingerprint([v.zone, keys, visits, items])
    if command == "move_review":
        _record_calendar(v, selected)
        lines = [
            f"{row['label']} · {old.day} {old.slot} to {new['day']} {new['slot']} · {booking['minutes']} min"
            for (_, row, booking, old), new in zip(selected, items)
        ]
        lines.append("Your current appointments stay in place until you confirm.")
        actions = [
            v.button("Keep appointments", "home"),
            v.button("Confirm move", "move_confirm", {"keys": keys, "signature": signature}),
        ]
        return v.render(
            "Review replacement appointments", [section(f"Same clinician · {v.zone}", lines, actions)]
        )
    if command != "move_confirm" or signature != data["signature"]:
        v.message = "Those times have changed. No visits moved."
        return home(v)

    # Keep every original scheduled until the entire replacement block is saved.
    # The portal owns one locked Desk transaction, including history and audit.
    references = _save_visits(v, items, visits)
    replacements = {}
    for (_, row, booking, _), reference, item in zip(selected, references, items):
        filters = dict(item, name=reference)
        if frappe.db.get_value(desk.APPOINTMENT, filters, "stage", for_update=True) != "scheduled":
            raise frappe.PermissionError
        replacements[booking["name"]] = reference
        v.db.put("replacement", booking["name"], reference)
    _retire(v, selected, replacements)
    v.message = "Moved 1 appointment." if len(items) == 1 else f"Moved {len(items)} appointments."
    return home(v)
