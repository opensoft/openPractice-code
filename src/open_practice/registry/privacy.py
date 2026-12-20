"""Dated communication instructions and the registry delivery decision."""

import json
import re
from uuid import uuid4

from . import contacts, same_person
from .fact_commands import parse_read_date
from .dated_versions import is_current, new_version, previous_version, windows
from .transport import ApiFault, closed_fields, opaque_id


KIND = "communication_instruction"
UPDATE_CAPABILITY = "patient.communication.update"
RESOLVE_CAPABILITY = "patient.communication.resolve"
VERSION = "Registry Communication Version"
HOLD = "Registry Contact Hold"
ROLES = {"patient", "guarantor"}
RESTRICTIONS = {"no_voicemail", "no_home_mail", "no_text_messages", "no_email", "alternate_channel_only"}
CHANNELS = {
    "postal_mail": "postal_address", "voice_call": "phone", "voicemail": "phone",
    "text_message": "phone", "email": "email",
}
PROHIBITIONS = {"voicemail": "no_voicemail", "text_message": "no_text_messages", "email": "no_email"}


def parse_instruction(values):
    closed_fields(values, {"restrictions", "source_ref"}, {"alternate_channels", "role_exception"})
    restrictions = values["restrictions"]
    if (
        not isinstance(restrictions, list) or not restrictions
        or any(not isinstance(code, str) or code not in RESTRICTIONS for code in restrictions)
        or len(set(restrictions)) != len(restrictions)
    ):
        raise ApiFault(400, "invalid_request")
    alternates = values.get("alternate_channels", {})
    closed_fields(alternates, set(), set(CHANNELS.values()))
    exception = None
    if "role_exception" in values:
        exception = values["role_exception"]
        closed_fields(exception, {"role", "effective_on", "effective_through"})
        role = exception["role"]
        start = parse_read_date({"as_of": exception["effective_on"]})
        end = parse_read_date({"as_of": exception["effective_through"]})
        if not isinstance(role, str) or role not in ROLES or end < start:
            raise ApiFault(400, "invalid_request")
        exception = {"role": role, "effective_on": start, "effective_through": end}
    return {
        "restrictions": sorted(restrictions),
        "alternate_channels": {kind: contacts.parse_values(kind, value) for kind, value in alternates.items()},
        "source_ref": opaque_id(values["source_ref"]),
        **({"role_exception": exception} if exception is not None else {}),
    }


def _versions(practice, party):
    import frappe

    rows = frappe.db.get_values(
        VERSION, {"practice": practice, "party": party},
        ["name", "fact_id", "sequence", "effective_on", "effective_through", "active", "values_json"],
        as_dict=True, order_by="fact_id asc, effective_on asc, sequence asc", for_update=True,
    )
    return [
        {
            "version_id": row.name, "fact_id": row.fact_id, "fact_kind": KIND, "sequence": row.sequence,
            "effective_on": str(row.effective_on),
            "effective_through": str(row.effective_through) if row.effective_through else None,
            "active": bool(row.active), "values": json.loads(row.values_json),
        }
        for row in rows
    ]


def project(practice, party, as_of, *, include_history=False):
    history = windows(_versions(practice, party))
    current = [row for row in history if is_current(row, as_of)]
    return (current, history) if include_history else (current, [])


def change(patient, *, action, effective_on, effective_through, fact_id, values, expected_version_id=None):
    """Store an instruction on its party under the existing registry write lock."""
    import frappe

    practice, party = patient["practice_id"], patient["party_id"]
    records = _versions(practice, party)
    prior = None
    if action == "create":
        fact_id = uuid4().hex
    else:
        prior = previous_version(windows(records), KIND, fact_id, effective_on)
        if expected_version_id is not None and prior["version_id"] != expected_version_id:
            raise ApiFault(409, "stale_revision")
        if is_current(prior, effective_on) == (action == "reactivate"):
            raise ApiFault(409, "action_held")
    values = parse_instruction(values) if action in {"create", "revise"} else prior["values"]
    version = new_version(records, KIND, fact_id, effective_on, effective_through,
                          active=action != "deactivate", values=values)
    frappe.get_doc({
        "doctype": VERSION, "practice": practice, "party": party,
        **{key: value for key, value in version.items() if key not in {"version_id", "fact_kind", "values"}},
        "values_json": json.dumps(values, ensure_ascii=False, separators=(",", ":")),
    }).insert(ignore_permissions=True, set_name=version["version_id"])
    selected = next(row for row in windows([*records, version]) if row["version_id"] == version["version_id"])
    return {"before": [prior] if prior else [], "after": [selected], "result": selected}


def _destination_key(kind, value):
    if kind == "phone":
        return re.sub(r"[^0-9]", "", value["number"])
    if kind == "email":
        local, domain = value["address"].rsplit("@", 1)
        return local, domain.casefold()
    # Ignore delivery labels and decoration when comparing the same street address.
    parts = (" ".join(value["lines"]), value["city"], value.get("region", ""), value["country"])
    return tuple(re.sub(r"[\W_]+", "", part.casefold()) for part in parts)


def _applies_to_role(instruction, role, day):
    exception = instruction.get("role_exception")
    return not (exception and exception["role"] == role and exception["effective_on"] <= day <= exception["effective_through"])


def choose_destination(role, channel, instructions, ordinary, *, day, home_addresses=(), inherited_restrictions=()):
    """Select only a unique destination for the intended recipient and medium."""
    kind = CHANNELS[channel]
    applicable = [item for item in instructions if _applies_to_role(item, role, day)]
    restrictions = set(inherited_restrictions)
    restrictions.update(code for item in applicable for code in item["restrictions"])
    if PROHIBITIONS.get(channel) in restrictions:
        return None
    no_home = kind == "postal_address" and "no_home_mail" in restrictions
    alternates = {
        _destination_key(kind, item["alternate_channels"][kind]): item["alternate_channels"][kind]
        for item in applicable if kind in item["alternate_channels"]
    }
    if len(alternates) > 1:
        return None
    if alternates:
        key, alternate = next(iter(alternates.items()))
        if no_home and (
            alternate["use"] == "home" or key in {_destination_key(kind, value) for value in home_addresses}
        ):
            return None
        return alternate
    if no_home or "alternate_channel_only" in restrictions:
        return None
    preferred = [value for value in ordinary if value.get("preferred")]
    choices = {_destination_key(kind, value): value for value in preferred or ordinary}
    return next(iter(choices.values())) if len(choices) == 1 else None


def _delivery_policies(practice, party, role, day, *, version_channel=None, portal_history=None, history_channel=None):
    """Keep historical delivery revisions separate from current audit subjects."""
    def current(subject, *, linked=False):
        if portal_history is None:
            return project(practice, subject, day)[0]
        rows, history = project(practice, subject, day, include_history=True)
        # A same-day lift can supersede the restriction between two portal
        # requests. Only include ended versions for the delivery channel.
        for item in history:
            if (item["effective_on"] <= day and not is_current(item, day)
                    and relevant(item, linked=linked, channel=history_channel)):
                portal_history.append(item["version_id"])
        return rows

    def relevant(row, *, linked=False, channel=version_channel):
        if channel is None:
            return True
        policy = row["values"]
        restrictions = policy["restrictions"]
        return (PROHIBITIONS.get(channel) in restrictions or "alternate_channel_only" in restrictions
                or (not linked and CHANNELS[channel] in policy["alternate_channels"]))

    instructions = current(party)
    flags = set()
    subjects = [row["version_id"] for row in instructions if relevant(row)]
    for linked in sorted(same_person.protected_members(practice, party) - {party}):
        linked_instructions = current(linked, linked=True)
        for row in linked_instructions:
            if _applies_to_role(row["values"], role, day):
                flags.update(row["values"]["restrictions"])
                if relevant(row, linked=True):
                    subjects.append(row["version_id"])
    return [row["values"] for row in instructions], flags, subjects


def export_restriction_codes(practice, party, role, day):
    own, codes, _ = _delivery_policies(practice, party, role, day)
    codes.update(code for item in own if _applies_to_role(item, role, day) for code in item["restrictions"])
    return sorted(codes)


def _role_contacts(patient, party, assignment, channel, day, *, portal_history=None):
    import frappe
    from . import guarantors, patients

    practice = patient["practice_id"]
    kind = CHANNELS[channel]
    roles = patients.roles_for_parties(practice, {party})
    home = []
    subjects = [*roles]
    if len(roles) > 1:
        return [], home, subjects
    if roles and (party == patient["party_id"] or kind == "postal_address"):
        recipient = {"practice_id": practice, "patient_id": roles[0]}
        if portal_history is None:
            view = contacts.project(recipient, as_of=day)
        else:
            view = contacts.project(recipient, as_of=day, include_history=True)
            portal_history.extend(
                item["version_id"] for item in view.get("history", ())
                if item["fact_kind"] == kind and item["effective_on"] <= day and not is_current(item, day)
            )
        relevant = view[contacts.PROJECTIONS[kind]]
        subjects.extend(row["version_id"] for row in relevant)
        if kind == "postal_address":
            home = [row["values"] for row in relevant if row["values"]["use"] == "home"]
        if party == patient["party_id"]:
            ordinary = [row["values"] for row in relevant
                        if kind != "postal_address" or row["values"]["use"] in {"home", "mailing"}]
            return ordinary, home, subjects
    if assignment and assignment.get("account_ref") and kind in {"email", "phone"}:
        account_ref = assignment["account_ref"]
        account = frappe.db.get_value(
            guarantors.ACCOUNT, {"name": account_ref, "practice": practice, "party": party},
            ["contact_kind", "contact_value"], as_dict=True, for_update=True,
        )
        if account and account.contact_kind == kind and account.contact_value:
            subjects.append(account_ref)
            if kind == "email":
                return [contacts.parse_values(kind, {"address": account.contact_value})], home, subjects
            return [contacts.parse_values(kind, {
                "number": account.contact_value, "use": "other", "preferred": False,
            })], home, subjects
    return [], home, subjects


def owner_notice_destination(practice, party, day):
    """Use only the recipient's own current contacts and applicable restrictions."""
    policies, flags, _ = _delivery_policies(practice, party, "owner", day)
    person = {"practice_id": practice, "party_id": party}
    for channel in ("email", "postal_mail", "voice_call"):
        ordinary, home, _ = _role_contacts(person, party, None, channel, day)
        destination = choose_destination(
            "owner", channel, policies, ordinary, day=day, home_addresses=home, inherited_restrictions=flags,
        )
        if destination:
            return channel, destination
    return None, None


def _evaluate(patient, role, channel, day, *, channel_versions=False, portal_history=None):
    from . import guarantors

    practice, patient_id = patient["practice_id"], patient["patient_id"]
    assignment = guarantors.effective(patient, guarantors.timeline(patient), day) if role == "guarantor" else None
    party = assignment["party_id"] if assignment else patient["party_id"]
    relationship = assignment.get("version_id") if assignment else None
    policies, flags, policy_subjects = _delivery_policies(
        practice, party, role, day, version_channel=channel if channel_versions else None,
        portal_history=portal_history, history_channel=channel,
    )
    ordinary, home, contact_subjects = _role_contacts(
        patient, party, assignment, channel, day, portal_history=portal_history,
    )
    destination = choose_destination(
        role, channel, policies, ordinary, day=day, home_addresses=home, inherited_restrictions=flags,
    )
    subjects = [patient_id, party, *policy_subjects, *contact_subjects]
    if relationship:
        subjects.append(relationship)
    return party, relationship, destination, subjects


def _portal_versions(subjects, history):
    # Preserve bindings on unchanged records. Ended revisions cannot stand in
    # for current subjects or add historical records to a delivery audit.
    return sorted(subjects) + [("ended", version) for version in sorted(history)]


def guest_contact_binding(patient, *, channel, contact_ref, day, tokens, expected=None):
    """A scoped guest check can compare permission without receiving contact details."""
    if channel not in ("email", "text_message") or not patient["active"]:
        return None
    history = []
    _, _, destination, subjects = _evaluate(
        patient, "patient", channel, day, channel_versions=True, portal_history=history,
    )
    if not destination or (expected is not None and destination != expected):
        return None
    return tokens.fingerprint("portal-guest-contact", [
        patient["practice_id"], patient["office_id"], patient["patient_id"], channel,
        contact_ref, destination, _portal_versions(subjects, history),
    ])


def _review_digest(tokens, work_id, party, relationship, channel, destination):
    return tokens.fingerprint("contact-hold-reviewed", [work_id, party, relationship, channel, destination])


def resolve(patient, actor, *, role, channel, contact_ref, day, request_id, tokens):
    """Resolve a current destination or keep review work with the named requester."""
    result, _ = _resolve(
        patient, actor, role=role, channel=channel, contact_ref=contact_ref, day=day,
        request_id=request_id, tokens=tokens,
    )
    return result


def resolve_invitation_email(patient, actor, *, contact_ref, day, request_id, tokens):
    """Bind the portal's decision to the exact permitted email and current owner versions."""
    history = []
    result, subjects = _resolve(
        patient, actor, role="patient", channel="email", contact_ref=contact_ref, day=day,
        request_id=request_id, tokens=tokens, portal_history=history,
    )
    if result["status"] != "permitted" or result["channel"] != "email":
        return None
    address = result["destination"]["address"]
    return address, _invitation_binding(patient, actor.roster_id, contact_ref, address, subjects, history, tokens)


def _invitation_binding(patient, issuer, ref, address, subjects, history, tokens):
    return tokens.fingerprint("portal-invitation-email", [
        patient["practice_id"], patient["office_id"], patient["patient_id"],
        issuer, ref, address, _portal_versions(subjects, history),
    ])


def invitation_binding(patient, *, issuer, contact_ref, day, tokens):
    """Recheck the issuing decision without sending mail or creating staff work."""
    history = []
    _, _, destination, subjects = _evaluate(patient, "patient", "email", day, portal_history=history)
    if not destination:
        return None
    return _invitation_binding(patient, issuer, contact_ref, destination["address"],
                               list(dict.fromkeys(subjects)), history, tokens)


def _resolve(patient, actor, *, role, channel, contact_ref, day, request_id, tokens, portal_history=None):
    import frappe
    from . import audit, protective_effects

    if not isinstance(role, str) or role not in ROLES or not isinstance(channel, str) or channel not in CHANNELS:
        raise ApiFault(400, "invalid_request")
    contact_ref = opaque_id(contact_ref)
    practice, patient_id = patient["practice_id"], patient["patient_id"]
    if not patient["active"]:
        raise ApiFault(409, "action_held")
    work_id = tokens.fingerprint("contact-hold", [practice, contact_ref])
    intent = tokens.fingerprint("contact-hold-intent", [patient_id, role, channel])
    prior = frappe.db.get_value(
        HOLD, {"name": work_id, "practice": practice},
        ["intent_digest", "owner_roster", "office", "recipient_party", "relationship_ref",
         "state", "reviewed_channel", "review_digest"], as_dict=True, for_update=True,
    )
    if prior and (prior.owner_roster != actor.roster_id or prior.office != patient["office_id"]):
        raise ApiFault(404, "not_found")
    if prior and prior.intent_digest != intent:
        raise ApiFault(409, "idempotency_conflict")

    use_channel = prior.reviewed_channel if prior and prior.state == "Reviewed" else channel
    party, relationship, destination, subjects = _evaluate(
        patient, role, use_channel, day, portal_history=portal_history,
    )
    reopened = False
    if prior and prior.state == "Reviewed":
        current = destination and _review_digest(tokens, work_id, party, relationship, use_channel, destination)
        if current != prior.review_digest:
            frappe.db.set_value(HOLD, work_id, {"state": "Open", "reviewed_channel": None, "review_digest": None})
            prior.state = "Open"
            reopened = True
    if (prior and prior.state == "Open") or destination is None:
        if not prior:
            frappe.get_doc({
                "doctype": HOLD, "practice": practice, "patient": patient_id, "office": patient["office_id"],
                "recipient_party": party, "relationship_ref": relationship,
                "owner_roster": actor.roster_id, "role_kind": role, "channel_kind": channel,
                "opened_on": day, "intent_digest": intent, "state": "Open",
            }).insert(ignore_permissions=True, set_name=work_id)
        result = {"status": "held", "work_id": work_id}
    else:
        result = {"status": "permitted", "channel": use_channel, "destination": destination}
    if prior or result["status"] == "held":
        subjects.append(work_id)
    subjects = list(dict.fromkeys(subjects))
    if result["status"] == "held":
        protective_effects.record_delivery_hold(actor, work_id, request_id=request_id, subjects=subjects,
                                                reopened=reopened)
    else:
        audit.record_event(
            actor, action="read_patient", request_id=request_id, subjects=subjects,
            reason_code="contact_delivery", after={"role": role, "channel": use_channel, "status": result["status"]},
        )
    return result, subjects


def review_hold(patient, actor, *, work_id, channel, day, request_id, tokens):
    """Confirm a currently allowed channel for work owned by the named reviewer."""
    import frappe
    from . import audit

    if not isinstance(channel, str) or channel not in CHANNELS:
        raise ApiFault(400, "invalid_request")
    hold = frappe.db.get_value(HOLD, {
        "name": work_id, "practice": patient["practice_id"], "patient": patient["patient_id"],
        "office": patient["office_id"], "owner_roster": actor.roster_id,
    }, ["recipient_party", "relationship_ref", "role_kind", "state", "reviewed_channel", "review_digest"],
        as_dict=True, for_update=True)
    if not hold:
        raise ApiFault(404, "not_found")
    if not patient["active"]:
        raise ApiFault(409, "action_held")
    party, relationship, destination, subjects = _evaluate(patient, hold.role_kind, channel, day)
    # An implicit self-guarantor has no version. A new assignment still requires a new request.
    if destination is None or party != hold.recipient_party or relationship != (hold.relationship_ref or None):
        raise ApiFault(409, "action_held")
    proof = _review_digest(tokens, work_id, party, relationship, channel, destination)
    if hold.state == "Reviewed":
        if hold.reviewed_channel != channel or hold.review_digest != proof:
            raise ApiFault(409, "action_held")
    else:
        frappe.db.set_value(HOLD, work_id, {
            "state": "Reviewed", "reviewed_channel": channel, "review_digest": proof,
        })
        audit.record_event(
            actor, action="review_contact_hold", request_id=request_id,
            subjects=list(dict.fromkeys([work_id, *subjects])), after={"channel": channel},
        )
        audit.record_held_work(actor, [(HOLD, work_id)], request_id=request_id)
    return {"status": "reviewed", "work_id": work_id, "channel": channel}


def list_holds(patient, actor, *, after=None):
    import frappe

    filters = {
        "practice": patient["practice_id"], "patient": patient["patient_id"],
        "office": patient["office_id"], "owner_roster": actor.roster_id, "state": "Open",
    }
    if after is not None:
        filters["name"] = [">", opaque_id(after)]
    rows = frappe.get_all(HOLD, filters=filters, fields=["name", "channel_kind", "role_kind", "opened_on"],
                          order_by="name asc", limit_page_length=26)
    return {
        "items": [
            {"work_id": row.name, "channel": row.channel_kind, "role": row.role_kind,
             "opened_on": str(row.opened_on)}
            for row in rows[:25]
        ],
        "next_cursor": rows[24].name if len(rows) > 25 else None,
    }
