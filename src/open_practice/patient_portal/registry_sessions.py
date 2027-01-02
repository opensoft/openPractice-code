"""Session Desk owner for the isolated portal. Never grants a staff identity to a patient."""

import json
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import frappe

from open_practice import frappe_session_desk as desk
from open_practice.registry import lifecycle, sessions
from open_practice.session_desk import STAGES, TransitionConflict, _event
from open_practice.session_desk_staffing import STANDARD_VISIT

from .workflows import Held, SlotTaken, digest, opaque, require


@dataclass(frozen=True)
class Publication:
    provider_id: str
    location_id: str
    mode: str


class _OfferRead:
    """A single locked list projection. Never passed to the reservation writer."""

    def __init__(self):
        self.lookups = {}
        self.days = {}

    def get_values(self, table, filters, fields, **options):
        # Use the Desk's overlap logic, including its adjacent-day checks, but
        # fetch each practice day only once across offers and source visits.
        operator, days = filters["day"]
        require(table == desk.APPOINTMENT and operator == "in")
        rows = []
        for day in days:
            key = (filters["registry_practice"], day)
            if key not in self.days:
                self.days[key] = frappe.db.get_values(table, {**filters, "day": day}, fields, **options)
            rows.extend(self.days[key])
        return rows


def _lookup(batch, key, reader):
    if batch is None:
        return reader()
    if key not in batch.lookups:
        batch.lookups[key] = reader()
    return batch.lookups[key]


def _patient_labels(practice):
    """Keep raw names when unique. Number namesakes consistently across offers and visits."""
    rows = sessions._clinicians(practice, include_raw=True)
    taken = {sessions._location_key(row["raw_label"]) for row in rows}
    labels = {}
    for row in sorted(rows, key=lambda item: item["provider_id"]):
        raw = label = row["raw_label"]
        if raw != row["label"]:
            number = 0
            while sessions._location_key(label) in taken:
                number += 1
                label = f"{raw} (clinician {number})"
            taken.add(sessions._location_key(label))
        labels[row["provider_id"]] = (raw, row["label"], label)
    return labels


class RegistrySchedule:
    """Use the same practice lock, DB transaction and live roster as staff.

    The isolated practice publishes standard, quarter-hour visits only. A move
    keeps the portal thread and calendar UID, but gets a separate Desk occurrence
    so a staff action from the old screen cannot advance the replacement.
    """

    def __init__(self, connection, publications):
        self.db = connection
        self.publications = publications
        self._reconciled_at = None
        self._listed = {}
        self._labels = None

    def _names(self, practice, provider):
        # Display only. The selected clinician is always checked again under lock.
        if self._labels is None:
            self._labels = _patient_labels(practice)
        return self._labels.get(provider)

    def _display(self, booking, offer):
        provider = booking["registry_provider"]
        names = self._names(booking["registry_practice"], provider)
        if names and offer["clinician"] in names[:2]:
            return names[2]
        # Previously booked providers can retire or change their names.
        label = offer["clinician"]
        suffix = f" ({provider})"
        while label.endswith(suffix):
            label = label.removesuffix(suffix)
        return label

    def _booking(self, patient, offer, *, batch=None):
        practice, office = patient["practice"], patient["office"]
        require(desk.enabled() and sessions.shared_schedule(practice) and practice == self.db.practice == offer["practice"]
                and office == offer["office"])
        publication = self.publications.get(offer["id"])
        require(publication and publication.mode in ("in-person", "telemedicine"))
        zone = _lookup(batch, ("zone", practice), lambda: frappe.db.get_value(
            "Registry Practice", practice, "time_zone", for_update=True,
        ))
        require(zone and zone == offer["zone"])
        require(type(offer["starts"]) is int and type(offer["ends"]) is int)
        try:
            start = datetime.fromtimestamp(offer["starts"], ZoneInfo(zone))
        except (OverflowError, OSError, ValueError) as exc:
            raise Held() from exc
        require(start.replace(fold=0).utcoffset() == start.replace(fold=1).utcoffset()
                and start.second == 0 and start.minute % 15 == 0 and offer["ends"] - offer["starts"] == 900)
        return dict(registry_practice=practice, registry_office=office, registry_patient=patient["id"],
                    registry_provider=publication.provider_id, location=publication.location_id,
                    mode=publication.mode, day=start.date().isoformat(), slot=start.strftime("%H:%M"),
                    visit_type=STANDARD_VISIT, roster="[]")

    def reconcile(self, patient, now):
        """Attach a published staff occurrence once, under the same practice lock.

        Do not infer a clinician, location or change window from display text.
        Unpublished or ambiguous occurrences still consume native capacity.
        """
        practice, office, key = patient["practice"], patient["office"], patient["id"]
        require(practice == self.db.practice and sessions.shared_schedule(practice))
        offers = self.db.execute(
            "SELECT * FROM slots WHERE practice=? AND office=? AND enabled=1", (practice, office),
        )
        fields = ("registry_practice", "registry_office", "registry_patient", "registry_provider",
                  "location", "mode", "day", "slot", "visit_type", "roster")
        self._reconciled_at = now
        self._listed = {}
        self._labels = None
        batch = _OfferRead()
        matches = {}
        for offer in offers:
            if offer["id"] in self.publications:
                try:
                    booking = self._booking(patient, offer, batch=batch)
                except Held:
                    continue  # An unusable publication cannot identify a Desk visit.
                matches.setdefault(tuple(booking[k] for k in fields), []).append(offer)
        rows = frappe.db.get_values(
            desk.APPOINTMENT, {"registry_practice": practice, "registry_office": office,
                               "registry_patient": key, "stage": "scheduled"},
            ("name", *fields, "stage"), as_dict=True, for_update=True,
        )
        matched = {}
        for row in rows:
            candidates = matches.get(tuple(str(row[k]) for k in fields), [])
            if len(candidates) == 1 and row.stage == "scheduled":
                matched[row.name] = candidates[0]
        linked = self.db.linked_appointments(list(matched))
        for reference, offer in matched.items():
            if reference in linked:
                continue
            try:
                self._eligible(patient, offer, batch=batch)
            except Held:
                continue
            thread = opaque()
            self.db.execute("INSERT INTO visits VALUES(?,?,?,'confirmed',1,?,1)",
                            (thread, key, offer["id"], str(uuid4())))
            self.db.bind(thread, reference)
            self.db.execute("INSERT INTO history VALUES(?,?,?,?)", (thread, None, offer["id"], now))
            self.db.execute("INSERT INTO audit VALUES(?,?,?,?,?)",
                            (now, "schedule", key, "appointment", "linked"))

    def _locked_occurrence(self, patient, visit):
        booking = self._booking(patient, visit)
        reference = self.db.appointment(visit["thread"])
        require(reference)
        row = desk._one(desk.APPOINTMENT, reference, (*booking, "stage", "events"), for_update=True)
        self._check_row(reference, booking, row)
        return booking, row

    @staticmethod
    def _check_row(reference, booking, row):
        require(row and row.name == reference and all(str(row[key]) == value for key, value in booking.items()))
        require(row.stage == json.loads(row.events)[-1]["stage"])

    def _historical(self, visit):
        return visit["state"] == "cancelled" or (
            self._reconciled_at is not None
            and type(visit["ends"]) is int
            and visit["ends"] <= self._reconciled_at
        )

    def verify_many(self, patient, visits):
        """A list shares locked lookups. Actions still lock and verify their single occurrence."""
        self._listed = {}
        if len(visits) == 1:
            visit = visits[0]
            try:
                booking, row = self._locked_occurrence(patient, visit)
                self._check_stage(visit, row)
            except Held:
                if not self._historical(visit):
                    raise
                visits.clear()
                return
            # Errors from writes during projection must abort the command.
            self._project(patient, visit, booking, row, self._reconciled_at)
            return
        batch = _OfferRead()
        bookings = {}
        for visit in visits:
            try:
                bookings[visit["thread"]] = self._booking(patient, visit, batch=batch)
            except Held:
                # A retired publication no longer authorizes a history row.
                if not self._historical(visit):
                    raise
        refs = self.db.appointments(patient["id"], list(bookings)) if bookings else {}
        refs = {k: v for k, v in refs.items() if v}
        require(len(set(refs.values())) == len(refs))
        if not refs:
            require(all(self._historical(v) for v in visits))
            visits.clear()
            return
        rows = frappe.db.get_values(
            desk.APPOINTMENT, {"registry_practice": patient["practice"], "name": ["in", list(refs.values())]},
            ("name", *next(iter(bookings.values())), "stage", "events"), as_dict=True, for_update=True,
        )
        by_name = {row.name: row for row in rows}
        verified = []
        for visit in visits:
            thread = visit["thread"]
            try:
                require(thread in refs and thread in bookings)
                ref, booking = refs[thread], bookings[thread]
                row = by_name.get(ref)
                self._check_row(ref, booking, row)
                self._check_stage(visit, row)
            except Held:
                if self._historical(visit):
                    continue
                raise
            self._project(patient, visit, booking, row, self._reconciled_at)
            verified.append(visit)
        visits[:] = verified
        self._listed = {v["thread"]: refs[v["thread"]] for v in verified}

    def verify(self, patient, visit, *, now=None):
        booking, row = self._locked_occurrence(patient, visit)
        self._check_stage(visit, row)
        self._project(patient, visit, booking, row, now)

    @staticmethod
    def _check_stage(visit, row):
        if visit["state"] == "cancelled":
            require(row.stage == "cancelled")
        else:
            require(row.stage == "scheduled" or row.stage in STAGES[1:])

    def _project(self, patient, visit, booking, row, now):
        visit["clinician"] = self._display(booking, visit)
        if visit["state"] != "cancelled" and row.stage != "scheduled":
            # Staff may have checked the patient in since the last page load.
            # Keep the rest of the record usable, but retire pre-visit actions.
            if visit["state"] == "pending":
                self._supersede(patient, visit, row.stage, self._reconciled_at if now is None else now)
            visit.update(eligible=0, state=row.stage)

    def _supersede(self, patient, visit, stage, now):
        """Desk progression wins over an unreviewed request. This is not a cancellation."""
        require(now is not None)
        key, thread = patient["id"], visit["thread"]
        changed = self.db.execute(
            "UPDATE visits SET eligible=0,state=?,version=version+1 WHERE patient=? AND id=? "
            "AND state='pending' AND version=?", (stage, key, thread, visit["version"]),
        )
        require(changed.rowcount == 1)
        pending = self.db.execute(
            "UPDATE commands SET outcome='superseded' WHERE patient=? AND visit=? AND outcome='pending'",
            (key, thread),
        )
        require(pending.rowcount == 1)
        self.db.execute("INSERT INTO audit VALUES(?,?,?,?,?)", (now, "schedule", key, "cancel", "superseded"))
        visit["version"] += 1

    def _eligible(self, patient, offer, *, batch=None):
        booking = self._booking(patient, offer, batch=batch)
        practice, office = patient["practice"], patient["office"]
        require(_lookup(batch, ("office", office), lambda: frappe.db.get_value(
            "Registry Office", {"practice": practice, "name": office, "active": 1}, "name", for_update=True,
        )) == office)
        require(_lookup(batch, ("activity", booking["day"]), lambda: lifecycle.allows_activity(
            practice, patient["id"], booking["day"], office=office,
        )))
        provider = booking["registry_provider"]
        providers = _lookup(batch, ("provider", provider), lambda: sessions._clinicians(practice, selected=provider))
        require(len(providers) == 1 and providers[0]["provider_id"] == provider)
        raw = providers[0]["label"]
        if raw != offer["clinician"]:
            names = self._names(practice, provider)
            require(names and names[:2] == (raw, offer["clinician"]))
        selected = booking["location"] if batch is None else None
        sites = _lookup(batch, ("sites", office), lambda: sessions._location_rows(office, selected=selected))
        require(any(site.location_id == booking["location"] and site.label == offer["location"] for site in sites))
        return booking

    def choices(self, patient, offers, targets):
        batch = _OfferRead()
        prior = {thread: (self._listed.get(thread) or self.db.appointment(thread)) if thread else None
                 for thread in targets}
        choices = {thread: [] for thread in targets}
        snapshot = {}
        for offer in offers:
            try:
                booking = self._eligible(patient, offer, batch=batch)
            except Held:
                continue
            displayed = dict(offer, clinician=self._display(booking, offer))
            allowed = sessions.available_sources(
                batch, booking, prior.values(), zone=offer["zone"], snapshot=snapshot,
            )
            for thread, previous in targets.items():
                if previous != offer["id"] and prior[thread] in allowed:
                    choices[thread].append(displayed)
        return choices

    def available(self, patient, offer, exclude, *, override):
        booking = self._eligible(patient, offer)
        # Include staff-entered visits at other offices or in other modes.
        prior = self.db.appointment(exclude) if exclude else None
        if not sessions.capacity_available(frappe.db, booking, previous=prior, override=override, zone=offer["zone"]):
            raise SlotTaken()

    def save(self, patient, thread, offer, previous):
        booking = self._booking(patient, offer)
        replacing = None
        if previous:
            require(previous["thread"] == thread and previous["state"] == "confirmed" and previous["eligible"])
            source, row = self._locked_occurrence(patient, previous)
            require(row.stage == "scheduled" and source != booking)
            replacing = row.name
        reference = "visit-" + digest(opaque())
        try:
            saved = desk.save_session_booking(reference, booking, replacing=replacing)
        except TransitionConflict:
            raise Held() from None
        # Never claim a pre-existing staff visit through natural-key matching.
        require(saved == reference)
        if previous:
            self.retire(previous, "moved")
        self.db.bind(thread, reference)

    def retire(self, visit, reason):
        reference = self.db.appointment(visit["thread"])
        row = desk._one(desk.APPOINTMENT, reference, ("stage", "events"), for_update=True)
        require(row and row.name == reference and row.stage == "scheduled")
        events = json.loads(row.events)
        require(events[-1]["stage"] == "scheduled")
        events.append({**_event("cancelled"), "recorded_by": frappe.session.user, "reason": reason})
        frappe.db.set_value(desk.APPOINTMENT, reference, {"stage": "cancelled", "events": json.dumps(events)})
