"""EB-09. Authenticated EHR corrections and explicit, version-bound staff decisions."""

from dataclasses import asdict, dataclass
import json
from uuid import uuid4

from cryptography.fernet import InvalidToken

from open_practice.ehr_contract import EhrRefusal, load_validator, log_rejection, require_uuid
from . import patients, same_person
from .context import RegistryAccessDenied
from .ehr_link import CONTRACT, DIGEST, _validate
from .ehr_review import CORRECTION, REVIEW_CAPABILITY, TERMINAL, _message
from .tokens import canonical_json
from .transport import ApiFault, closed_fields, opaque_id


REQUEST = "demographics.correction_requested"
ACK = "correction.ack"
DECLINES = frozenset({"source_value_verified", "insufficient_evidence",
                      "not_an_administrative_field", "superseded_by_later_change"})


@dataclass(frozen=True)
class CorrectionRoute:
    owner: str
    cover: str
    controller: str
    due_seconds: int = 86400

    def __post_init__(self):
        if (not all(isinstance(ref, str) and ref.strip() for ref in (self.owner, self.cover, self.controller))
                or type(self.due_seconds) is not int or self.due_seconds <= 0):
            raise ValueError("Missing work assignment or deadline.")


def _proposal(body):
    fields = body["fields"]
    values = dict(body.get("proposed", {}))
    if len(fields) != len(set(fields)) or not values.keys() <= set(fields):
        raise EhrRefusal()
    # A single name may arrive as either family or a single given name.
    name = values.get("legal_name")
    if name and (set(name) == {"family"} or (set(name) == {"given"} and len(name["given"]) == 1)):
        values["legal_name"] = {"single": name["family"] if "family" in name else name["given"][0]}
    try:
        return patients.parse_changes(values) if values else {}
    except patients.PatientInputError:
        raise EhrRefusal() from None


class Corrections:
    """The publisher and work journal share the same practice lock and transaction."""

    def __init__(self, publisher, *, route, now):
        self.publisher = publisher
        self.links = publisher.links
        self.journal = publisher.store
        self.tokens = self.links.tokens
        self.route = route
        self.now = now

    def receive(self, message, *, access):
        with self.journal.transaction():
            validator = self.links._admit_channel(access)
            if (not isinstance(message, dict) or message.get("contract") != CONTRACT
                    or message.get("message_type") != REQUEST or not isinstance(message.get("payload"), dict)):
                raise EhrRefusal()
            # Even a refusal needs a trusted return route and usable correlation IDs.
            require_uuid(message.get("message_id"))
            require_uuid(message.get("link_id"))
            require_uuid(message["payload"].get("request_id"))
            failure = None
            try:
                _validate(validator, message, REQUEST)
            except EhrRefusal as error:
                failure = error.code
            row = self.publisher.reviews._bound_link(message, access)
            if failure:
                return self._reject(validator, row, message, failure)
            digest = self.tokens.fingerprint("ehr_review", message)
            previous = self.journal.replay(message, digest)
            if previous:
                return previous
            body = message["payload"]
            response = {"request_id": body["request_id"], "result": "received"}
            if row["state"] in TERMINAL:
                response.update(result="rejected", reject_reason=TERMINAL[row["state"]])
            elif row["state"] not in ("active", "identity_review"):
                raise EhrRefusal("link_unknown")
            else:
                try:
                    _proposal(body)
                except EhrRefusal:
                    return self._reject(validator, row, message, "schema_invalid")
                else:
                    self._record(row, message)
            ack = _message(row, ACK, response, correlation=message["message_id"])
            _validate(validator, ack, ACK)
            self.links._admit(row["patient"])
            self.journal.remember(message, digest, ack)
            return ack

    def _reject(self, validator, row, message, reason):
        # Build the subject from the saved link. Never persist an invalid request or echo its proposal.
        ack = _message(row, ACK, {
            "request_id": message["payload"]["request_id"], "result": "rejected", "reject_reason": reason,
        }, correlation=message["message_id"])
        _validate(validator, ack, ACK)
        self.links._admit(row["patient"])
        log_rejection(message["message_id"], row["link_id"], reason)
        return ack

    def _record(self, row, message):
        body = message["payload"]
        prior = self.journal.request_by_issuer(row["ehr_issuer"], body["request_id"])
        # A retried request can have a new envelope. Bind the original correlation for resolution.
        original = prior["message_id"] if prior else message["message_id"]
        fingerprint = self.tokens.fingerprint("correction_request", [
            row["ehr_issuer"], row["link_id"], original, body,
        ])
        if prior:
            if prior["fingerprint"] != fingerprint:
                raise EhrRefusal("version_content_conflict")
            return
        self._validate_assignment(row)
        received = self.now()
        self.journal.add_correction({
            "work_id": str(uuid4()), "link_id": row["link_id"], "issuer": row["ehr_issuer"],
            "message_id": message["message_id"], "request_id": body["request_id"],
            "fingerprint": fingerprint, "sealed": self.tokens.cipher.encrypt(canonical_json(body)),
            "owner": self.route.owner, "cover": self.route.cover, "controller": self.route.controller,
            "received": received, "due": received + self.route.due_seconds, "tier": 2,
        })

    def _validate_assignment(self, row):
        """Native intake checks the proposed roster before creating work."""

    def _body(self, item):
        try:
            body = json.loads(self.tokens.cipher.decrypt(item["sealed"]))
        except (InvalidToken, ValueError, TypeError):
            raise EhrRefusal() from None
        digest = self.tokens.fingerprint("correction_request", [
            item["issuer"], item["link_id"], item["message_id"], body,
        ])
        if digest != item["fingerprint"] or body["request_id"] != item["request_id"]:
            raise EhrRefusal("version_content_conflict")
        return body

    def _staff(self):
        actor = self.links._actor(REVIEW_CAPABILITY)
        if self.links._actor("patient.update") != actor:
            raise RegistryAccessDenied("Registry access denied.")
        return actor

    def _assigned(self, item, actor):
        return item["owner"] == actor.roster_id or self.journal.was_raised(item["work_id"], actor.roster_id)

    def _require_independent(self, actor, patient):
        if actor.party_id in same_person.protected_members(actor.practice_id, patient["party_id"]):
            raise RegistryAccessDenied("Registry access denied.")

    def escalate(self, *, eligible=None):
        """A deadline worker calls this even when no one has opened the staff screen."""
        with self.journal.transaction():
            now = self.now()
            count = 0
            for item in self.journal.due_corrections(self.links.route, now):
                if eligible is not None and not eligible(item):
                    continue
                for recipient in {item["cover"], item["controller"]}:
                    self.journal.raise_work(item["work_id"], recipient, now)
                count += 1
            return count

    def _basis(self, actor, row, item, patient, version):
        identity = self.tokens.fingerprint("ehr_correction_identity", [
            patient["party_id"], patient["legal_name"], patient["birth_date"],
        ])
        return [asdict(actor), row["link_id"], row["review_id"], row["patient"], item["work_id"],
                item["fingerprint"], identity, patient["revision"], version]

    def work(self, patient_id, *, expected_version=None):
        actor = self._staff()
        with self.journal.transaction():
            patient, version = self.publisher._read(patient_id, actor)
            if expected_version is not None and version != expected_version:
                raise ApiFault(409, "stale_revision")
            now = self.now()
            self._require_independent(actor, patient)
            results = []
            links = {}
            for item in self.journal.open_corrections(self.links.route, patient_id):
                if not self._assigned(item, actor):
                    continue
                uid = item["link_id"]
                if uid not in links:
                    links[uid] = self.publisher.reviews._row(uid)
                row = links[uid]
                body = self._body(item)
                result = {
                    "work_id": item["work_id"], "owner": item["owner"], "tier": item["tier"],
                    "source": body["source"], "fields": body["fields"], "link_state": row["state"],
                    "age_seconds": max(0, now - item["received"]), "due": item["due"],
                    "overdue": now >= item["due"], "ehr_issuer": row["ehr_issuer"],
                }
                if row["state"] == "active":
                    proposed = _proposal(body)
                    current = {field: patient[field] for field in body["fields"]}
                    result.update(current=current, proposed=proposed,
                                  can_apply=set(proposed) == set(current) and current != proposed,
                                  comparison=self.tokens.seal("ehr_correction", self._basis(
                                      actor, row, item, patient, version), {}))
                results.append(result)
            if self._staff() != actor:
                raise RegistryAccessDenied("Registry access denied.")
            return results

    def decide(self, request):
        closed_fields(request, {"practice_id", "patient_id", "work_id", "comparison", "outcome"}, {"decline_reason"})
        actor = self._staff()
        if request["practice_id"] != actor.practice_id:
            raise RegistryAccessDenied("Registry access denied.")
        outcome, reason = request["outcome"], request.get("decline_reason")
        if not ((outcome == "applied" and "decline_reason" not in request)
                or (outcome == "declined" and isinstance(reason, str) and reason in DECLINES)):
            raise ApiFault(400, "invalid_request")
        with self.journal.transaction():
            item = self.journal.correction(opaque_id(request["work_id"]))
            if not item or item["state"] != "pending":
                raise ApiFault(409, "stale_revision")
            row = self.publisher.reviews._row(item["link_id"])
            if row["state"] != "active" or row["patient"] != request["patient_id"]:
                raise ApiFault(409, "stale_revision")
            patient, version = self.publisher._read(row["patient"], actor)
            self._require_independent(actor, patient)
            if not self._assigned(item, actor):
                raise RegistryAccessDenied("Registry access denied.")
            try:
                self.tokens.open(request["comparison"], "ehr_correction",
                                 self._basis(actor, row, item, patient, version))
            except ApiFault:
                raise ApiFault(409, "stale_revision") from None
            body = self._body(item)
            result = {"request_id": item["request_id"], "outcome": outcome}
            audit = None
            if outcome == "applied":
                audit = self._apply(item, body, patient, actor)
                result["demographic_version"] = version + 1
            else:
                result["decline_reason"] = reason
            message = _message(row, CORRECTION, result, correlation=item["message_id"])
            _validate(load_validator(self.links.schema_path, DIGEST), message, CORRECTION)
            self.journal.resolve_correction(item["work_id"], message, actor.roster_id, self.now(),
                                            self.tokens.fingerprint("resolution", message), audit)
            if self._staff() != actor:
                raise RegistryAccessDenied("Registry access denied.")
            return {"outcome": outcome}

    def _apply(self, item, body, patient, actor):
        changes = _proposal(body)
        if set(changes) != set(body["fields"]) or all(patient[k] == v for k, v in changes.items()):
            raise ApiFault(409, "stale_revision")

        def write(current):
            return patients.update_patient(current, changes, expected_revision=patient["revision"])

        updated = self.publisher._edit_locked(patient["patient_id"], "patient.update", write, actor, correction={**item, "fields": changes})
        return self.tokens.cipher.encrypt(canonical_json({
            "work_id": item["work_id"], "reason": "verified_correction",
            "before": {k: patient[k] for k in changes}, "after": {k: updated[k] for k in changes},
        }))
