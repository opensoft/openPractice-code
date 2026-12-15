"""Local charge reconciliation under the registry practice transaction."""

import frappe

from . import audit, patients, reviews, same_person
from .dependencies import charge_history, charge_hold, earliest_filing, shared_charge_dates
from .fact_commands import parse_read_date
from .tokens import RegistryTokens
from .transport import ApiFault, closed_fields, opaque_id


WORK = "Registry Charge Reconciliation"


def _advance_filing(actor, work, current, filing_on, request_id):
    previous = str(current) if current else None
    deadline = earliest_filing(previous, filing_on)
    if previous != deadline:
        frappe.db.set_value(WORK, work, "filing_on", deadline)
        audit.record_event(actor, action="advance_charge_filing_threshold", request_id=request_id, subjects=[work],
                           before={"filing_on": previous}, after={"filing_on": deadline})
        audit.record_held_work(actor, [(WORK, work)], request_id=request_id)


def _preparation_id(tokens, practice, patient, other, day, kind, encounter):
    # A preparation knows the encounter. Its key cannot alias a source fact or a link-day hold.
    first, second = sorted((patient, other))
    source = ["encounter", patient, encounter]
    return tokens.fingerprint("charge-reconciliation", [practice, first, second, day, kind, source])


def _verified_fact(practice, row, verified):
    """Reuse only authenticated values within this fact assessment."""
    key = practice, row.name, row.audit_event, row.patient_a, row.patient_b
    if verified is None:
        return _held_fact(practice, row)
    if key not in verified:
        verified[key] = _held_fact(practice, row)
    return verified[key]


def _verified_encounter(practice, row, verified):
    return _verified_fact(practice, row, verified)["encounter_ref"]


def _work_for_update(tokens, practice, first, second, day, kind, fact, encounter, target, verified):
    fields = ["state", "filing_on", "name", "patient_a", "patient_b", "audit_event"]
    prefix = [practice, first, second, day, kind]
    if encounter and fact is None:
        other = second if first == target else first
        work = _preparation_id(tokens, practice, target, other, day, kind, encounter)
    else:
        work = tokens.fingerprint("charge-reconciliation", [*prefix, fact])
    existing = frappe.db.get_value(WORK, work, fields, as_dict=True, for_update=True)
    # Older preparations used the encounter as the fact ID. Never redirect their review.
    if fact and existing and _verified_encounter(practice, existing, verified) != encounter:
        work = tokens.fingerprint("charge-reconciliation", [*prefix, ["fact", fact, encounter]])
        existing = frappe.db.get_value(WORK, work, fields, as_dict=True, for_update=True)
        if existing and _verified_encounter(practice, existing, verified) != encounter:
            raise audit.AuditUnavailable("Reconciliation encounter does not match its event.")
    return work, existing


def _record(actor, pair, day, kind, filing_on, *, tokens, request_id, fact_ref=None, encounter_ref=None,
            target_patient=None, verified=None):
    practice = actor.practice_id
    first, second = sorted(pair)
    work, existing = _work_for_update(
        tokens, practice, first, second, day, kind, fact_ref, encounter_ref, target_patient,
        verified if verified is not None else {},
    )
    if existing:
        if existing.state == "return_for_finalization":
            previous = str(existing.filing_on) if existing.filing_on else None
            deadline = earliest_filing(previous, filing_on)
            frappe.db.set_value(WORK, work, {"state": "held", "escalated_on": None, "filing_on": deadline,
                                             "owner_roster": actor.roster_id})
            audit.record_event(actor, action="reopen_charge_reconciliation", request_id=request_id, subjects=[work],
                               reason_code=kind, after={"work_state": "held", "filing_on": deadline})
            audit.record_held_work(actor, [(WORK, work)], request_id=request_id)
        else:
            _advance_filing(actor, work, existing.filing_on, filing_on, request_id)
        return work

    details = {"service_on": day, "fact_ref": fact_ref, "encounter_ref": encounter_ref,
               "filing_on": filing_on, "work_state": "held"}
    if kind == "void_rebill":
        details.update(target_patient=target_patient,
                       required_actions=["reread_encounter", "void_or_credit_original", "rebill_staying"])
    event = audit.record_event(
        actor, action="hold_charge_for_reconciliation", request_id=request_id, subjects=[work, first, second],
        reason_code=kind, after=details,
    )
    frappe.get_doc({
        "doctype": WORK, "practice": practice, "patient_a": first, "patient_b": second, "kind": kind,
        "state": "held", "filing_on": filing_on, "service_on": day, "fact_ref": fact_ref,
        "owner_roster": actor.roster_id, "audit_event": event,
    }).insert(ignore_permissions=True, set_name=work)
    audit.record_held_work(actor, [(WORK, work)], request_id=request_id)
    return work


def record_link_charges(actor, left_roles, right_roles, *, tokens, request_id):
    """Register pre-existing charge overlaps when an edge joins two groups."""
    now = reviews.work_now()
    history = {role: charge_history(actor.practice_id, role, now) for role in (*left_roles, *right_roles)}
    for left in left_roles:
        for right in right_roles:
            for day, threshold in shared_charge_dates(history[left], history[right]).items():
                _record(actor, (left, right), day, "same_date", threshold, tokens=tokens, request_id=request_id)


def charge_parties(practice, party):
    component = same_person.members(practice, party)
    names = sorted(component)
    slots = ", ".join(["%s"] * len(names))
    pairs = frappe.db.sql(
        f"""SELECT party_a, party_b FROM `tabRegistry Pair Protection`
             WHERE practice = %s AND charge_state = 'held'
               AND (party_a IN ({slots}) OR party_b IN ({slots})) FOR UPDATE""",
        (practice, *names, *names),
    )
    retained = {endpoint for pair in pairs for endpoint in pair} - component
    for endpoint in sorted(retained):
        component.update(same_person.members(practice, endpoint))
    return component


def _retired_into(practice, prior, patient):
    return (
        not prior["active"] and prior.get("deactivation_reason") == "duplicate"
        and frappe.db.exists("Registry Person Link Review", {
            "practice": practice, "kind": "duplicate_retirement", "state": "approved",
            "party_a": prior["party_id"], "party_b": patient["party_id"],
        })
    )


def _conflicts(practice, patient, day, encounter, filing_on=None):
    """Read linked and split-protected charges under the practice lock."""
    now = reviews.work_now()
    protected = charge_parties(practice, patient["party_id"]) - {patient["party_id"]}
    for role in patients.roles_for_parties(practice, protected):
        prior = patients.get_patient(practice, role)
        decision = charge_hold(charge_history(practice, role, now), day, encounter,
                               retired_into_patient=_retired_into(practice, prior, patient), filing_on=filing_on)
        if decision:
            yield role, *decision


class BillingHold:
    """Return a generic refusal after the registry commits any new reconciliation work."""


def _holds_for_day(practice, patients, day, *, verified=None):
    """Yield each protected patient, an encounter restriction if any, and the work row."""
    ids = sorted(patients)
    slots = ", ".join(["%s"] * len(ids))
    rows = frappe.db.sql(
        f"""SELECT name, kind, patient_a, patient_b, audit_event, fact_ref, filing_on
             FROM `tabRegistry Charge Reconciliation`
            WHERE practice = %s AND state = 'held'
              AND (patient_a IN ({slots}) OR patient_b IN ({slots}))
              AND (service_on = %s OR kind = 'void_rebill')
            FOR UPDATE""",
        (practice, *ids, *ids, day), as_dict=True,
    )
    for row in rows:
        pair = {row.patient_a, row.patient_b}
        if row.kind != "void_rebill":
            for patient in pair & patients:
                yield patient, None, row
            continue
        # A void/rebill follows its original encounter across corrected service dates.
        held = _verified_fact(practice, row, verified)
        target = held["target_patient"]
        if target in pair and target in patients:
            yield target, held["encounter_ref"], row


def _persisted_holds(practice, patient_id, day, encounter, *, verified=None):
    for _, specific, work in _holds_for_day(practice, {patient_id}, day, verified=verified):
        if specific is None or specific == encounter:
            yield work


def preview_holds(practice, checks):
    """Group read-only checks by service day. Preparation still checks each case under lock."""
    by_day = {}
    for patient, day, encounter in checks:
        by_day.setdefault(day, set()).add((patient, encounter))
    held = set()
    for day, visits in by_day.items():
        patients = {patient for patient, _ in visits}
        protected = {(patient, specific) for patient, specific, _ in _holds_for_day(practice, patients, day)}
        for patient, encounter in visits:
            if (patient, None) in protected or (patient, encounter) in protected:
                held.add((patient, day, encounter))
    return held


def _held_fact(practice, row):
    return audit.read_event_after(
        practice, row.audit_event, action="hold_charge_for_reconciliation",
        subjects=[row.name, row.patient_a, row.patient_b],
    )


def _matching_reviews(practice, holds, patient_id, encounter, eligible):
    """Only the audited encounter can match a fact's work. Fact and encounter IDs may overlap."""
    for row in holds:
        other = row.patient_b if row.patient_a == patient_id else row.patient_a
        key = other, row.kind
        if key not in eligible:
            continue
        # Void/rebill holds have already been scoped to this encounter across service dates.
        if row.kind == "void_rebill" or row.name == eligible[key]:
            yield key, row
        elif row.fact_ref and _held_fact(practice, row)["encounter_ref"] == encounter:
            yield key, row


def _record_preparation(actor, patient_id, day, encounter, conflicts, holds, request_id):
    tokens = RegistryTokens(audit._master_key())
    # A day-wide hold blocks billing but does not account for every encounter.
    deadlines = {(other, kind): due for other, kind, due in conflicts
                 if not holds or kind != "dependency_unavailable"}
    eligible = {(other, kind): _preparation_id(tokens, actor.practice_id, patient_id, other, day, kind, encounter)
                for other, kind in deadlines}
    matched = set()
    for key, row in _matching_reviews(actor.practice_id, holds, patient_id, encounter, eligible):
        _advance_filing(actor, row.name, row.filing_on, deadlines[key], request_id)
        matched.add(key)
    for (other, kind), filing_on in deadlines.items():
        if (other, kind) not in matched:
            _record(actor, (patient_id, other), day, kind, filing_on, tokens=tokens, request_id=request_id,
                    encounter_ref=encounter, target_patient=patient_id)


def billing_held(practice, patient_id, day, encounter, *, preview=False, actor=None, request_id=None):
    """Never create work on a read. Only preparation owns an audited registry write."""
    day = str(day)
    if not preview and actor is not None and (actor.practice_id != practice or not request_id):
        raise ApiFault(403, "permission_denied")
    holds = _persisted_holds(practice, patient_id, day, encounter)
    if preview:
        return any(holds)
    if actor is None:
        return any(holds) or any(_conflicts(practice, patients.get_patient(practice, patient_id), day, encounter))
    saved = list(holds)
    patient = patients.get_patient(practice, patient_id)
    conflicts = list(_conflicts(practice, patient, day, encounter))
    if conflicts:
        _record_preparation(actor, patient_id, day, encounter, conflicts, saved, request_id)
    return bool(saved or conflicts)


def assess_fact(actor, fact, *, tokens, request_id):
    """Evaluate a fact from the owning EHR adapter, without writing billing facts."""
    from . import lifecycle

    closed_fields(fact, {"patient_id", "service_on", "encounter_ref", "fact_ref", "event"}, {"filing_on"})
    practice = actor.practice_id
    patient = patients.get_patient(practice, opaque_id(fact["patient_id"]))
    patient_id = patient["patient_id"]
    service_on = parse_read_date({"as_of": fact["service_on"]})
    filing_on = parse_read_date({"as_of": fact["filing_on"]}) if "filing_on" in fact else None
    encounter_ref = opaque_id(fact["encounter_ref"])
    fact_ref = opaque_id(fact["fact_ref"])
    if fact["event"] not in ("new", "corrected", "retracted"):
        raise ApiFault(400, "invalid_request")
    if not patient["active"] and fact["event"] == "retracted":
        return {"status": "pointer_only", "work_ids": []}
    if fact["event"] != "retracted" and not lifecycle.allows_activity(practice, patient_id, service_on):
        return {"status": "patient_inactive", "work_ids": []}

    held = set()
    verified = {}
    for role, kind, threshold in _conflicts(practice, patient, service_on, encounter_ref, filing_on):
        held.add(_record(actor, (patient_id, role), service_on, kind, threshold,
                         tokens=tokens, request_id=request_id, fact_ref=fact_ref, encounter_ref=encounter_ref,
                         target_patient=patient_id, verified=verified))
    # A request can have a snapshot older than the practice lock. Recheck held rows
    # with a current read, including facts on other dates. Newly assessed work above
    # already has a verified encounter, so do not decrypt its audit event twice.
    rows = frappe.db.sql(
        """SELECT name, patient_a, patient_b, audit_event
             FROM `tabRegistry Charge Reconciliation`
            WHERE practice = %s AND fact_ref = %s AND state = 'held'
              AND (patient_a = %s OR patient_b = %s)
            FOR UPDATE""",
        (practice, fact_ref, patient_id, patient_id), as_dict=True,
    )
    for row in rows:
        if row.name not in held and _verified_encounter(practice, row, verified) == encounter_ref:
            held.add(row.name)
    if not held:
        # Reissued facts can have new references after the ledger projection changes.
        # Use the billing gate's saved decisions before returning to finalization.
        held.update(row.name for row in _persisted_holds(
            practice, patient_id, service_on, encounter_ref, verified=verified,
        ))
    if held:
        return {"status": "held", "work_ids": sorted(held)}
    return {"status": "pointer_only" if fact["event"] == "retracted" else "normal_finalization", "work_ids": []}


def pair_work(practice, roles):
    """Include missing-history holds in the signed scope. Void/rebill has a separate release gate."""
    if len(roles) != 2:
        return [], None
    left, right = sorted(role.name for role in roles)
    rows = frappe.db.get_values(
        WORK, {"practice": practice, "patient_a": left, "patient_b": right, "state": "held",
               "kind": ["in", ["same_date", "dependency_unavailable"]]},
        ["name", "kind"], order_by="name asc", for_update=True,
    )
    references = [name for name, _ in rows]
    if not any(kind == "dependency_unavailable" for _, kind in rows):
        return references, None
    # These holds predate knowing whose history was missing. Require both
    # projections and never use a split to clear a retired encounter.
    if not all(role.active for role in roles):
        return references, "inactive"
    now = reviews.work_now()
    if any(charge_history(practice, patient, now) is None for patient in (left, right)):
        return references, "unavailable"
    return references, "ready"


def release_pair_work(actor, pair, references, source_event, *, request_id):
    if pair.party_b in charge_parties(actor.practice_id, pair.party_a):
        raise ApiFault(409, "action_held")
    for ref in references:
        frappe.db.set_value(WORK, ref, "state", "return_for_finalization")
        audit.record_event(actor, action="release_pair_charge_reconciliation", request_id=request_id,
                           subjects=[ref, pair.name, source_event], reason_code="verified_distinct",
                           after={"work_state": "return_for_finalization"})
    if references:
        audit.record_held_work(actor, [(WORK, ref) for ref in references], request_id=request_id)


def escalate_due(actor, day, *, request_id):
    rows = frappe.db.get_values(
        WORK, {"practice": actor.practice_id, "state": "held", "filing_on": ["<=", day],
               "escalated_on": ["is", "not set"]},
        "name", order_by="name asc", for_update=True,
    )
    due = [name for (name,) in rows]
    for ref in due:
        frappe.db.set_value(WORK, ref, "escalated_on", day)
        audit.record_event(actor, action="escalate_charge_at_filing", request_id=request_id, subjects=[ref],
                           after={"escalated_on": day, "work_state": "held"})
    if due:
        audit.record_held_work(actor, [(WORK, ref) for ref in due], request_id=request_id)
    return due


def list_work(actor, access, payload, *, tokens, request_id):
    closed_fields(payload, {"practice_id"}, {"after"})
    scope = [actor.practice_id, actor.roster_id, frappe.session.sid, access]
    filters = {"practice": actor.practice_id, "state": "held"}
    if "after" in payload:
        filters["name"] = [">", opaque_id(tokens.open(payload["after"], "charge-work-cursor", scope)["after"])]
    visible = {"owner_roster": actor.roster_id}
    if access == "manager":
        visible["escalated_on"] = ["is", "set"]
    rows = frappe.get_all(WORK, filters=filters, or_filters=visible, order_by="name asc", limit_page_length=26,
                          fields=["name", "kind", "state", "filing_on", "escalated_on"])
    items = [{"work_id": row.name, "kind": row.kind, "status": row.state,
              "filing_on": str(row.filing_on) if row.filing_on else None, "escalated": bool(row.escalated_on)}
             for row in rows[:25]]
    audit.record_event(actor, action="list_charge_reconciliation", request_id=request_id,
                       subjects=[item["work_id"] for item in items])
    cursor = tokens.seal("charge-work-cursor", scope, {"after": rows[24].name}) if len(rows) > 25 else None
    return {"items": items, "next_cursor": cursor}
