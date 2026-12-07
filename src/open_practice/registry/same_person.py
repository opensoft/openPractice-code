"""Traverse active identity links without moving roles or their records."""

from dataclasses import dataclass


EDGE = "Registry Same Person Edge"
PAIR_PROTECTION = "Registry Pair Protection"


def active_component(party, load_neighbors):
    """Follow each active path once, including the origin with no recorded links."""
    found = {party}
    frontier = found.copy()
    while frontier:
        frontier = set(load_neighbors(frontier)) - found
        found.update(frontier)
    return found


def members(practice, party):
    """Read the current component under the caller's practice transaction lock."""
    import frappe

    def load_neighbors(frontier):
        names = tuple(sorted(frontier))
        slots = ", ".join("%s" for _ in names)
        edges = frappe.db.sql(
            f"""SELECT party_a, party_b FROM `tabRegistry Same Person Edge`
                 WHERE practice = %s AND ended_at IS NULL
                   AND (party_a IN ({slots}) OR party_b IN ({slots}))
                 FOR UPDATE""",
            (practice, *names, *names),
        )
        return (endpoint for edge in edges for endpoint in edge)

    return active_component(party, load_neighbors)


def separated_pairs(left, right):
    """Enumerate crossing pairs only when the edge actually split a component."""
    if left & right:
        return []
    return sorted(tuple(sorted((first, second))) for first in left for second in right)


def protected_members(practice, party):
    """Honor active components and one unresolved crossing pair at a time."""
    import frappe

    group = members(practice, party)
    names = tuple(sorted(group))
    slots = ", ".join("%s" for _ in names)
    crossing = frappe.db.sql(
        f"""SELECT party_a, party_b FROM `tabRegistry Pair Protection`
             WHERE practice = %s AND state IN ('open', 'retained')
               AND (party_a IN ({slots}) OR party_b IN ({slots}))
             FOR UPDATE""",
        (practice, *names, *names),
    )
    protected = group.copy()
    for endpoint in sorted({endpoint for pair in crossing for endpoint in pair} - group):
        if endpoint not in protected:
            protected.update(members(practice, endpoint))
    return protected


@dataclass(frozen=True, slots=True)
class RegistrationHold:
    work_id: str


def hold_role_creation(actor, party, group, *, tokens, request_id):
    """Keep one review item when a different party in the group holds a patient role."""
    import frappe

    from . import audit, reviews

    practice = actor.practice_id
    linked_parties = group - {party}
    if not linked_parties:
        return None
    existing = frappe.db.get_values(
        "Registry Patient Role", {"practice": practice, "party": ["in", sorted(linked_parties)]},
        "name", order_by="name asc", limit=1, for_update=True,
    )
    if not existing:
        return None

    linked_patient = existing[0][0]
    work_id = tokens.fingerprint("linked-patient-role-hold", [practice, party])
    work_type = "Registry Patient Role Hold"
    if not frappe.db.exists(work_type, work_id):
        frappe.get_doc({
            "doctype": work_type, "practice": practice, "party": party, "linked_patient": linked_patient,
            "owner_roster": actor.roster_id, "state": "open", "due_at": reviews.review_due(),
        }).insert(ignore_permissions=True, set_name=work_id)
        audit.record_held_work(actor, [(work_type, work_id)], request_id=request_id)
    audit.record_event(
        actor, action="hold_linked_patient_role_creation", request_id=request_id,
        subjects=[work_id, party, linked_patient], reason_code="linked_patient_role",
    )
    return RegistrationHold(work_id)
