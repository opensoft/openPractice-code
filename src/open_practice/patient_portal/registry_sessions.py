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


class RegistrySchedule:
    """Use the same practice lock, DB transaction and live roster as staff.

    The isolated practice publishes standard, quarter-hour visits only. A move
    keeps the portal thread and calendar UID, but gets a separate Desk occurrence
    so a staff action from the old screen cannot advance the replacement.
    """

    def __init__(self, connection, publications):
        self.db = connection
        self.publications = publications

    def _booking(self, patient, offer):
        practice, office = patient["practice"], patient["office"]
        require(desk.enabled() and sessions.shared_schedule(practice) and practice == self.db.practice == offer["practice"]
                and office == offer["office"])
        publication = self.publications.get(offer["id"])
        require(publication and publication.mode in ("in-person", "telemedicine"))
        zone = frappe.db.get_value("Registry Practice", practice, "time_zone", for_update=True)
        require(zone and zone == offer["zone"])
        start = datetime.fromtimestamp(offer["starts"], ZoneInfo(zone))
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
        matches = {}
        for offer in offers:
            if offer["id"] in self.publications:
                booking = self._booking(patient, offer)
                matches.setdefault(tuple(booking[k] for k in fields), []).append(offer)
        rows = frappe.db.get_values(
            desk.APPOINTMENT, {"registry_practice": practice, "registry_office": office,
                               "registry_patient": key, "stage": "scheduled"},
            ("name", *fields, "stage"), as_dict=True, for_update=True,
        )
        for row in rows:
            candidates = matches.get(tuple(str(row[k]) for k in fields), [])
            if len(candidates) != 1 or row.stage != "scheduled" or self.db.linked(row.name):
                continue
            offer, = candidates
            self._eligible(patient, offer)
            thread = opaque()
            self.db.execute("INSERT INTO visits VALUES(?,?,?,'confirmed',1,?,1)",
                            (thread, key, offer["id"], str(uuid4())))
            self.db.bind(thread, row.name)
            self.db.execute("INSERT INTO history VALUES(?,?,?,?)", (thread, None, offer["id"], now))
            self.db.execute("INSERT INTO audit VALUES(?,?,?,?,?)",
                            (now, "schedule", key, "appointment", "linked"))

    def verify(self, patient, visit):
        booking = self._booking(patient, visit)
        reference = self.db.appointment(visit["thread"])
        require(reference)
        row = desk._one(desk.APPOINTMENT, reference, (*booking, "stage", "events"), for_update=True)
        require(row and row.name == reference and all(str(row[key]) == value for key, value in booking.items()))
        require(row.stage == json.loads(row.events)[-1]["stage"])
        if visit["state"] == "cancelled":
            require(row.stage == "cancelled")
        elif row.stage != "scheduled":
            # Staff may have checked the patient in since the last page load.
            # Keep the rest of the record usable, but retire pre-visit actions.
            require(row.stage in STAGES[1:])
            visit.update(eligible=0, state=row.stage)

    def _eligible(self, patient, offer):
        booking = self._booking(patient, offer)
        practice, office = patient["practice"], patient["office"]
        require(frappe.db.get_value("Registry Office", {"practice": practice, "name": office, "active": 1},
                                    "name", for_update=True) == office)
        require(lifecycle.allows_activity(practice, patient["id"], booking["day"], office=office))
        providers = sessions._clinicians(practice, selected=booking["registry_provider"])
        require(providers and providers[0]["label"] == offer["clinician"])
        require(any(site.location_id == booking["location"] and site.label == offer["location"]
                    for site in sessions._location_rows(office)))
        return booking

    def available(self, patient, offer, exclude, *, override):
        booking = self._eligible(patient, offer)
        # Include staff-entered visits at other offices or in other modes.
        prior = self.db.appointment(exclude) if exclude else None
        if not sessions.capacity_available(frappe.db, booking, previous=prior, override=override):
            raise SlotTaken()

    def save(self, patient, thread, offer, previous):
        booking = self._booking(patient, offer)
        reference = "visit-" + digest(opaque())
        try:
            saved = desk.save_session_booking(reference, booking)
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
