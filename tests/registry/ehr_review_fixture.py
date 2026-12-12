"""Independent synthetic EHR for the two directions of the identity review contract."""

from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

from open_practice.clinical_handoff import ClinicalLink
from open_practice.ehr_contract import EhrRefusal, load_validator
from open_practice.registry.ehr_link import DIGEST

from ehr_link_fixture import ChartDouble, _triple


class ReviewChart(ChartDouble):
    def __init__(self, issuer, schema):
        super().__init__(issuer, schema)
        self.states = {}
        self.origins = {}
        self.decisions = {}
        self.receipts = {}
        self.applied = {}

    def exchange(self, message, *, if_match):
        if self.states.get(message.get("link_id")) == "revoked":
            raise EhrRefusal("link_revoked")
        result = super().exchange(message, if_match=if_match)
        key = result["link_id"]
        if key not in self.states:
            self.origins[key] = deepcopy(result)
            self.states[key] = "active" if result["payload"]["result"] == "linked" else "identity_review"
        return result

    def status(self, key):
        return self.states[key]

    def _send(self, key, kind, payload, **metadata):
        origin = self.origins[key]
        message = {
            **{k: deepcopy(origin[k]) for k in ("contract", "contract_version", "link_id", "subject", "issuer")},
            "message_id": str(uuid4()), "issued_at": datetime.now(timezone.utc).isoformat(),
            "message_type": kind, "payload": payload, **metadata,
        }
        if not load_validator(self.schema, DIGEST).is_valid(message):
            raise EhrRefusal()
        return message

    def decision(self, key, outcome, *, review_id=None):
        # Constructing a message is separate from applying it so tests can try
        # schema-valid decisions that the authenticated sender may not make.
        origin = self.origins[key]
        data = {"review_id": review_id or origin["payload"]["review_id"],
                "outcome": outcome, "resolved_by": "chart-reviewer"}
        if outcome == "confirmed":
            submitted, _ = self.replies[origin["correlation_id"]]
            data["applied_version"] = submitted["payload"]["demographic_version"]
        return self._send(key, "link.review_resolved", data)

    def resolve(self, key, outcome):
        origin = self.origins[key]
        if self.states[key] != "identity_review" or "review_id" not in origin["payload"]:
            raise EhrRefusal("unauthorized")
        notice = self.decision(key, outcome)
        if outcome == "confirmed":
            if origin["payload"]["review_reason"] == "second_active_link_same_issuer":
                raise EhrRefusal("unauthorized")
            subject = origin["subject"]
            source, target = _triple(subject["openpractice_patient"]), _triple(subject["ehr_patient"])
            if any(link.practice_patient == source or link.ehr_patient == target for link in self.links.values()):
                raise EhrRefusal("unauthorized")
            submitted, _ = self.replies[origin["correlation_id"]]
            self.applied[key] = deepcopy(submitted["payload"]["snapshot"])
            self.links[key] = ClinicalLink(key, source, target)
            self.states[key] = "active"
        else:
            self._end(key)
        self.decisions[key] = deepcopy(notice)
        return notice

    def _end(self, key):
        self.states[key] = "revoked"
        self.links.pop(key, None)

    def revoke(self, key):
        notice = self._send(key, "link.revoked", {"revoked_by": "chart-reviewer", "reason": "wrong_patient"})
        self._end(key)
        return notice

    def dispatch(self, notice):
        key = notice["link_id"]
        if notice["payload"].get("outcome") == "confirmed":
            if self.states[key] != "active" or self.decisions.get(key) != notice:
                return None
        return deepcopy(notice)

    def accept(self, notice):
        key = notice["link_id"]
        if (not load_validator(self.schema, DIGEST).is_valid(notice)
                or notice["issuer"] != self.route.practice_issuer
                or notice["subject"] != self.origins[key]["subject"]):
            raise EhrRefusal()
        mid = notice["message_id"]
        if mid in self.receipts:
            original, ack = self.receipts[mid]
            if notice != original:
                raise EhrRefusal("version_content_conflict")
            return deepcopy(ack)
        if notice["message_type"] == "link.revoked":
            self._end(key)
        elif notice["message_type"] == "link.review_resolved":
            # A registry-side conflict follows a successful chart link.result.
            # A foreign resolution must never override a chart-owned review.
            if self.origins[key]["payload"]["result"] != "linked" or self.states[key] == "identity_review":
                raise EhrRefusal("unauthorized")
            if notice["payload"]["outcome"] == "revoked":
                self._end(key)
            elif self.states[key] != "active":
                raise EhrRefusal("link_revoked")
        else:
            raise EhrRefusal()
        ack = self._send(key, "message.ack", {"acked_message_id": mid, "result": "received"}, correlation_id=mid)
        self.receipts[mid] = deepcopy(notice), deepcopy(ack)
        return ack

    def hold(self, key):
        change = self._update(key, "birth_date", "1990-04-08")
        self.states[key] = "identity_review"
        self.links.pop(key)
        return change, self._send(key, "demographics.ack", {
            "acked_message_id": change["message_id"], "result": "identity_review",
            "demographic_version": change["payload"]["demographic_version"],
            "review_reason": "date_of_birth_change_held", "review_id": str(uuid4()),
        }, correlation_id=change["message_id"])

    def _update(self, key, field, value):
        origin = self.origins[key]
        sent, _ = self.replies[origin["correlation_id"]]
        update = {
            **deepcopy(sent), "message_id": str(uuid4()), "message_type": "demographics.updated",
            "payload": {
                "demographic_version": sent["payload"]["demographic_version"] + 1,
                "changed_fields": [field], "identity_significant": field == "birth_date",
                "provenance": {"actor_ref": "registrar-1", "source": "staff", "reason": "staff_correction"},
                "snapshot": {**sent["payload"]["snapshot"], field: value},
            },
        }
        if not load_validator(self.schema, DIGEST).is_valid(update):
            raise EhrRefusal()
        return update

    def try_update(self, key):
        update = self._update(key, "preferred_name", "Synthetic change")
        if self.states[key] == "identity_review":
            return "identity_review"
        if self.states[key] != "active":
            return "rejected"
        self.applied[key] = update["payload"]["snapshot"]
        return "applied"
