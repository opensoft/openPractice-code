"""EB-05. Apply identity decisions to scoped link references, never patient rows.

The journal port owns the transaction. Its isolated implementation uses SQLite.
Only the integration transport supplies PeerAccess and the local dispatch record.
"""

from datetime import datetime, timezone
from uuid import uuid4

from open_practice.ehr_contract import VERSION, EhrRefusal, load_validator

from .context import RegistryAccessDenied
from .ehr_link import CONTRACT, DIGEST, _reference, _validate
from .transport import ApiFault, closed_fields, opaque_id


REVIEW_CAPABILITY = "patient.ehr.review"
RESOLVED = "link.review_resolved"
CORRECTION = "correction.resolved"
HOLD_REJECTED = "demographics.hold_rejected"
REVOKED = "link.revoked"
TERMINAL = {"revoked": "link_revoked", "superseded": "link_superseded"}
DUPLICATE = "second_active_link_same_issuer"


def _subject(row):
    result = {"openpractice_patient": _reference(
        row["practice_issuer"], row["practice_namespace"], row["patient"],
    )}
    if row["target"]:
        result["ehr_patient"] = _reference(row["ehr_issuer"], row["ehr_namespace"], row["target"])
    return result


def _message(row, kind, payload, *, correlation=None):
    message = {
        "contract": CONTRACT, "contract_version": VERSION, "message_type": kind,
        "message_id": str(uuid4()), "issuer": row["practice_issuer"],
        "issued_at": datetime.now(timezone.utc).isoformat(), "link_id": row["link_id"],
        "subject": _subject(row), "payload": payload,
    }
    if correlation:
        message["correlation_id"] = correlation
    return message


def _ack(validator, row, message, rejection=None):
    payload = {"acked_message_id": message["message_id"], "result": "received"}
    if rejection:
        payload.update(result="rejected", reject_reason=rejection)
    reply = _message(row, "message.ack", payload, correlation=message["message_id"])
    _validate(validator, reply, "message.ack")
    return reply


class LinkReviews:
    def __init__(self, links):
        self.links = links
        self.journal = links.journal

    def _row(self, link_id):
        row = self.journal.entry(link_id)
        route = self.links.route
        if (not row or row["practice_issuer"] != route.practice_issuer
                or row["ehr_issuer"] != route.ehr_issuer or row["practice_id"] != route.practice_id
                or row["office_id"] != route.office_id):
            raise EhrRefusal("link_unknown")
        return row

    def _check_reviewer(self, row, actor):
        patient, _ = self.links.patient(actor.practice_id, row["patient"])
        if (patient["practice_id"] != actor.practice_id or patient["office_id"] != actor.office_id
                or patient["patient_id"] != row["patient"] or self.links._actor(REVIEW_CAPABILITY) != actor):
            raise RegistryAccessDenied("Registry access denied.")

    def _decision(self, row, resolver, payload):
        if (row["state"] != "identity_review" or row["resolver"] != resolver
                or row["review_id"] != payload["review_id"]):
            raise EhrRefusal("unauthorized")
        if payload["outcome"] == "revoked":
            if "applied_version" in payload:
                raise EhrRefusal()
            return "revoked"
        if row["reason"] == DUPLICATE or not row["target"] or self.journal.conflict(row):
            raise EhrRefusal("unauthorized")
        self._confirm(row, payload)
        return "active"

    def _confirm(self, row, payload):
        # A registry-backed link must use the atomic publication path.
        if self.links.as_of is not None or row["reason"] == "date_of_birth_change_held":
            raise EhrRefusal("unauthorized")
        version = payload.get("applied_version")
        if row["resolver"] == "ehr" and (type(version) is not int or version != row["version"]):
            raise EhrRefusal()

    def _reject_hold(self, row, message):
        raise EhrRefusal("unauthorized")

    def resolve(self, request):
        closed_fields(request, {"link_id", "review_id", "outcome"})
        if request["outcome"] not in ("confirmed", "revoked"):
            raise ApiFault(400, "invalid_request")
        return self._local(request, RESOLVED)

    def revoke(self, request):
        closed_fields(request, {"link_id", "reason"})
        return self._local(request, REVOKED)

    def _local(self, request, kind):
        # Local revocation remains effective even while the peer is offline.
        actor = self.links._actor(REVIEW_CAPABILITY)
        validator = load_validator(self.links.schema_path, DIGEST)
        with self.journal.transaction():
            row = self._row(opaque_id(request["link_id"]))
            if kind == RESOLVED:
                payload = {"review_id": request["review_id"], "outcome": request["outcome"],
                           "resolved_by": actor.roster_id}
                state = self._decision(row, "openpractice", payload)
                reason = row["reason"]
            else:
                if row["state"] not in ("active", "identity_review"):
                    raise EhrRefusal(TERMINAL.get(row["state"], "link_unknown"))
                state, reason = "revoked", request["reason"]
                payload = {"reason": reason, "revoked_by": actor.roster_id}
            message = _message(row, kind, payload)
            _validate(validator, message, kind)
            self._check_reviewer(row, actor)
            self.journal.transition(row, state, message, actor.roster_id, reason)
            self.journal.enqueue(message)
            return {"link_id": row["link_id"], "status": state, "message_id": message["message_id"]}

    def record_hold(self, message, *, access):
        """An identity hold can only refer to an update actually dispatched for this link."""
        if self.links.as_of is not None:
            raise EhrRefusal("unauthorized")
        with self.journal.transaction():
            _, row = self._incoming(message, access, ("demographics.ack",))
            digest = self.links.tokens.fingerprint("ehr_review", message)
            if self.journal.replay(message, digest):
                return
            self._record_hold(row, message)
            self.journal.remember(message, digest, {"recorded": True})

    def _record_hold(self, row, message):
        data = message["payload"]
        update_id = data["acked_message_id"]
        sent = self.journal.dispatched(update_id)
        if not sent or sent["link_id"] != row["link_id"] or sent["held"] or row["state"] != "active":
            raise EhrRefusal()
        if (message.get("correlation_id") != update_id or message["message_id"] == update_id
                or type(data["demographic_version"]) is not int or data["demographic_version"] != sent["version"]):
            raise EhrRefusal()
        if (data["result"] != "identity_review" or data.get("review_reason") != "date_of_birth_change_held"
                or "review_id" not in data or "reject_reason" in data):
            raise EhrRefusal()
        self.links._admit(row["patient"])
        self.journal.hold(row, message)

    def _incoming(self, message, access, kinds):
        if not isinstance(message, dict) or message.get("message_type") not in kinds:
            raise EhrRefusal()
        validator = self.links._admit_channel(access)
        _validate(validator, message, message["message_type"])
        return validator, self._bound_link(message, access)

    def _bound_link(self, message, access):
        row = self._row(message["link_id"])
        if (access.subject != row["patient"] or message.get("issuer") != row["ehr_issuer"]
                or message.get("subject") != _subject(row)):
            raise EhrRefusal("unauthorized")
        self.links._admit(row["patient"])
        return row

    def receive(self, message, *, access):
        """One atomic transition and receipt, including after a dropped response."""
        with self.journal.transaction():
            return self._receive_locked(message, access)

    def _receive_locked(self, message, access):
        validator, row = self._incoming(message, access, (RESOLVED, REVOKED, HOLD_REJECTED))
        kind, payload = message["message_type"], message["payload"]
        digest = self.links.tokens.fingerprint("ehr_review", message)
        replay = self.journal.replay(message, digest)
        if row["state"] in TERMINAL:
            if replay and payload.get("outcome") != "confirmed":
                return replay
            return _ack(validator, row, message, TERMINAL[row["state"]])
        if replay:
            return replay
        if kind == HOLD_REJECTED:
            self._reject_hold(row, message)
            state, actor, reason = "identity_review", message["issuer"], payload["reason"]
        elif kind == RESOLVED:
            state = self._decision(row, "ehr", payload)
            actor, reason = payload["resolved_by"], row["reason"]
        else:
            if row["state"] not in ("active", "identity_review"):
                raise EhrRefusal("link_unknown")
            state, actor, reason = "revoked", payload["revoked_by"], payload["reason"]
        ack = _ack(validator, row, message)
        self.links._admit(row["patient"])
        self.journal.transition(row, state, message, actor, reason)
        self.journal.remember(message, digest, ack)
        return ack

    def outgoing(self, message_id):
        """Authorize the saved message again at each attempt, including retries."""
        with self.journal.transaction():
            message = self.journal.pending(message_id)
            if not message:
                return None
            if message.get("message_type") not in (RESOLVED, REVOKED, CORRECTION) or message.get("message_id") != message_id:
                raise EhrRefusal()
            row = self._row(message["link_id"])
            validator = self.links._admit(row["patient"])
            _validate(validator, message, message["message_type"])
            if message["message_type"] == CORRECTION:
                if row["state"] in TERMINAL:
                    self.journal.finish(message_id, "suppressed")
                    return None
                if row["state"] != "active":
                    return None
                if not self.journal.signed_resolution(message, self.links.tokens.fingerprint("resolution", message)):
                    raise EhrRefusal()
            if message["payload"].get("outcome") == "confirmed" and (
                row["state"] != "active" or row["resolver"] != "openpractice"
                or row["review_id"] != message["payload"]["review_id"]
            ):
                self.journal.finish(message_id, "suppressed")
                return None
            if message["subject"] != _subject(row) or message["issuer"] != row["practice_issuer"]:
                raise EhrRefusal()
            self.journal.dispatched_notice(message_id)
            return message

    def acknowledge(self, message, *, access):
        with self.journal.transaction():
            _, row = self._incoming(message, access, ("message.ack",))
            digest = self.links.tokens.fingerprint("ehr_review", message)
            if self.journal.replay(message, digest):
                return
            payload = message["payload"]
            key = payload["acked_message_id"]
            if (message.get("correlation_id") != key or message["message_id"] == key
                    or (payload["result"] == "rejected") != ("reject_reason" in payload)):
                raise EhrRefusal()
            sent = self.journal.sent(key)
            if (not sent or sent["link_id"] != row["link_id"]
                    or sent["message_type"] not in (RESOLVED, REVOKED, CORRECTION)):
                raise EhrRefusal()
            self.links._admit(row["patient"])
            self.journal.finish(key, payload["result"])
            self.journal.remember(message, digest, {"recorded": True})
