"""Internal EB-07 worker for a configured practice site. No browser or clinical access."""

from dataclasses import asdict
import json
import time

from cryptography.fernet import InvalidToken

from open_practice.ehr_contract import EhrRefusal, call_peer
from .ehr_link import PatientLinks
from .ehr_link_store import _check
from .ehr_hold_store import ReviewJournal, SiteReviews
from .ehr_publication import Delivery
from .ehr_staff import _SCHEMA, _require_key
from .tokens import RegistryTokens


class _Jobs(ReviewJournal):
    """One guarded transaction per reservation, authorization or receipt."""

    def __init__(self, route, key, owner):
        super().__init__(route, key=key)
        self.owner = owner

    def _lock(self):
        if not self.locked:
            self._guard()
            self.lock_channel()

    def entry(self, link_id):
        self._lock()
        row = self._read(link_id)
        _check(row and row["target"] and row["peer_result"] in ("linked", "identity_review"))
        return {**self.references(row), **row["route"], "state": row["state"], "version": row["version"],
                "review_id": row["review_id"], "reason": row["reason"], "resolver": row["resolver"]}

    def _adopt(self):
        # Only pre-migration catch-up jobs lack a route tag. Authenticate the
        # original site and office before labeling them. Never rewrite the envelope.
        self.cursor.execute(
            "SELECT o.message_id,l.link_id,l.evidence FROM ehr_patient_link_outbox o "
            "JOIN ehr_patient_link l ON l.link_id=o.link_id WHERE l.pair=%s AND o.route_key IS NULL AND o.state='pending'", (self.pair,))
        for mid, uid, sealed in self.cursor.fetchall():
            try:
                row = json.loads(self.cipher.decrypt(sealed.encode("ascii")))
            except (InvalidToken, ValueError):
                # Never label an unreadable legacy row with this office.
                # Isolate it so other authenticated jobs can still drain.
                self.cursor.execute("UPDATE ehr_patient_link_outbox SET state='blocked' WHERE message_id=%s", (mid,))
                continue
            if row["route"] == asdict(self.route):
                self.entry(uid)
                self.cursor.execute("UPDATE ehr_patient_link_outbox SET route_key=%s WHERE message_id=%s",
                                    (self.route_key(), mid))

    def ready(self, route, limit):
        _check(route == self.route)
        self._lock()
        self._adopt()
        self.cursor.execute(
            "SELECT o.message_id FROM ehr_patient_link_outbox o JOIN ehr_patient_link l ON l.link_id=o.link_id "
            "WHERE l.pair=%s AND o.route_key=%s AND l.state='active' "
            "AND (o.state='pending' OR (o.state='sending' AND o.expires<=%s)) "
            "ORDER BY o.ordinal,o.message_id LIMIT %s", (self.pair, self.route_key(), int(time.time()), limit))
        return [row[0] for row in self.cursor.fetchall()]

    def _job(self, key):
        self._lock()
        self.cursor.execute(
            "SELECT link_id,ordinal,sealed,state,attempts,expires,dispatched,held_for FROM ehr_patient_link_outbox "
            "WHERE message_id=%s AND route_key=%s FOR UPDATE", (key, self.route_key()))
        row = self.cursor.fetchone()
        if row:
            return dict(message_id=key, link_id=row[0], version=row[1], sealed=row[2].encode("utf-8"),
                        state=row[3], attempts=row[4], expires=row[5], sent=row[6], held=row[7])

    def available(self, key):
        job = self._job(key)
        if job and (job["state"] == "pending" or (job["state"] == "sending" and job["expires"] <= time.time())):
            return job

    def reserve(self, message, attempt):
        self.cursor.execute(
            "UPDATE ehr_patient_link_outbox SET state='sending',attempts=attempts+1,lease=%s,expires=%s "
            "WHERE message_id=%s AND route_key=%s",
            (attempt, int(time.time()) + 30, message["message_id"], self.route_key()))
        _check(self.cursor.rowcount == 1)

    def owns(self, key, attempt):
        self.cursor.execute(
            "SELECT 1 FROM ehr_patient_link_outbox WHERE message_id=%s AND route_key=%s "
            "AND state='sending' AND lease=%s AND expires>%s", (key, self.route_key(), attempt, int(time.time())))
        return bool(self.cursor.fetchone())

    def record_dispatch(self, message):
        self.cursor.execute("UPDATE ehr_patient_link_outbox SET dispatched=1 WHERE message_id=%s AND route_key=%s",
                            (message["message_id"], self.route_key()))
        _check(self.cursor.rowcount == 1)

    def attempted(self, key):
        job = self._job(key)
        if job and job["sent"]:
            return job

    def dispatched(self, key):
        return self.attempted(key)

    def exhaust(self, key):
        self.cursor.execute(
            "UPDATE ehr_patient_link_outbox SET state='work',lease=NULL,expires=NULL,owner=%s "
            "WHERE message_id=%s AND route_key=%s AND state IN ('pending','sending')",
            (self.owner, key, self.route_key()))
        _check(self.cursor.rowcount == 1)

    def failed(self, key, attempt, limit):
        job = self._job(key)
        _check(job)
        if self.entry(job["link_id"])["state"] == "revoked":
            self.suppress(job["link_id"])
        elif self.owns(key, attempt):
            if job["attempts"] >= limit:
                self.exhaust(key)
            else:
                self.cursor.execute("UPDATE ehr_patient_link_outbox SET state='pending',lease=NULL,expires=NULL "
                                    "WHERE message_id=%s AND lease=%s", (key, attempt))
        return self._job(key)["state"]

    def replay(self, message, digest):
        if message["message_type"] != "demographics.ack":
            return self.review_replay(message, digest)
        self.cursor.execute("SELECT 1 FROM ehr_patient_review_receipt WHERE message_id=%s", (message["message_id"],))
        _check(not self.cursor.fetchone())
        self.cursor.execute("SELECT digest,result FROM ehr_patient_update_receipt WHERE message_id=%s",
                            (message["message_id"],))
        saved = self.cursor.fetchone()
        if saved:
            _check(saved[0] == digest)
            return {"result": saved[1]}

    def remember(self, message, digest, reply):
        if message["message_type"] != "demographics.ack":
            return self.remember_review(message, digest, reply)
        body = message["payload"]
        self.cursor.execute(
            "INSERT INTO ehr_patient_update_receipt(message_id,original,digest,result,reason,review_id) "
            "VALUES(%s,%s,%s,%s,%s,%s)",
            (message["message_id"], body["acked_message_id"], digest, reply["result"],
             body.get("reject_reason") or body.get("review_reason"), body.get("review_id")))

    def acknowledge(self, message):
        body = message["payload"]
        self.cursor.execute(
            "UPDATE ehr_patient_link_outbox SET state='acknowledged',lease=NULL,expires=NULL,owner=NULL "
            "WHERE message_id=%s AND route_key=%s AND state!='suppressed'",
            (body["acked_message_id"], self.route_key()))

    def completed(self, link_id, review_id):
        self.cursor.execute(
            "SELECT 1 FROM ehr_patient_update_receipt r JOIN ehr_patient_link_outbox o ON r.original=o.message_id "
            "WHERE o.link_id=%s AND r.review_id=%s AND o.held_for=r.review_id", (link_id, review_id))
        return bool(self.cursor.fetchone())

    def hold(self, row, message):
        uid = row["link_id"]
        saved = self._read(uid)
        _check(saved["state"] == "active")
        body = message["payload"]
        saved.update(state="identity_review", delivery_hold=True, resolver="ehr", review_id=body["review_id"], reason=body["review_reason"])
        self.cursor.execute("INSERT INTO ehr_patient_link_hold(target_key,link_id) VALUES(%s,%s)",
                            (self._index("target", saved["target"]), uid))
        self.cursor.execute(
            "UPDATE ehr_patient_link SET state='identity_review',active_patient=NULL,active_target=NULL,evidence=%s "
            "WHERE link_id=%s AND pair=%s AND state='active'", (self._seal(saved), uid, self.pair))
        _check(self.cursor.rowcount == 1)

    def mark_held(self, key, review_id):
        self.cursor.execute("UPDATE ehr_patient_link_outbox SET held_for=%s WHERE message_id=%s AND route_key=%s",
                            (review_id, key, self.route_key()))


class _Channel(PatientLinks):
    def _admit(self, patient_id):
        # The authenticated access was checked immediately before the receipt
        # transaction. Recheck only the local binding while holding SQL locks.
        self.journal._config()


class SiteDelivery(Delivery):
    """Use a fresh instance per background pass. The trusted host supplies the peer and retry policy."""

    def __init__(self, *, route, peer, key, owner_roster, max_attempts):
        _require_key(key)
        journal = _Jobs(route, key, owner_roster)
        links = _Channel(route, session=None, patient=None, peer=peer, journal=journal,
                         tokens=RegistryTokens(key), schema_path=_SCHEMA)
        super().__init__(links, max_attempts=max_attempts, owner_roster=owner_roster)
        self.cipher = journal.cipher
        self.reviews = SiteReviews(self)

    @property
    def resolutions(self):
        """Run the decision queue separately from demographic updates."""
        from .ehr_resolution_delivery import ResolutionDelivery

        return ResolutionDelivery(self)

    def receive_review(self, message, *, access):
        """An integration-only operation. No browser-supplied sender or patient record."""
        from .ehr_review import HOLD_REJECTED, RESOLVED
        from .ehr_staff import review_transaction

        validator = self.links._admit_channel(access)
        _check(isinstance(message, dict) and message.get("message_type") in (RESOLVED, HOLD_REJECTED))
        _check(validator.is_valid(message) and call_peer(self.links.peer.access, access.subject) == access)
        with review_transaction(self.store, access.subject) as binding:
            self.store.cursor.execute("SELECT 1 FROM ehr_registry_link_index WHERE link_id=%s AND patient_key=%s FOR UPDATE",
                                      (message["link_id"], binding))
            _check(self.store.cursor.fetchone())
            return self.reviews._receive_locked(message, access)

    def acknowledge(self, message, *, access):
        self.links._admit_channel(access)
        _check(call_peer(self.links.peer.access, access.subject) == access)
        return super().acknowledge(message, access=access)
