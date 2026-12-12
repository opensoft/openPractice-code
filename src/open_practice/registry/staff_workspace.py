"""Select staff registry scopes from active roster bindings and grants."""

import frappe

from . import hard_delete, lifecycle, owner_escalations, owner_links, owner_reviews, same_person
from .duplicate_retirement import CAPABILITY as RETIRE_CAPABILITY
from .frappe_context import authorize_request
from .guarantor_registration import VERIFY_CAPABILITY
from .guarantors import CAPABILITY as GUARANTOR_CAPABILITY
from .guarantors import READ_CAPABILITY as GUARANTOR_READ_CAPABILITY
from .identity_reviews import CAPABILITY as IDENTITY_REVIEW_CAPABILITY
from .reviews import ACCOUNTANT_CAPABILITY, ACCOUNTANT_ROLE, CAPABILITY as COVERAGE_CAPABILITY
from .privacy import RESOLVE_CAPABILITY, UPDATE_CAPABILITY
from .practice_binding import CONNECTED, SETUP
from .transport import ApiFault


def _actor(practice, capability, office=None, *, for_update=False):
    try:
        return authorize_request(practice_id=practice, capability=capability, office_id=office, for_update=for_update)
    except frappe.PermissionError:
        return None


def _allows(practice, capability, office=None):
    return _actor(practice, capability, office) is not None


def _owner_access(practice, authorize):
    try:
        return authorize(practice)
    except frappe.PermissionError:
        return None
    except ApiFault as error:
        if error.code != "permission_denied":
            raise
        return None


def _owner_actions(practice):
    manager = _owner_access(practice, owner_links.manager)
    reviewer = _owner_access(practice, owner_reviews.reviewer)
    notice_actor = _owner_access(practice, owner_links.notice_reader)
    accountant = _actor(practice, ACCOUNTANT_CAPABILITY)
    return {
        "can_manage_owners": manager is not None,
        "can_review_owners": reviewer is not None,
        "can_read_owner_notices": notice_actor is not None,
        "can_read_owner_escalations": manager is not None or _owner_access(practice, owner_escalations.reader) is not None,
        "can_read_owner_notice_work": reviewer is not None or (
            notice_actor is not None and notice_actor.role == ACCOUNTANT_ROLE
        ),
        "can_acknowledge_owner_review": accountant is not None and accountant.role == ACCOUNTANT_ROLE,
    }


def patient_review_actors(practice, office, *, for_update=False):
    return {
        kind: actor for kind, capability in (
            ("patient_lifecycle", lifecycle.CAPABILITY), (hard_delete.KIND, hard_delete.CAPABILITY),
        )
        if (actor := _actor(practice, capability, office, for_update=for_update)) is not None
    }


def list_contexts(user):
    """Return workspace labels and capabilities only within the caller's active scopes."""
    practices = frappe.get_all(
        "Registry Roster Binding", filters={"user": user, "actor_kind": "human", "active": 1},
        pluck="practice", order_by="practice asc",
    )
    contexts = []
    for practice in dict.fromkeys(practices):
        bound = frappe.db.get_value(
            "Registry Practice", {"name": practice, "active": 1},
            ("setup_source", "primary_office"), as_dict=True,
        )
        if not bound or not bound.setup_source:
            continue
        offices = frappe.get_all(
            "Registry Office", filters={"practice": practice, "active": 1},
            pluck="name", order_by="name asc",
        )
        wide_search = _allows(practice, "patient.search")
        identity_review = _allows(practice, IDENTITY_REVIEW_CAPABILITY)
        retire_duplicates = _allows(practice, RETIRE_CAPABILITY)
        setup = frappe.db.get_value(
            SETUP, {"name": bound.setup_source, "connection_status": CONNECTED},
            ("legal_entity_name", "office_name"), as_dict=True,
        )
        if not setup or not offices:
            continue
        owner_office = bound.primary_office if bound.primary_office in offices else offices[0]
        owner_actions = _owner_actions(practice)
        for office in offices:
            search = wide_search or _allows(practice, "patient.search", office)
            coverage_review = _allows(practice, COVERAGE_CAPABILITY, office)
            guarantor_review = _allows(practice, GUARANTOR_CAPABILITY, office)
            accountant = _actor(practice, ACCOUNTANT_CAPABILITY, office)
            acknowledge = accountant is not None and accountant.role == ACCOUNTANT_ROLE
            actions = owner_actions if office == owner_office else {}
            can_read = _allows(practice, "patient.read", office)
            lifecycle_review = can_read and bool(patient_review_actors(practice, office))
            can_schedule = _allows(practice, "session.schedule", office)
            if not (search or coverage_review or guarantor_review or acknowledge or lifecycle_review or any(actions.values())
                    or can_schedule or ((identity_review or retire_duplicates) and office == owner_office)):
                continue
            contexts.append({
                "practice_id": practice, "office_id": office,
                "practice_label": setup.legal_entity_name,
                "office_label": setup.office_name if office == bound.primary_office else office,
                "can_search": search,
                "can_review_coverage": coverage_review,
                "can_review_guarantor": guarantor_review,
                "can_acknowledge_review": acknowledge,
                "can_register": wide_search and _allows(practice, "patient.register", office),
                "can_read": can_read,
                "can_review_patient_lifecycle": lifecycle_review,
                "can_verify_identity": _allows(practice, VERIFY_CAPABILITY, office),
                "can_review_identity": identity_review,
                "can_retire_duplicates": retire_duplicates,
                "can_read_split_reviews": identity_review or owner_actions["can_manage_owners"],
                "can_schedule": can_schedule,
                **actions,
            })
    return contexts


def can_propose_duplicate_retirement(patient, group):
    if not patient["active"] or patient.get("deactivated_on"):
        return False
    has_staying_candidate = any(
        member["role_kind"] == "patient" and member["active"] and member["patient_id"] != patient["patient_id"]
        for member in group["members"]
    )
    return has_staying_candidate and _allows(patient["practice_id"], RETIRE_CAPABILITY)


def patient_actions(patient):
    """Describe editing affordances for a patient the caller has already read."""
    practice, office = patient["practice_id"], patient["office_id"]
    groups = {}

    def acts_on_own_record(actor, *parties):
        if actor.party_id not in groups:
            groups[actor.party_id] = same_person.protected_members(practice, actor.party_id)
        return not groups[actor.party_id].isdisjoint(parties)

    actions = [
        action for action, capability in (
            ("update", "patient.update"),
            ("contact_update", "patient.contact.update"),
        )
        if _allows(practice, capability, office)
    ]
    lifecycle_actor = _actor(practice, lifecycle.CAPABILITY, office)
    if lifecycle_actor is not None:
        state = frappe.db.get_value(lifecycle.PATIENT, {"practice": practice, "name": patient["patient_id"]},
                                    ["active", "deactivation_reason", "deactivated_on"], as_dict=True)
        operation = "deactivate" if state.active else (
            "reactivate" if state.deactivated_on and state.deactivation_reason != "duplicate" else None
        )
        if operation:
            actions.append(operation)
            if lifecycle_actor.party_id in lifecycle.affected_parties(patient, lifecycle.practice_calendar_day(practice)):
                actions.append("lifecycle_review_request")
    if _allows(practice, hard_delete.CAPABILITY, office):
        actions.append("propose_hard_delete")
    coverage_actor = _actor(practice, COVERAGE_CAPABILITY, office)
    if coverage_actor is not None:
        if not acts_on_own_record(coverage_actor, patient["party_id"]):
            actions.append("coverage_update")
        elif patient["active"]:
            actions.append("coverage_review_request")
    verifier = _actor(practice, VERIFY_CAPABILITY, office)
    if verifier is not None and not acts_on_own_record(verifier, patient["party_id"]):
        actions.append("verify_subscriber")
        if not acts_on_own_record(verifier, patient["guarantor"]["party_id"]):
            actions.append("verify_guarantor_assignment")
    if patient["guarantor"]["relationship"] != "self" and _allows(practice, GUARANTOR_READ_CAPABILITY, office):
        actions.append("guarantor_read")
    guarantor_actor = _actor(practice, GUARANTOR_CAPABILITY, office)
    if guarantor_actor is not None:
        if not acts_on_own_record(guarantor_actor, patient["party_id"], patient["guarantor"]["party_id"]):
            actions.append("guarantor_update")
        elif patient["active"]:
            actions.append("guarantor_review_request")
    if _allows(practice, RESOLVE_CAPABILITY, office):
        actions.append("contact_holds")
    communication_actor = _actor(practice, UPDATE_CAPABILITY, office)
    if communication_actor:
        actions.append("patient_communication_read")
        if patient["active"] and not acts_on_own_record(communication_actor, patient["party_id"]):
            actions.append("patient_communication_update")
            if (patient["guarantor"]["relationship"] != "self"
                    and not acts_on_own_record(communication_actor, patient["guarantor"]["party_id"])):
                actions.append("guarantor_communication")
    return actions
