"""EB-15. Receive billing-purpose clinical changes under the pinned 1.0 contract.

Only the isolated journal implements this port. It serializes link and authority
changes, first acceptance, charge preparation and the synthetic Desk release. There is
no read from the EHR when handling a withdrawal, even on an active link.
"""

from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass
from datetime import timezone
from hashlib import sha256
from uuid import uuid4

from open_practice.charting import CONTRACT
from open_practice.claim_follow_up import request_review, verify_request
from open_practice.clinical_handoff import ClinicalLink, SCHEMA_SHA256, read_final_visit
from open_practice.ehr_contract import EhrRefusal, load_validator, require_uuid, require_version
from .context import RegistryAccessDenied, authorize_registry_action
from .exception_counts import OPERATE, period_count
from .ehr_link import LinkRoute
from .ehr_review import LinkReviews
from .tokens import canonical_json
from .transport import ApiFault, opaque_id


WITHDRAW = "clinical_fact.entered_in_error"
CORRECT = "clinical_fact.corrected"
CAPTURE = "billing.charge.capture"
SUBMIT = "billing.test.submit"
REVIEW = "billing.claim.review"


@dataclass(frozen=True)
class Delivery:
    """Resolved by the authenticated channel independently of the message."""

    route: LinkRoute
    link: ClinicalLink
    operation: str
    purpose: str
    role: str
    contract: str
    version: str
    digest: str


def _ref(resource):
    if not resource["id"].strip() or type(resource["version"]) is not int:
        raise EhrRefusal()
    return resource["resource_type"], resource["id"], resource["version"]


def _change(message):
    """Return only sanitized data for the replay key. Never retain an unknown code."""
    body = message["payload"]
    refs = {_ref(p) for p in body["resource_refs"]}
    older = {_ref(p) for p in body.get("supersedes", [])}
    if message["message_type"] == CORRECT:
        if not older or not all(
            any(new[:2] == prev[:2] and new[2] > prev[2] for new in refs) for prev in older
        ):
            raise EhrRefusal()
        return older, "corrected", False, False
    reason = body.get("retraction_reason", "withdrawn")
    unknown = reason not in ("withdrawn", "entered_in_error")
    if unknown:
        reason = "withdrawn"
    body["retraction_reason"] = reason
    # The pinned legacy schema accepts extra pointers on a coded withdrawal.
    # Only the single primary target is eligible. Flag the extra IDs for review.
    if reason == "entered_in_error":
        return refs, reason, False, bool(older)
    return refs | older, reason, unknown, False


def _historical(row):
    return ClinicalLink(
        row["link_id"], (row["practice_issuer"], row["practice_namespace"], row["patient"]),
        (row["ehr_issuer"], row["ehr_namespace"], row["target"]),
    )


def _pointers(payload):
    """The release port supplies a verified procedure ID per billed line."""
    encounter = payload["encounter"]
    yield ("Encounter", encounter["id"], encounter["version"]), encounter
    for kind, key in (("Condition", "conditions"), ("Procedure", "procedures")):
        for item in payload.get(key, []):
            yield (kind, item["id"], item["version"]), item


class ClinicalChanges:
    def __init__(self, links, *, schema, now):
        self.links = links
        self.store = links.journal
        self.schema = schema
        self.now = now
        self.route = links.route
        self.row = LinkReviews(links)._row

    def _time(self):
        value = self.now()
        if value.utcoffset() is None:
            raise ValueError("Missing server offset.")
        return value.astimezone(timezone.utc)

    def _scope(self, link):
        # Keep the index stable across search-key rotation. The UUID of an
        # independently approved link is part of this key, never a grant.
        return sha256(canonical_json([
            self.route.practice_id, self.route.office_id, link.link_id, link.practice_patient, link.ehr_patient,
        ])).hexdigest()

    def _authorize(self, channel):
        grant = self.store.delivery(channel)
        if (not isinstance(grant, Delivery) or grant.route != self.route or grant.purpose != "billing"
                or grant.role != "publisher" or grant.operation not in (WITHDRAW, CORRECT)
                or grant.contract != CONTRACT or grant.digest != SCHEMA_SHA256):
            raise EhrRefusal("permission_denied")
        require_version(grant.version)
        row = self.row(grant.link.link_id)
        if grant.link != _historical(row) or row["state"] not in ("active", "revoked", "superseded"):
            raise EhrRefusal("permission_denied")
        if row["state"] != "active" and grant.operation != WITHDRAW:
            raise EhrRefusal("permission_denied")
        return grant

    def receive(self, channel, message):
        with self.store.transaction():
            grant = self._authorize(channel)
            validator = load_validator(self.schema, SCHEMA_SHA256)
            if not isinstance(message, dict):
                raise EhrRefusal()
            message = deepcopy(message)
            require_version(message.get("contract_version"))
            if message.get("message_type") != grant.operation or not validator.is_valid(message):
                raise EhrRefusal()
            if message["issuer"] != self.route.ehr_issuer:
                raise EhrRefusal("permission_denied")
            require_uuid(message["message_id"])
            message["message_id"] = message["message_id"].lower()
            key = self.route.practice_id, message["issuer"], message["message_id"]
            if not grant.link.matches(message):
                self.store.exception(key, grant.link.link_id)
                outcome = None
            else:
                outcome = self._process(key, grant.link, message)
            if self._authorize(channel) != grant:
                raise EhrRefusal("permission_denied")
        if outcome is None:
            # Commit the identifiers-only exception before refusing disclosure.
            raise EhrRefusal("permission_denied")
        return outcome

    def _process(self, key, link, message):
        targets, reason, unknown, conflict = _change(message)
        digest = self.links.tokens.fingerprint("clinical_delivery", message)
        prior = self.store.acceptance(key)
        if prior:
            if prior["digest"] != digest:
                raise EhrRefusal("version_content_conflict")
            return "outcome_retired" if prior["retired"] else prior["outcome"]

        scope = self._scope(link)
        now = self._time()
        event = str(uuid4())
        affected = set()
        for ref in sorted(targets):
            if not self.store.known(scope, ref):
                conflict = True
                continue
            self.store.guard(scope, ref, event)
            affected.update(self.store.affected(scope, ref))
        if conflict:
            self.store.exception(key, link.link_id)
        for case in sorted(affected):
            self._route_work(scope, case, event, reason)
        if unknown:
            self.store.count_exception(self.route.practice_id, now.date().isoformat())
        self.store.accept(key, digest, scope, event, reason, message["issued_at"], now.isoformat())
        return event

    def _route_work(self, scope, case, event, reason):
        # Preserve every event, but serialize all staff choices for one claim.
        # A withdrawal takes precedence over a correction that is still open.
        self.store.record_effect(scope, case, event)
        charge = self.store.charge(scope, case)
        current = self.store.current_work(scope, case)
        if current and current["decision"]:
            return
        owner = charge["owner"]
        if not self.store.member(self.route, owner):
            owner = self.store.cover(self.route)
        kind = "hold"
        if charge["submission"]:
            kind = "correction" if reason == "corrected" else "review"
            if current and current["kind"] == "review" and kind == "correction":
                kind, event = "review", current["event"]
        self.store.raise_work(scope, case, event, owner, kind)

    def _staff(self, capability, row=None):
        actor = self.links._actor(capability)
        if not self.store.member(self.route, actor.roster_id):
            raise RegistryAccessDenied()
        if row:
            patient, _ = self.links.patient(actor.practice_id, row["patient"])
            if (patient["patient_id"] != row["patient"] or patient["practice_id"] != actor.practice_id
                    or patient["office_id"] != actor.office_id or patient["active"] is not True):
                raise RegistryAccessDenied()
        return actor

    def _register(self, scope, payload, lines):
        procedures = {}
        common = []
        seen = set()
        for ref, resource in _pointers(payload):
            if (not ref[1].strip() or type(ref[2]) is not int or ref[:2] in seen):
                raise EhrRefusal()
            seen.add(ref[:2])
            self.store.observe(scope, ref, self.links.tokens.fingerprint("clinical_version", resource))
            if ref[0] == "Procedure":
                procedures[ref[1]] = ref
            else:
                # The claim's header uses every diagnosis in the signed result.
                common.append(ref)
        if not lines:
            raise EhrRefusal()
        if not procedures and all(p is None for p in lines):
            uses = {idx: list(common) for idx in range(1, len(lines) + 1)}
        else:
            if any(p not in procedures for p in lines) or len(set(lines)) != len(lines):
                raise EhrRefusal()
            uses = {idx: [*common, procedures[p]] for idx, p in enumerate(lines, 1)}
        if any(self.store.guarded(scope, ref) for refs in uses.values() for ref in refs):
            raise ApiFault(409, "action_held")
        return uses

    def active_patient(self, link, capability):
        """Resolve current read authority under the same lock as delivery and release."""
        row = self.row(link.link_id)
        if row["state"] != "active" or _historical(row) != link:
            raise RegistryAccessDenied()
        actor = self._staff(capability, row)
        return self.links.patient(actor.practice_id, row["patient"])[0]

    def check_charge(self, link, case_id, payload, lines, inputs, expected, *, capture=False):
        """Caller holds the journal transaction through the entire native operation."""
        key = opaque_id(case_id)
        row = self.row(link.link_id)
        capability = CAPTURE if capture else SUBMIT
        actor = self._staff(capability, row)
        if row["state"] != "active" or _historical(row) != link:
            raise RegistryAccessDenied()
        scope = self._scope(link)
        old = self.store.charge(scope, key)
        if old and (old["submission"] or self.store.current_work(scope, key)):
            raise ApiFault(409, "action_held")
        if (old and old["digest"] != expected) or (not old and (expected or not capture)):
            raise RegistryAccessDenied()
        uses = self._register(scope, payload, lines)
        digest = self.links.tokens.fingerprint("desk_charge", [scope, key, inputs, uses])
        if capture:
            self.store.restage(scope, key, digest, uses, old["owner"] if old else actor.roster_id)
        elif expected != digest or not self.store.matches_support(scope, key, uses):
            raise ApiFault(409, "action_held")
        if self.row(link.link_id) != row or self._staff(capability, row) != actor:
            raise RegistryAccessDenied()
        return scope, key, digest

    def stage(self, peer, link_id, case):
        return self._charge(peer, link_id, case, submit=False)

    def submit_simulated(self, peer, link_id, case):
        """The fixture seals the exact pair and records a simulated upload in this transaction."""
        return self._charge(peer, link_id, case, submit=True)

    def _charge(self, peer, link_id, case, *, submit):
        case = deepcopy(case)
        key = opaque_id(case["name"])
        capability = SUBMIT if submit else CAPTURE
        with self.store.transaction():
            row = self.row(link_id)
            actor = self._staff(capability, row)
            if row["state"] != "active":
                raise EhrRefusal("permission_denied")
            link = _historical(row)
            scope = self._scope(link)
            # The synthetic peer is in-process. Read, guard check, and release use
            # a single serialized transaction. No external call inside a DB lock.
            msg = read_final_visit(peer, link, case["chart_encounter_ref"], self.schema)
            if msg["payload"]["result"] != "facts":
                raise EhrRefusal()
            now = self._time()
            patient, _ = self.links.patient(actor.practice_id, row["patient"])
            claim, lines = self.store.prepare(patient, case, msg, now)
            uses = self._register(scope, msg["payload"], lines)
            # A matching edit in both the patient and roster still requires fresh review.
            digest = self.links.tokens.fingerprint("clinical_case", [scope, case, uses, claim["patient"]])
            if submit:
                self.store.submit(scope, key, digest, claim, now)
            else:
                self.store.stage(scope, key, digest, uses, actor.roster_id)
            if (self.row(link_id) != row or self._staff(capability, row) != actor
                    or self.links.patient(actor.practice_id, row["patient"])[0] != patient):
                raise RegistryAccessDenied()
            return key

    def support(self, link_id, case_id, line):
        """Authorized historical references only, even if the live link has ended."""
        if type(line) is not int or line < 1:
            raise ApiFault(400, "invalid_request")
        with self.store.transaction():
            row = self.row(link_id)
            actor = self._staff(REVIEW, row)
            scope = self._scope(_historical(row))
            refs = self.store.support(scope, opaque_id(case_id), line)
            if not refs:
                raise RegistryAccessDenied()
            self.store.trace_access(scope, case_id, line, actor.roster_id, self._time().isoformat())
            if self._staff(REVIEW, row) != actor or self.row(link_id) != row:
                raise RegistryAccessDenied()
            return refs

    def _encounter(self, scope, key):
        matches = [p["id"] for p in self.store.support(scope, key, 1) if p["resource_type"] == "Encounter"]
        if len(matches) != 1:
            raise RegistryAccessDenied()
        return matches[0]

    def _bound_case(self, scope, binding):
        if binding is None:
            return None
        name, stamp, batch, encounter = binding
        charge = self.store.charge(scope, opaque_id(name))
        if (not charge or charge["digest"] != stamp or self._encounter(scope, name) != encounter
                or (charge["submission"] and charge["submission"] != batch)):
            raise RegistryAccessDenied()
        return name

    def work(self, link_id, *, binding=None, verify_upload=None):
        with self.store.transaction():
            row = self.row(link_id)
            actor = self._staff(REVIEW, row)
            scope = self._scope(_historical(row))
            key = self._bound_case(scope, binding)
            items = self.store.tasks(scope, actor.roster_id)
            if key:
                items = [item for item in items if item["charge"] == key]
                for item in items:
                    if item["decision"]:
                        receipt = self.store.upload(scope, key)
                        verify_request(self.store.follow_up(scope, key), item, receipt)
                        if not verify_upload:
                            raise RegistryAccessDenied()
                        with verify_upload() as current:
                            if current != receipt:
                                raise RegistryAccessDenied()
            if self._staff(REVIEW, row) != actor:
                raise RegistryAccessDenied()
            return [self._view(item) for item in items]

    @staticmethod
    def _view(item):
        choices = {"review": ("correct", "void"), "correction": ("correct",), "hold": ()}
        return {
            **item, "actions": () if item["decision"] else choices[item["kind"]],
            "reason": "withdrawn by the EHR" if item["reason"] == "withdrawn" else item["reason"],
        }

    def decide(self, link_id, work_id, action, *, binding=None, verify_upload=None):
        """Request a staff follow-up. No automatic correction, void or transmission."""
        if action not in ("correct", "void"):
            raise ApiFault(400, "invalid_request")
        with self.store.transaction():
            row = self.row(link_id)
            actor = self._staff(REVIEW, row)
            scope = self._scope(_historical(row))
            case_id = self._bound_case(scope, binding)
            item = self.store.task(scope, opaque_id(work_id), actor.roster_id)
            if (not item or (case_id is not None and item["charge"] != case_id)
                    or (not item["decision"] and action not in self._view(item)["actions"])):
                raise RegistryAccessDenied()
            receipt = self.store.upload(scope, item["charge"])
            charge = self.store.charge(scope, item["charge"])
            if not receipt or not charge or receipt.batch != charge["submission"]:
                raise RegistryAccessDenied()
            if binding is None:
                # Only the self-contained simulator owns its own frozen bytes.
                check = nullcontext(self.store.simulated_receipt(receipt.batch))
            elif verify_upload:
                check = verify_upload()
            else:
                raise RegistryAccessDenied()
            with check as current:
                if current != receipt:
                    raise RegistryAccessDenied()
                request_review(self.store, scope, link_id, item, action, receipt, self._time().isoformat())
                if self._staff(REVIEW, row) != actor or self.row(link_id) != row:
                    raise RegistryAccessDenied()

    @contextmanager
    def follow_ups(self, receipt):
        """Only work assigned to this reviewer in this practice and office."""
        with self.store.transaction():
            actor = self._staff(REVIEW)
            result = []
            sources = []
            for request in self.store.assigned_requests(receipt.batch, actor.roster_id):
                row = self.row(request["link_id"])
                sources.append(row)
                scope = self._scope(_historical(row))
                key = request["charge"]
                if (scope != request["scope"] or self._staff(REVIEW, row) != actor
                        or self.store.upload(scope, key) != receipt):
                    raise RegistryAccessDenied()
                work = self.store.task(scope, request["work_id"], actor.roster_id)
                verify_request(request, work, receipt)
                charge = self.store.charge(scope, key)
                if not charge or charge["submission"] != receipt.batch:
                    raise RegistryAccessDenied()
                result.append({
                    "case": key, "stamp": charge["digest"], "link": _historical(row),
                    "encounter": self._encounter(scope, key),
                    "action": request["action"], "requested_at": request["requested_at"],
                    "reason": self._view(work)["reason"],
                })
            yield result
            if self._staff(REVIEW) != actor:
                raise RegistryAccessDenied()
            for row in sources:
                if self.row(row["link_id"]) != row or self._staff(REVIEW, row) != actor:
                    raise RegistryAccessDenied()

    def _designated(self, actor):
        if self.store.operator(actor.practice_id) != actor.roster_id:
            raise RegistryAccessDenied()
        return actor

    def _exception_operator(self):
        # Practice aggregates require no patient access or office selection.
        user, grant = self.links.session()
        actor = authorize_registry_action(user, grant, practice_id=self.route.practice_id, capability=OPERATE)
        return self._designated(actor)

    def retire_withdrawal(self, message_id, signatures):
        """Keep the clinical event supporting work and suppress its replay result."""
        require_uuid(message_id)
        with self.store.transaction():
            actor = self._designated(self._staff(OPERATE))
            self.store.retire_withdrawal(self.route, message_id.lower(), signatures, actor.roster_id)
            if self._designated(self._staff(OPERATE)) != actor:
                raise RegistryAccessDenied()

    def exceptions(self):
        with self.store.transaction():
            actor = self._exception_operator()
            counts = self.store.counts(actor.practice_id)
            result = [period_count(row.get("period"), row.get("total")) for row in counts]
            if self._exception_operator() != actor:
                raise RegistryAccessDenied()
            return result
