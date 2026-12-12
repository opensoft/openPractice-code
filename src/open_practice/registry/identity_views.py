"""Minimum staff disclosures of the currently linked parties."""

from collections import defaultdict

import frappe

from . import audit, guarantors, patients, same_person


def within_search_scope(readers, searchers):
    if None in searchers:
        return readers
    if None in readers:
        return dict.fromkeys(searchers, readers[None])
    return {office: actor for office, actor in readers.items() if office in searchers}


def _guarantor_roles(practice, parties, day):
    party_slots = ", ".join(["%s"] * len(parties))
    current = " AND ".join(guarantors.CURRENT_ASSIGNMENT_FILTERS)
    return frappe.db.sql(
        f"""SELECT assignment.name, assignment.guarantor_party AS party, patient.office
              FROM `tabRegistry Guarantor Assignment` AS assignment
              JOIN `tabRegistry Patient Role` AS patient
                ON patient.name = assignment.patient AND patient.practice = assignment.practice
              JOIN `tabRegistry Office` AS office
                ON office.name = patient.office AND office.practice = patient.practice AND office.active = 1
             WHERE assignment.practice = %s
               AND assignment.guarantor_party IN ({party_slots}) AND assignment.relationship != 'self'
               AND {current}
             ORDER BY assignment.name""",
        (practice, *sorted(parties), day, day, day),
        as_dict=True,
    )


class StaffIdentityGroups:
    def __init__(self, practice, tokens, day, patient_readers, guarantor_readers, request_id):
        self.practice = practice
        self.tokens = tokens
        self.day = day
        self.patient_readers = patient_readers
        self.guarantor_readers = guarantor_readers
        self.request_id = request_id
        self.views = {}

    def disclose(self, party):
        if party not in self.views:
            component = same_person.members(self.practice, party)
            group = self._project(component) if len(component) > 1 else None
            visible = {row["party_id"] for row in group["members"]} if group else set()
            self.views.update({member: group if member in visible else None for member in component})
        group = self.views[party]
        if group is None:
            return None
        if "group_id" not in group:
            subjects = group.pop("audit_subjects")
            roster_id = next(iter(subjects))[0].roster_id
            group["group_id"] = self.tokens.fingerprint("visible-identity-group", [
                self.practice, roster_id, sorted({row["party_id"] for row in group["members"]}),
            ])
            for (actor, reason), keys in subjects.items():
                audit.record_event(actor, action="read_identity_group", request_id=self.request_id,
                                   subjects=sorted(keys), reason_code=reason)
        return group

    def _project(self, parties):
        subjects = defaultdict(set)
        members = []
        if self.patient_readers:
            rows = frappe.db.get_values(
                "Registry Patient Role",
                {"practice": self.practice, "party": ["in", sorted(parties)]},
                ["name", "party", "office", "active", "deactivated_on", "reactivated_on"], as_dict=True, for_update=True,
            )
            for row in rows:
                actor = self.patient_readers.get(None) or self.patient_readers.get(row.office)
                if actor is not None:
                    periods = patients.closed_lifecycle_periods(self.practice, row.name) if row.deactivated_on else ()
                    members.append({"role_kind": "patient", "party_id": row.party,
                                    "patient_id": row.name, "active": patients.role_active_on(
                                        row, self.day, closed_periods=periods,
                                    )})
                    subjects[actor, "linked_patient_identity"].update((row.party, row.name))
        if self.guarantor_readers:
            seen = set()
            for row in _guarantor_roles(self.practice, parties, self.day):
                actor = self.guarantor_readers.get(None) or self.guarantor_readers.get(row.office)
                if actor is not None and row.party not in seen:
                    seen.add(row.party)
                    members.append({"role_kind": "guarantor", "party_id": row.party})
                    subjects[actor, "linked_guarantor_identity"].update((row.party, row.name))

        visible = {row["party_id"] for row in members}
        if len(visible) < 2:
            return None
        names = guarantors.names(self.practice, visible)
        members.sort(key=lambda row: (row["party_id"], row["role_kind"]))
        for row in members:
            row["legal_name"] = names[row["party_id"]]
        return {"members": members, "audit_subjects": subjects}
