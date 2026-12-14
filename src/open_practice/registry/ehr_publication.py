"""EB-06/07. Local edits and a separate worker for the isolated registry link port."""

import json
from uuid import uuid4

from cryptography.fernet import InvalidToken

from open_practice.ehr_contract import EhrRefusal, call_peer, load_validator
from .context import RegistryAccessDenied
from .ehr_link import DIGEST, _validate
from .ehr_review import TERMINAL, _message, _subject
from .ehr_resumption import PublicationReviews
from .ehr_snapshot import registry_snapshot
from .patients import IDENTITY_FIELDS
from .tokens import canonical_json
from .transport import ApiFault


UPDATED = "demographics.updated"
ACK = "demographics.ack"
EDIT_CAPABILITIES = {"patient.update", "patient.contact.update", "patient.communication.update", "patient.lifecycle"}


def _project(patient, day):
    try:
        return registry_snapshot(patient, day)
    except EhrRefusal:
        # Conflicting privacy instructions need local correction, not a guessed destination.
        return None


def _check_ack(message, sent):
    body = message["payload"]
    request = sent["message_id"]
    version = body["demographic_version"]
    if (message.get("correlation_id") != request or message["message_id"] == request
            or body["acked_message_id"] != request or message["link_id"] != sent["link_id"]
            or type(version) is not int or version != sent["payload"]["demographic_version"]):
        raise EhrRefusal()
    required = {"acked_message_id", "demographic_version", "result"}
    if body["result"] == "identity_review":
        required.update(("review_id", "review_reason"))
    if body["result"] == "rejected":
        required.add("reject_reason")
    if set(body) != required:
        raise EhrRefusal()
    return body


def demographic_message(row, snapshot, version, changed, actor_ref, *, source="staff", reason=None, request_id=None):
    if reason is None:
        reason = "status_change" if "administrative_status" in changed else "staff_correction"
    body = {
        "demographic_version": version, "changed_fields": changed,
        "identity_significant": bool(set(IDENTITY_FIELDS).intersection(changed)),
        "provenance": {"actor_ref": actor_ref, "source": source, "reason": reason},
        "snapshot": snapshot,
    }
    if request_id:
        body["correction_request_id"] = request_id
        body["provenance"]["reason"] = "correction_request_accepted"
    return _message(row, UPDATED, body)


class Delivery:
    """Run the same leased dispatch and receipt checks on both journals."""

    def __init__(self, links, *, max_attempts, owner_roster):
        if type(max_attempts) is not int or max_attempts < 1 or not owner_roster:
            raise ValueError("Missing delivery policy.")
        self.links = links
        self.reviews = PublicationReviews(self)
        self.store = links.journal
        self.max_attempts = max_attempts
        self.owner = owner_roster
        self.cipher = links.tokens.cipher

    def _unseal(self, job, row):
        try:
            message = json.loads(self.cipher.decrypt(job["sealed"]))
        except (InvalidToken, TypeError, ValueError):
            raise EhrRefusal() from None
        _validate(load_validator(self.links.schema_path, DIGEST), message, UPDATED)
        if (message["message_id"] != job["message_id"] or message["link_id"] != row["link_id"]
                or message["issuer"] != row["practice_issuer"] or message["subject"] != _subject(row)
                or message["payload"]["demographic_version"] != job["version"]):
            raise EhrRefusal()
        return message

    def _reserve(self, message_id):
        # Never hold the registry lock during network I/O. A crashed worker's
        # lease expires, so a retry can claim the same sealed envelope.
        with self.store.transaction():
            job = self.store.available(message_id)
            if not job:
                return None
            row = self.reviews._row(job["link_id"])
            if row["state"] in TERMINAL:
                self.store.suppress(row["link_id"])
                return None
            if row["state"] != "active":
                return None
            if job["attempts"] >= self.max_attempts:
                self.store.exhaust(message_id)
                return None
            try:
                sent = self._unseal(job, row)
            except EhrRefusal:
                self.store.exhaust(message_id)
                return None
            attempt = str(uuid4())
            self.store.reserve(sent, attempt)
            return sent, attempt, row["patient"]

    def drain(self, *, limit):
        """Attempt each available job on this route at most once per worker pass."""
        if type(limit) is not int or limit < 1:
            raise ValueError("A positive batch size is required.")
        with self.store.transaction():
            keys = list(self.store.ready(self.links.route, limit))
        return [self.deliver(key) for key in keys]

    def deliver(self, message_id):
        """One background attempt. The local edit has already committed."""
        reserved = self._reserve(message_id)
        if not reserved:
            return "skipped"
        sent, attempt, patient = reserved
        try:
            access = call_peer(self.links.peer.access, patient)
            self.links._admit_channel(access)
            if access.subject != patient:
                raise EhrRefusal("unauthorized")
            # Recheck after channel negotiation in case the link ended while waiting.
            with self.store.transaction():
                row = self.reviews._row(sent["link_id"])
                if row["state"] in TERMINAL:
                    self.store.suppress(row["link_id"])
                    return "skipped"
                if row["state"] != "active" or not self.store.owns(message_id, attempt):
                    return "skipped"
                if not self.store.dispatched(message_id):
                    self.store.record_dispatch(sent)
            reply = call_peer(self.links.peer.publish, sent)
            if not isinstance(reply, dict) or reply.get("correlation_id") != message_id:
                raise EhrRefusal()
            return self.acknowledge(reply, access=access)
        except (OSError, EhrRefusal):
            with self.store.transaction():
                return self.store.failed(message_id, attempt, self.max_attempts)

    def acknowledge(self, message, *, access):
        with self.store.transaction():
            _, row = self.reviews._incoming(message, access, (ACK,))
            digest = self.links.tokens.fingerprint("ehr_review", message)
            prior = self.store.replay(message, digest)
            if prior:
                return prior["result"]
            job = self.store.attempted(message["payload"]["acked_message_id"])
            if not job:
                raise EhrRefusal()
            sent = self._unseal(job, row)
            body = _check_ack(message, sent)
            outcome = body["result"]
            if outcome == "identity_review":
                self.reviews._observe_hold(row, job, message)
            self.store.acknowledge(message)
            self.store.remember(message, digest, {"result": outcome})
            return outcome


class Publications(Delivery):
    """Internal registry transaction and background dispatch, never a browser-supplied snapshot."""

    def __init__(self, links, *, max_attempts, owner_roster):
        super().__init__(links, max_attempts=max_attempts, owner_roster=owner_roster)
        if not callable(links.as_of):
            raise ValueError("A dated registry projection is required.")

    def _read(self, patient_id, actor):
        patient, version = self.links.patient(actor.practice_id, patient_id)
        if (patient["patient_id"] != patient_id or patient["practice_id"] != actor.practice_id
                or patient["office_id"] != actor.office_id):
            raise RegistryAccessDenied("Registry access denied.")
        if type(version) is not int or version < 1:
            raise EhrRefusal()
        return patient, version

    def edit(self, patient_id, capability, write):
        """Run a trusted registry command under its lock. Never call the EHR during an edit."""
        if capability not in EDIT_CAPABILITIES:
            raise RegistryAccessDenied("Registry access denied.")
        actor = self.links._actor(capability)
        with self.store.transaction():
            return self._edit_locked(patient_id, capability, write, actor)

    def _edit_locked(self, patient_id, capability, write, actor, *, correction=None):
        """The caller owns the transaction so a signed correction can also record its decision."""
        patient, version = self._read(patient_id, actor)
        day = self.links.as_of()
        before = _project(patient, day)
        previous_dob = patient["birth_date"]
        result = write(patient)
        current, check = self._read(patient_id, actor)
        if check != version:
            raise EhrRefusal("version_content_conflict")
        after = _project(current, day)
        if before is None or after is None or before != after:
            changed = sorted(k for k in ((before or {}).keys() | (after or {}).keys())
                             if (before or {}).get(k) != (after or {}).get(k))
            self.store.advance(actor.practice_id, patient_id, version, changed)
            if capability == "patient.update" and previous_dob != current["birth_date"]:
                self.reviews._corrected(patient_id, actor)
            sent = False
            for row in self.store.active_rows(self.links.route, patient_id):
                request_id = None
                if correction and row["link_id"] == correction["link_id"]:
                    request_id = correction["request_id"]
                    sent = True
                self._enqueue(row, after, version + 1, changed, actor.roster_id, request_id=request_id)
            if correction and not sent:
                raise EhrRefusal("link_unknown")
        elif correction:
            raise ApiFault(409, "stale_revision")
        if self.links._actor(capability) != actor:
            raise RegistryAccessDenied("Registry access denied.")
        return result

    def _enqueue(self, row, snapshot, version, changed, actor_ref, *, source="staff", reason=None, cause="",
                 request_id=None):
        message = demographic_message(row, snapshot, version, changed, actor_ref, source=source, reason=reason,
                                      request_id=request_id)
        try:
            _validate(load_validator(self.links.schema_path, DIGEST), message, UPDATED)
        except EhrRefusal:
            if cause or request_id:
                raise
            self.store.block(row, version, self.owner)
            return
        sealed = self.links.tokens.cipher.encrypt(canonical_json(message))
        self.store.enqueue_update(message, sealed, self.owner, cause)

    def patient_alerts(self, patient_id, *, expected_version=None):
        actor = self.links._actor("patient.read")
        with self.store.transaction():
            _, current = self._read(patient_id, actor)
            if expected_version is not None and expected_version != current:
                raise ApiFault(409, "stale_revision")
            alerts = self.store.alerts(actor.practice_id, actor.office_id, patient_id)
            if self.links._actor("patient.read") != actor:
                raise RegistryAccessDenied("Registry access denied.")
            return alerts
