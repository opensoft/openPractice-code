"""Reviewed practice-owner changes, endings and attributable decisions."""

import hmac
from uuid import uuid4

import frappe

from . import audit, owner_links, owner_notices, reviews, same_person
from .authority import route_own_review
from .context import RegistryAccessDenied
from .frappe_context import require_staff_session, resolve_staff_actor
from .transport import ApiFault, opaque_id


CAPABILITY = "practice.owner.review"
REVIEW = "Registry Owner Link Review"
CONTROLLER_ROLE = "controller_or_office_manager"


def reviewer(practice, *, for_update=False):
    user = require_staff_session()
    for capability, role in ((owner_links.CAPABILITY, owner_links.MANAGER_ROLE), (CAPABILITY, CONTROLLER_ROLE)):
        try:
            actor = resolve_staff_actor(user, practice_id=practice, capability=capability, for_update=for_update)
        except RegistryAccessDenied:
            continue
        if actor.role == role:
            return actor
    raise ApiFault(403, "permission_denied")


def notice_work_reader(practice, *, for_update=False):
    try:
        return reviewer(practice, for_update=for_update)
    except ApiFault as error:
        if error.code != "permission_denied":
            raise
    actor = owner_links.notice_reader(practice, for_update=for_update)
    if actor.role != reviews.ACCOUNTANT_ROLE:
        raise ApiFault(403, "permission_denied")
    return actor


def _route(practice, proposer_id, subject_party, reason):
    error = reason == "recorded_in_error"

    def may_act(grant):
        return (grant.capability == owner_links.CAPABILITY and grant.role == owner_links.MANAGER_ROLE
                or error and grant.roster_binding != proposer_id
                and grant.capability == CAPABILITY and grant.role == CONTROLLER_ROLE)

    roster = reviews.authority_roster(practice, None, may_act=may_act)
    proposer = next((member for member in roster if member.roster_id == proposer_id), None)
    if not proposer or proposer.kind != "human" or not proposer.act_role:
        raise ApiFault(409, "action_held")
    proposer_parties = same_person.protected_members(practice, proposer.party_id)
    if not error and subject_party not in proposer_parties:
        raise ApiFault(409, "action_held")
    return route_own_review(proposer, roster, proposer_parties=proposer_parties,
                            excluded_parties=same_person.protected_members(practice, subject_party))


def open_review(actor, payload, *, key, tokens, request_id):
    action = payload.get("action")
    if action == "change":
        link_id, expected, day, source_ref = owner_links.parse_change(payload)
        reason = None
    else:
        link_id, expected, day, reason, source_ref = owner_links.parse_end(payload, reviewed=True)
    proposed = {"owner_link_id": link_id, "expected_revision": expected, "effective_on": day, "source_ref": source_ref}
    if action == "change":
        proposed["action"] = "change"
    else:
        # Preserve the digest and readback of existing ending proposals.
        proposed["reason_code"] = reason
    if reason == "recorded_in_error":
        description = payload["mistake_description"]
        if not isinstance(description, str) or not 1 <= len(description.strip()) <= 500 or not description.isprintable():
            raise ApiFault(400, "invalid_request")
        proposed["mistake_description"] = description.strip()
    practice = actor.practice_id
    name = tokens.fingerprint("owner-review-key", [practice, actor.roster_id, opaque_id(key)])
    intent = tokens.fingerprint("owner-review-proposal", proposed)
    existing = frappe.db.get_value(REVIEW, {"practice": practice, "name": name}, "*", as_dict=True, for_update=True)
    if existing:
        if not hmac.compare_digest(existing.intent_digest, intent):
            raise ApiFault(409, "idempotency_conflict")
        return reviews.review_summary(existing)
    owner = owner_links.load_link(practice, link_id)
    owner_links.check_revision(owner, expected, day, action=action)
    route = _route(practice, actor.roster_id, owner.owner_party, reason)
    event_id = audit.record_event(
        actor, action="open_owner_link_review", request_id=request_id, subjects=[name, link_id, owner.owner_party],
        reason_code=reason or "owner_date_corrected",
        after={"proposal": proposed, "route": route.mode, "subject_role": "owner"},
    )
    item = frappe.get_doc({
        "doctype": REVIEW, "practice": practice, "owner_link": link_id, "proposer_roster": actor.roster_id,
        "proposer_role": actor.role, "owner_roster": route.owner, "route": route.mode, "state": "pending",
        "due_at": reviews.review_due(), "proposal_event": event_id, "intent_digest": intent, "revision": uuid4().hex,
    }).insert(ignore_permissions=True, set_name=name)
    return reviews.review_summary(item)


def _load(actor, review_id, tokens, *, decision=False):
    item = frappe.db.get_value(
        REVIEW, {"practice": actor.practice_id, "name": opaque_id(review_id)}, "*", as_dict=True, for_update=True,
    )
    if not item:
        raise ApiFault(404, "not_found")
    owner = owner_links.load_link(actor.practice_id, item.owner_link)
    event = audit.read_event_after(
        item.practice, item.proposal_event, action="open_owner_link_review",
        subjects=[item.name, owner.name, owner.owner_party],
    )
    proposal = event["proposal"]
    if not hmac.compare_digest(tokens.fingerprint("owner-review-proposal", proposal), item.intent_digest):
        raise audit.AuditUnavailable("Owner review proposal failed verification.")
    route = None
    if item.state == "pending":
        route = _route(item.practice, item.proposer_roster, owner.owner_party, proposal.get("reason_code"))
    visible = {item.proposer_roster, route.owner if route else item.decider_roster}
    if actor.roster_id not in visible:
        raise ApiFault(404, "not_found")
    if decision and route and (actor.roster_id != route.owner or route.mode not in ("independent", "one_person")):
        raise ApiFault(409, "action_held")
    return item, owner, route, proposal


def list_reviews(actor, *, after, tokens, request_id):
    """List a bounded page of pending proposals visible under the current route."""
    scope = [actor.practice_id, actor.roster_id]
    cursor = tokens.open(after, "owner-review-cursor", scope)["after"] if after is not None else None
    rows, more = owner_links.page(
        REVIEW, {"practice": actor.practice_id, "state": "pending"}, after=cursor, fields=["name"],
    )
    items = []
    for row in rows:
        try:
            item, _, route, _ = _load(actor, row.name, tokens)
        except ApiFault as error:
            if error.code not in ("not_found", "action_held"):
                raise
            continue
        items.append(reviews.review_summary(item, route))
    audit.record_event(actor, action="list_owner_link_reviews", request_id=request_id,
                       subjects=[item["review_id"] for item in items])
    return {"items": items, "next_cursor": tokens.seal("owner-review-cursor", scope, {"after": more}) if more else None}


def read_review(actor, review_id, *, tokens, request_id):
    item, owner, route, proposal = _load(actor, review_id, tokens)
    stale = False
    if route:
        try:
            owner_links.check_revision(
                owner, proposal["expected_revision"], proposal["effective_on"], action=proposal.get("action", "end"),
            )
        except ApiFault as error:
            if error.code not in ("stale_revision", "owner_link_exists"):
                raise
            stale = True
    audit.record_event(actor, action="read_owner_link_review", request_id=request_id,
                       subjects=[item.name, owner.name, owner.owner_party])
    fields = ("owner_link_id", "effective_on", "reason_code", "mistake_description", "action")
    visible_proposal = {field: proposal[field] for field in fields if field in proposal}
    if proposal.get("action") == "change":
        visible_proposal["source_ref"] = proposal["source_ref"]
    return {
        **reviews.review_summary(item, route),
        "can_decide": bool(route and actor.roster_id == route.owner and route.mode in ("independent", "one_person")
                           and not stale),
        "stale_proposal": stale,
        "proposal": visible_proposal,
    }


def decide_review(actor, review_id, *, revision, decision, tokens, request_id):
    if decision not in ("approve", "reject"):
        raise ApiFault(400, "invalid_request")
    revision = opaque_id(revision)
    item, owner, route, proposal = _load(actor, review_id, tokens, decision=True)
    state = "approved" if decision == "approve" else "rejected"
    if not route:
        if actor.roster_id == item.decider_roster and revision == item.decision_revision and state == item.state:
            return reviews.review_summary(item)
        raise ApiFault(409, "stale_revision")
    if item.revision != revision:
        raise ApiFault(409, "stale_revision")
    day, reason = proposal["effective_on"], proposal.get("reason_code")
    action = proposal.get("action", "end")
    latest, ending = owner_links.check_revision(owner, proposal["expected_revision"], day, action=action)
    if state == "approved":
        if action == "change":
            amendment = tokens.fingerprint("reviewed-owner-change", [item.practice, item.name])
            owner_links.append_change(
                actor, owner, amendment, day, proposal["source_ref"], item.intent_digest,
                latest=latest, ending=ending, tokens=tokens, request_id=request_id, review=item.name,
            )
        else:
            if reason == "recorded_in_error":
                owner_notices.prepare(actor, owner, item.name, tokens=tokens, request_id=request_id)
            version = tokens.fingerprint("reviewed-owner-ending", [item.practice, item.name])
            owner_links.append_ending(
                actor, owner, version, day, reason, proposal["source_ref"], item.intent_digest,
                latest=latest, tokens=tokens, request_id=request_id, review=item.name,
            )
        if route.mode == "one_person":
            reviews.create_accountant_notice(item, actor, route, request_id, subject_role="owner")
    changes = {
        "state": state, "route": route.mode, "owner_roster": route.owner, "decider_roster": actor.roster_id,
        "decision_revision": revision, "revision": uuid4().hex,
    }
    frappe.db.set_value(REVIEW, item.name, changes)
    item.update(changes)
    audit.record_event(
        actor, action="decide_owner_link_review", request_id=request_id, subjects=[item.name, owner.name, owner.owner_party],
        reason_code=reason or "owner_date_corrected",
        after={"decision": decision, "route": route.mode, "subject_role": "owner",
                                   "proposer_role": item.proposer_role, "roster": route.roster_evidence},
    )
    return reviews.review_summary(item)
