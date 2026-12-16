"""EB-08 decisions on a locked registry and its site journal. No peer I/O here."""

import time
from uuid import uuid4

from open_practice.ehr_contract import EhrRefusal, load_validator
from .ehr_link import DIGEST, _validate
from .ehr_link_store import SiteLinkJournal, _check, _now
from .ehr_publication import UPDATED, demographic_message
from .ehr_resumption import HELD, REASSERT, REPUBLISH, PublicationReviews
from .transport import ApiFault
from .ehr_review import _subject


class ReviewJournal(SiteLinkJournal):
    """Keep a sealed, replayable receipt distinct from demographic acknowledgments."""

    def review_replay(self, message, digest):
        key = message["message_id"]
        self.cursor.execute("SELECT 1 FROM ehr_patient_update_receipt WHERE message_id=%s", (key,))
        _check(not self.cursor.fetchone())
        self.cursor.execute("SELECT evidence FROM ehr_patient_review_receipt WHERE message_id=%s", (key,))
        saved = self.cursor.fetchone()
        if saved:
            item = self._decode(saved[0])
            _check(item["digest"] == digest and item["reply"]["correlation_id"] == key)
            return item["reply"]

    def remember_review(self, message, digest, reply):
        uid = message["link_id"]
        if (message["payload"].get("outcome") != "revoked"
                and reply.get("payload", {}).get("reject_reason") != "link_revoked"):
            _check(not self._revoked(uid))
        evidence = self._seal(dict(digest=digest, notice=message, reply=reply))
        self.cursor.execute(
            "INSERT INTO ehr_patient_review_receipt(message_id,link_id,evidence) VALUES(%s,%s,%s)",
            (message["message_id"], uid, evidence))

    def suppress(self, link_id):
        self.cursor.execute(
            "UPDATE ehr_patient_link_outbox SET state='suppressed',lease=NULL,expires=NULL "
            "WHERE link_id=%s AND route_key=%s AND state IN ('pending','sending','work')",
            (link_id, self.route_key()))

    def review_versions(self, row):
        self.cursor.execute(
            "SELECT ordinal,held_for FROM ehr_patient_link_outbox WHERE link_id=%s AND route_key=%s "
            "AND dispatched=1 AND (held_for=%s OR (held_for IS NULL AND state IN ('pending','sending','work'))) "
            "FOR UPDATE", (row["link_id"], self.route_key(), row["review_id"]))
        jobs = self.cursor.fetchall()
        return ({v for v, held in jobs if held}, {v for v, held in jobs if not held})

    def rejection(self, row):
        return self._read(row["link_id"]).get("rejection")

    def _held(self, row):
        saved = self._read(row["link_id"])
        _check(saved and saved["state"] == "identity_review" and saved["resolver"] == "ehr"
               and saved["review_id"] == row["review_id"] and saved["target"])
        if not saved.get("delivery_hold"):
            # Initial EHR identity reviews have never owned the active slots.
            _check(saved["peer_result"] == "identity_review" and saved["reason"] != HELD)
            return saved
        _check(saved["reason"] == HELD)
        self.cursor.execute("SELECT target_key FROM ehr_patient_link_hold WHERE link_id=%s FOR UPDATE",
                            (row["link_id"],))
        held = self.cursor.fetchone()
        _check(held and held[0] == self._index("target", saved["target"]))
        return saved

    def conflict(self, row):
        saved = self._held(row)
        target = self._index("target", saved["target"])
        if not saved.get("delivery_hold") and self._held_target(target):
            return True
        return bool(self._active_conflicts(self._index("patient", saved["patient"]), target))

    def reject(self, row, versions, owner):
        _check(owner and not self.rejection(row))
        row["rejection"] = dict(versions=sorted(versions), owner=owner)

    def transition(self, row, state, event, actor, reason):
        uid = row["link_id"]
        saved = self._held(row)
        saved["last_decision"] = dict(review_id=row["review_id"], message_id=event["message_id"],
                                     actor=actor, reason=reason, at=_now())
        patient = target = None
        if state == "identity_review":
            saved["rejection"] = row["rejection"]
        else:
            if state == "active":
                _check(not self.conflict(row))
                patient = self._index("patient", saved["patient"])
                target = self._index("target", saved["target"])
            else:
                _check(state == "revoked")
                from .ehr_correction_store import close_ended

                close_ended(self, uid, state, int(time.time()))
                self.suppress(uid)
                self.cursor.execute("INSERT INTO ehr_revoked(pair,uid,effective_end) VALUES(%s,%s,%s)",
                                    (self.channel, uid, int(time.time())))
            if saved.pop("delivery_hold", None):
                self.cursor.execute("DELETE FROM ehr_patient_link_hold WHERE link_id=%s", (uid,))
                _check(self.cursor.rowcount == 1)
            if "confirmed" in row:
                saved["confirmed"] = row["confirmed"]
            saved.update(state=state, resolver=None, reason=None, review_id=None)
            saved.pop("rejection", None)
        self.cursor.execute(
            "UPDATE ehr_patient_link SET state=%s,evidence=%s,active_patient=%s,active_target=%s "
            "WHERE pair=%s AND link_id=%s AND state='identity_review'",
            (state, self._seal(saved), patient, target, self.pair, uid))
        _check(self.cursor.rowcount == 1)
        if state != "revoked":
            _check(not self._revoked(uid))

    def _baseline(self, row, applied, validator):
        saved = self._held(row)
        if applied is None:
            return saved["confirmed"]["fields"] if "confirmed" in saved else saved["field_keys"]
        if not saved.get("delivery_hold"):
            _check(applied == saved["version"])
            return saved["field_keys"]
        self.cursor.execute(
            "SELECT message_id,sealed FROM ehr_patient_link_outbox WHERE link_id=%s AND route_key=%s "
            "AND ordinal=%s AND dispatched=1 AND (held_for=%s OR "
            "(held_for IS NULL AND state IN ('sending','work','pending'))) FOR UPDATE",
            (row["link_id"], self.route_key(), applied, row["review_id"]))
        candidates = self.cursor.fetchall()
        _check(len(candidates) == 1)
        key, sealed = candidates[0]
        message = self._decode(sealed)
        _validate(validator, message, UPDATED)
        _check(message["link_id"] == row["link_id"] and message["message_id"] == key
               and message["issuer"] == self.route.practice_issuer and message["subject"] == _subject(row)
               and message["payload"]["demographic_version"] == applied)
        return self._field_keys(message["payload"]["snapshot"])

    def queue_review(self, row, snapshot, version, actor, reason, *, applied=None):
        from .ehr_staff import _SCHEMA

        validator = load_validator(_SCHEMA, DIGEST)
        baseline = self._baseline(row, applied, validator)
        if applied is not None:
            row["confirmed"] = dict(version=applied, fields=baseline)
        self.suppress(row["link_id"])
        fields = self._field_keys(snapshot)
        if version == applied:
            _check(fields == baseline)
            return
        changed = self.changed_fields(baseline, snapshot, validator)
        message = demographic_message(row, snapshot, version, changed, actor,
                                      source="integration" if reason == REPUBLISH else "staff", reason=reason)
        try:
            _validate(validator, message, UPDATED)
        except EhrRefusal:
            # A local address may be valid for the registry but not the chart.
            if reason == REASSERT:
                raise ApiFault(409, "action_held") from None
            raise
        self.enqueue(message, cause=row["review_id"])

    def reopen(self, saved, snapshot, version, actor, reason):
        _check(saved.get("rejection"))
        row = dict(self.references(saved), review_id=saved["review_id"])
        _check(self._held(row).get("rejection") and not self.conflict(row))
        if reason == "staff_correction":
            # A valid local edit must survive an unrepresentable destination.
            # The ordinary publisher withholds it until the next repair.
            from .ehr_staff import _publish
            _publish(self, saved, snapshot, version, actor.roster_id, False)
        else:
            self.queue_review(row, snapshot, version, actor.roster_id, reason)
        self.transition(row, "active", {"message_id": str(uuid4())}, actor.roster_id, reason)


class SiteReviews(PublicationReviews):
    """Use the same validation and receipt protocol with the registry transaction."""

    def receive(self, message, *, access):
        return self.publisher.receive_review(message, access=access)

    def _confirm(self, row, payload):
        from .ehr_staff import current_projection

        applied = self._confirmed_version(row, payload)
        snapshot, version = current_projection(row, self.links.route)
        _check(applied is None or applied <= version)
        self.journal.queue_review(row, snapshot, version, payload["resolved_by"], REPUBLISH, applied=applied)
