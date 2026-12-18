"""EB-08. Resume a scoped demographic stream inside the review transaction."""

from uuid import uuid4

from open_practice.ehr_contract import EhrRefusal
from .context import RegistryAccessDenied
from .ehr_review import LinkReviews, REVIEW_CAPABILITY
from .ehr_snapshot import registry_snapshot
from .transport import ApiFault, closed_fields, opaque_id


HELD = "date_of_birth_change_held"
REPUBLISH = "republish_after_review"
REASSERT = "reassertion_after_hold_rejected"


class PublicationReviews(LinkReviews):
    """Keep decision, patient version, work item, receipt and new outbox entry atomic."""

    def __init__(self, publisher):
        super().__init__(publisher.links)
        self.publisher = publisher

    def record_hold(self, message, *, access):
        # Do not let the link-only entry point consume the delivery worker's receipt.
        if (not isinstance(message, dict) or not isinstance(message.get("payload"), dict)
                or message["payload"].get("result") != "identity_review"):
            raise EhrRefusal()
        self.publisher.acknowledge(message, access=access)

    def _observe_hold(self, row, job, message):
        body = message["payload"]
        if body["review_reason"] != HELD:
            raise EhrRefusal()
        # Delayed replies are still recorded. A closed dispatch cannot reopen a review.
        if job["state"] in ("acknowledged", "suppressed"):
            return
        if row["state"] == "active":
            if self.journal.completed(row["link_id"], body["review_id"]):
                raise EhrRefusal()
            self._record_hold(row, message)
        elif row["state"] == "identity_review":
            self._require_hold(row, body)
        else:
            return
        self.journal.mark_held(job["message_id"], body["review_id"])

    def _require_hold(self, row, body):
        if (row["state"] != "identity_review" or row["resolver"] != "ehr"
                or row["reason"] != HELD or row["review_id"] != body["review_id"]
                or self.journal.rejection(row)):
            raise EhrRefusal("unauthorized")

    def _confirmed_version(self, row, payload):
        applied = payload.get("applied_version")
        if applied is not None and type(applied) is not int:
            raise EhrRefusal()
        if row["reason"] == HELD:
            self._require_hold(row, payload)
            known, inflight = self.journal.review_versions(row)
            if not known or (applied is not None and applied not in known | inflight):
                raise EhrRefusal("unauthorized")
        elif applied is not None and applied != row["version"]:
            raise EhrRefusal()

        return applied

    def _confirm(self, row, payload):
        applied = self._confirmed_version(row, payload)
        patient, version = self.publisher._read(row["patient"], self.links.route)
        if applied is not None and applied > version:
            raise EhrRefusal()
        self.journal.suppress(row["link_id"])
        if applied == version:
            return
        changed = self.journal.changed_since(row, applied or row["version"])
        self.publisher._enqueue(
            row, registry_snapshot(patient, self.links.as_of()), version, changed,
            payload["resolved_by"], source="integration" if row["resolver"] == "ehr" else "staff",
            reason=REPUBLISH, cause=row["review_id"],
        )

    def _reject_hold(self, row, message):
        body = message["payload"]
        self._require_hold(row, body)
        versions = body["held_versions"]
        known, inflight = self.journal.review_versions(row)
        if (not known or any(type(v) is not int for v in versions) or len(set(versions)) != len(versions)
                or not known <= set(versions) <= known | inflight):
            raise EhrRefusal()
        self.journal.suppress(row["link_id"])
        self.journal.reject(row, versions, self.publisher.owner)

    def _resume(self, row, actor, resolution):
        if (row["state"] != "identity_review" or row["reason"] != HELD or row["resolver"] != "ehr"
                or not self.journal.rejection(row) or self.journal.conflict(row)):
            raise EhrRefusal("unauthorized")
        self.journal.close_rejection(row, resolution)
        event = {"issuer": row["practice_issuer"], "message_id": str(uuid4())}
        self.journal.transition(row, "active", event, actor.roster_id, resolution)

    def _corrected(self, patient_id, actor):
        # Only the trusted patient.update path with a real DOB change reaches here.
        for row in self.journal.rejected_rows(self.links.route, patient_id):
            self._resume(row, actor, "staff_correction")

    def reassert(self, request):
        """Explicit staff action. The caller cannot submit a snapshot or select a different DOB."""
        closed_fields(request, {"practice_id", "patient_id", "link_id", "review_id", "demographic_version"})
        actor = self.links._actor(REVIEW_CAPABILITY)
        if self.links._actor("patient.update") != actor:
            raise RegistryAccessDenied("Registry access denied.")
        with self.journal.transaction():
            row = self._row(opaque_id(request["link_id"]))
            if (row["patient"] != request["patient_id"] or row["review_id"] != request["review_id"]
                    or row["practice_id"] != request["practice_id"]):
                raise EhrRefusal("unauthorized")
            patient, version = self.publisher._read(row["patient"], actor)
            expected = request["demographic_version"]
            if type(expected) is not int or expected != version:
                raise ApiFault(409, "stale_revision")
            self._resume(row, actor, REASSERT)
            changed = self.journal.changed_since(row, row["version"])
            self.publisher._enqueue(
                row, registry_snapshot(patient, self.links.as_of()), version, changed,
                actor.roster_id, reason=REASSERT, cause=row["review_id"],
            )
            if self.links._actor(REVIEW_CAPABILITY) != actor or self.links._actor("patient.update") != actor:
                raise RegistryAccessDenied("Registry access denied.")
            return {"status": "queued"}
