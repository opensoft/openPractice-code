"""Frappe MariaDB journal for initial link decisions. No endpoint or billing grant.

Use one instance per operation and a stable, private site key. The authenticated
peer and registry session remain the responsibility of PatientLinks. Commit the
approval before dispatch, independently of both the caller and the later result.
"""

import base64
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
from uuid import UUID, uuid4

from cryptography.fernet import Fernet, InvalidToken

from open_practice.ehr_admission import pair_id
from open_practice.ehr_contract import EhrRefusal
from open_practice.ehr_transport import config
from .ehr_link import DIGEST
from .tokens import canonical_json


def _check(condition):
    if not condition:
        raise EhrRefusal("version_content_conflict")


def _now():
    return datetime.now(timezone.utc).isoformat()


class SiteLinkJournal:
    """Keep decisions snapshot-free. Encrypt queued updates separately."""

    def __init__(self, route, *, key):
        self.route = route
        cfg = self._config()
        _check(isinstance(key, bytes) and len(key) == 32 and key not in (
            bytes.fromhex(cfg["link_key"]), bytes.fromhex(cfg["transport_key"]),
        ))
        self.channel = pair_id(cfg)
        self.site = cfg["local_site"]
        # The guard is stable across key and office changes. A new key must
        # never make a pending approval invisible or allow a duplicate link.
        self.pair = sha256(canonical_json([route.practice_issuer, route.ehr_issuer])).hexdigest()
        self.index_key = hmac.digest(key, b"patient-link-index", "sha256")
        self.cipher = Fernet(base64.urlsafe_b64encode(hmac.digest(key, b"patient-link-record", "sha256")))
        self._stack = self._connection = self._cursor = None
        self.locked = False

    def _config(self):
        cfg = config("practice")
        _check(cfg["practice"] == self.route.practice_issuer and cfg["chart"] == self.route.ehr_issuer
               and cfg.get("patient_link_pin") == DIGEST)
        return cfg

    def _index(self, kind, value):
        return hmac.digest(self.index_key, canonical_json([self.pair, kind, value]), "sha256").hex()

    @contextmanager
    def transaction(self):
        _check(self._stack is None)
        with ExitStack() as self._stack:
            try:
                yield
                if self._connection is not None:
                    self._connection.commit()
            finally:
                # DB-API close rolls back any unfinished transaction.
                self._stack = self._connection = self._cursor = None
                self.locked = False

    @property
    def cursor(self):
        # Do not occupy an extra DB session during remote comparison.
        if self._cursor is None and self._stack is not None:
            import frappe

            cfg = self._config()
            _check(cfg["local_site"] == self.site and pair_id(cfg) == self.channel)
            self._connection = self._stack.enter_context(closing(frappe.db.get_connection()))
            self._cursor = self._stack.enter_context(closing(self._connection.cursor()))
            self._cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            self._cursor.execute("START TRANSACTION")
        return self._cursor

    @contextmanager
    def enlisted(self, cursor):
        """Borrow the caller's transaction. Never commit, roll back or close it here."""
        _check(self._stack is None and self._cursor is None and cursor is not None)
        self._cursor = cursor
        try:
            self._guard()
            self.lock_channel()
            yield
        finally:
            self._cursor = None
            self.locked = False

    def lock_channel(self):
        self.cursor.execute("SELECT pair FROM ehr_control WHERE pair=%s FOR UPDATE", (self.channel,))
        self.cursor.fetchone()

    def _guard(self):
        # Acquire the pair lock only after the remote comparison, never across
        # delivery. This also serializes two patients claiming the same target.
        if self.locked:
            return
        tag = self._index("key", [self.channel, self.site])
        self.cursor.execute(
            "INSERT INTO ehr_patient_link_guard(pair,key_tag) VALUES(%s,'') ON DUPLICATE KEY UPDATE pair=pair",
            (self.pair,),
        )
        self.cursor.execute("SELECT key_tag FROM ehr_patient_link_guard WHERE pair=%s FOR UPDATE", (self.pair,))
        stored = self.cursor.fetchone()[0]
        if not stored:
            self._require_empty()
            self.cursor.execute("UPDATE ehr_patient_link_guard SET key_tag=%s WHERE pair=%s", (tag, self.pair))
        else:
            _check(stored == tag)
        self.locked = True

    def _require_empty(self):
        self.cursor.execute("SELECT 1 FROM ehr_patient_link WHERE pair=%s LIMIT 1", (self.pair,))
        _check(not self.cursor.fetchone())

    def _seal(self, row):
        return self.cipher.encrypt(canonical_json(row)).decode("ascii")

    def _decode(self, sealed):
        try:
            return json.loads(self.cipher.decrypt(sealed.encode("ascii")))
        except (ValueError, InvalidToken, UnicodeError):
            raise EhrRefusal() from None

    def _read(self, link_id):
        self.cursor.execute(
            "SELECT request_id,state,evidence,patient_key,result_key,active_patient,active_target "
            "FROM ehr_patient_link WHERE pair=%s AND link_id=%s FOR UPDATE",
            (self.pair, link_id),
        )
        saved = self.cursor.fetchone()
        if not saved:
            return None
        request_id, state, sealed, patient_key, result_key, active_patient, active_target = saved
        row = self._decode(sealed)
        _check(row["channel"] == self.channel and row["site"] == self.site)
        _check(row["route"] == asdict(self.route) and row["link_id"] == link_id
               and row["message_id"] == request_id and row["state"] == state
               and patient_key == self._index("patient", row["patient"]))
        expected = self._index("reply", str(UUID(row["result_id"]))) if "result_id" in row else None
        _check(result_key == expected)
        if self._revoked(link_id):
            row["state"] = "revoked"
        elif state == "active":
            _check(active_patient == patient_key and active_target == self._index("target", row["target"]))
        else:
            _check(active_patient is None and active_target is None)
        return row

    def check_key(self):
        """Fail closed before querying indexes derived from the site's private key."""
        self.cursor.execute("SELECT key_tag FROM ehr_patient_link_guard WHERE pair=%s", (self.pair,))
        guard = self.cursor.fetchone()
        if guard:
            _check(guard[0] == self._index("key", [self.channel, self.site]))
        else:
            self._require_empty()

    def latest_attempt(self, route, patient_id):
        _check(self.route == route)
        if self.cursor is None:
            with self.transaction():
                self.check_key()
                return self._latest(patient_id)
        self._guard()
        return self._latest(patient_id)

    def _latest_row(self, patient_id):
        self.cursor.execute(
            "SELECT link_id FROM ehr_patient_link WHERE pair=%s AND patient_key=%s ORDER BY seq DESC LIMIT 1",
            (self.pair, self._index("patient", patient_id)),
        )
        match = self.cursor.fetchone()
        if not match:
            return None
        row = self.entry(match[0])
        _check(row and row["patient"] == patient_id)
        return row

    def _latest(self, patient_id):
        row = self._latest_row(patient_id)
        if row is None:
            return None
        return {**{k: row[k] for k in ("link_id", "message_id", "issued_at", "binding")},
                "pending": row["state"] == "pending",
                "held": row["state"] in ("comparison_required", "identity_review")}

    def approve(self, sent, actor, digest, ehr_issuer, binding):
        _check(self.locked)
        _check(actor.practice_id == self.route.practice_id and actor.office_id == self.route.office_id
               and ehr_issuer == self.route.ehr_issuer and sent["issuer"] == self.route.practice_issuer)
        self._require_reservations()
        patient = sent["subject"]["openpractice_patient"]["value"]
        row = dict(route=asdict(self.route), patient=patient, link_id=sent["link_id"],
                   channel=self.channel, site=self.site,
                   message_id=sent["message_id"], issued_at=sent["issued_at"], binding=binding,
                   comparison=digest, actor=actor.roster_id, confirmed_at=_now(), state="pending",
                   field_keys=self._field_keys(sent["payload"]["snapshot"]),
                   subject=sent["subject"], signer=self._index("signer", asdict(actor)),
                   mode=sent["payload"]["mode"], version=sent["payload"]["demographic_version"])
        self.cursor.execute(
            "INSERT INTO ehr_patient_link(pair,patient_key,link_id,request_id,state,evidence) "
            "VALUES(%s,%s,%s,%s,'pending',%s)",
            (self.pair, self._index("patient", patient), row["link_id"], row["message_id"], self._seal(row)),
        )

    def entry(self, link_id):
        """Internal readback. Tenant and office scope are authenticated inside the seal."""
        if self.cursor is None:
            with self.transaction():
                return self.entry(link_id)
        return self._read(link_id)

    def _revoked(self, link_id):
        self.cursor.execute("SELECT 1 FROM ehr_revoked WHERE pair=%s AND uid=%s FOR UPDATE", (self.channel, link_id))
        return bool(self.cursor.fetchone())

    def receipt(self, link_id, *, reply=None):
        if self.cursor is not None:
            # Serialize matching retries before deciding a receipt is absent.
            self._guard()
        row = self.entry(link_id)
        if row and row["state"] not in ("pending", "revision_rejected"):
            if reply is not None and row["state"] != "revoked":
                _check(row.get("reply_digest") == self._index("result", reply))
            return {"link_id": link_id, "status": row["state"]}
        return None

    def _finish(self, row, result_key=None, target_key=None):
        active = row["state"] == "active"
        row["decided_at"] = _now()
        self.cursor.execute(
            "UPDATE ehr_patient_link SET state=%s,evidence=%s,result_key=%s,active_patient=%s,active_target=%s "
            "WHERE pair=%s AND link_id=%s AND state='pending'",
            (row["state"], self._seal(row), result_key, self._index("patient", row["patient"]) if active else None,
             target_key if active else None, self.pair, row["link_id"]),
        )
        _check(self.cursor.rowcount == 1)

    def reject_revision(self, link_id):
        self._guard()
        row = self._read(link_id)
        _check(row and row["state"] == "pending")
        row["state"] = "revision_rejected"
        self._finish(row)

    def _require_reservations(self):
        # A partial restore must not silently turn an outstanding hold into
        # permission to claim a chart. Released reservations may be absent.
        self.cursor.execute(
            "SELECT l.link_id,l.state,l.evidence FROM ehr_patient_link l "
            "LEFT JOIN ehr_patient_link_hold h ON h.link_id=l.link_id "
            "LEFT JOIN ehr_revoked r ON r.pair=%s AND r.uid=l.link_id "
            "WHERE l.pair=%s AND h.link_id IS NULL AND r.uid IS NULL "
            "AND l.state IN ('comparison_required','identity_review')",
            (self.channel, self.pair),
        )
        for uid, state, sealed in self.cursor.fetchall():
            _check(state != "comparison_required")
            row = self._decode(sealed)
            _check(row["link_id"] == uid and row["state"] == state)
            # A date-of-birth hold was raised on an already linked patient.
            # Its reservation survives independent queue or receipt retention.
            _check(not row.get("delivery_hold"))

    def _held_target(self, target_key):
        # The peer may already have an active link while a fresh comparison
        # is required here. Reserve the chart without granting active access.
        self._require_reservations()
        self.cursor.execute("SELECT link_id FROM ehr_patient_link_hold WHERE target_key=%s", (target_key,))
        held = self.cursor.fetchone()
        if not held:
            return False
        if not self._revoked(held[0]):
            return True
        self.cursor.execute("DELETE FROM ehr_patient_link_hold WHERE target_key=%s AND link_id=%s", (target_key, held[0]))
        return False

    def _active_conflicts(self, patient_key, target_key):
        self.cursor.execute(
            "SELECT link_id,active_target FROM ehr_patient_link WHERE pair=%s "
            "AND (active_target=%s OR active_patient=%s)",
            (self.pair, target_key, patient_key),
        )
        rows = self.cursor.fetchall()
        active = set()
        for uid, target in rows:
            if self._revoked(uid):
                # Keep the original decision, releasing only its unique slots.
                self.cursor.execute(
                    "UPDATE ehr_patient_link SET active_patient=NULL,active_target=NULL WHERE pair=%s AND link_id=%s",
                    (self.pair, uid),
                )
            else:
                active.add(target)
        return active

    def _conflicts(self, patient_key, target_key):
        active = self._active_conflicts(patient_key, target_key)
        if self._held_target(target_key):
            active.add(target_key)
        return active

    def recovery_reference(self, patient_id, actor, *, include_rejection=False):
        """Recover only a signed decision in the current pair, office and patient."""
        self._guard()
        row = self._latest_row(patient_id)
        _check(row is not None)
        _check(row.get("signer") == self._index("signer", asdict(actor))
               and row["actor"] == actor.roster_id)
        _check(include_rejection or row["state"] != "revision_rejected")
        # Older approvals did not preserve the original comparison target.
        # Never substitute a caller-supplied or currently displayed chart.
        _check("subject" in row and (row["mode"] != "link_existing" or "ehr_patient" in row["subject"]))
        return row

    def current_approval(self, approval, actor, *, include_rejection=False):
        current = self.recovery_reference(approval["patient"], actor, include_rejection=include_rejection)
        _check(current["link_id"] == approval["link_id"] and current["binding"] == approval["binding"])
        return current

    def recover_rejection(self, approval, actor):
        """A late proof cannot retire another request or replace a receipt."""
        current = self.current_approval(approval, actor, include_rejection=True)
        _check(current["mode"] == "link_existing" and current["message_id"] == approval["message_id"])
        if current["state"] == "revoked":
            return self.receipt(current["link_id"])
        if current["state"] == "pending":
            self.reject_revision(current["link_id"])
        else:
            _check(current["state"] == "revision_rejected")
        return {"status": "revision_rejected"}

    def reconcile(self, approval, actor, reply, state, comparison):
        current = self.current_approval(approval, actor)
        if current["state"] != "pending":
            return self.receipt(current["link_id"], reply=reply)
        _check(approval["state"] == "pending")
        if reply is None:
            return {"link_id": current["link_id"], "status": "pending"}
        return self.record(current, reply, state, recovered=True, comparison=comparison)

    def record(self, sent, reply, state, *, recovered=False, comparison=None):
        _check(self.locked)
        row = self.entry(sent["link_id"])
        _check(row and row["state"] == "pending" and row["message_id"] == sent["message_id"])
        result_key = self._index("reply", str(UUID(reply["message_id"])))
        self.cursor.execute("SELECT 1 FROM ehr_patient_link WHERE result_key=%s", (result_key,))
        _check(not self.cursor.fetchone())
        target = reply["subject"].get("ehr_patient")
        payload = reply["payload"]
        row.update(state=state, result_id=reply["message_id"], target=target,
                   reply_digest=self._index("result", reply), peer_result=payload["result"], recovered=recovered,
                   resolver="ehr" if state == "identity_review" else None, review_id=payload.get("review_id"),
                   reason=payload.get("review_reason") or payload.get("refuse_reason"))
        target_key = self._index("target", target)
        if state == "active":
            patient_key = self._index("patient", row["patient"])
            conflicts = self._conflicts(patient_key, target_key)
            if conflicts:
                duplicate = target_key in conflicts
                row.update(state="identity_review", resolver="openpractice", review_id=str(uuid4()),
                           reason="second_active_link_same_issuer" if duplicate else "issuer_value_active_elsewhere")
            elif recovered and comparison != row["comparison"]:
                self.cursor.execute(
                    "INSERT INTO ehr_patient_link_hold(target_key,link_id) VALUES(%s,%s)", (target_key, row["link_id"]),
                )
                row.update(state="comparison_required", reason="comparison_changed")
        self._finish(row, result_key, target_key)
        return self.receipt(row["link_id"])

    def _field_keys(self, snapshot):
        return {self._index("field-name", name): self._index("original-field", [name, value])
                for name, value in snapshot.items()}

    def recheck_reference(self, patient_id, actor, ticket, *, original=None):
        """Only the original signer's recovered success can be re-compared."""
        row = self.recovery_reference(patient_id, actor)
        _check(row.get("recovered") and row.get("peer_result") == "linked" and row.get("target"))
        for proof in (ticket, original):
            if proof is not None:
                _check(all(proof[k] == row[k] for k in ("link_id", "binding", "reply_digest")))
        if row["state"] == "active" and ticket and row.get("recheck", {}).get("decision_id") == ticket["decision_id"]:
            return row
        _check(row["state"] == "comparison_required" and row["reason"] == "comparison_changed")
        key = self._index("target", row["target"])
        self.cursor.execute("SELECT link_id FROM ehr_patient_link_hold WHERE target_key=%s", (key,))
        held = self.cursor.fetchone()
        _check(held and held[0] == row["link_id"])
        return row

    def _queue_republication(self, row, actor, version, snapshot, validator):
        from .ehr_link import _validate
        from .ehr_publication import UPDATED, demographic_message
        from .ehr_resumption import REPUBLISH

        previous = row.get("field_keys")
        _check(previous and version >= row["version"])
        changed = self.changed_fields(previous, snapshot, validator)
        if version == row["version"]:
            _check(not changed)
            return None
        message = demographic_message(self.references(row), snapshot, version, changed, actor.roster_id, reason=REPUBLISH)
        _validate(validator, message, UPDATED)
        self.enqueue(message)
        return message["message_id"]

    def changed_fields(self, previous, snapshot, validator):
        fields = self._field_keys(snapshot)
        names = {self._index("field-name", field): field
                 for field in validator.schema["$defs"]["demographicField"]["enum"]}
        keys = fields.keys() | previous.keys()
        _check(keys <= names.keys())
        return sorted(names[k] for k in keys if fields.get(k) != previous.get(k))

    def previous_fields(self, row):
        """Last publishable version before a local privacy block, or the original comparison."""
        from .ehr_review import _subject

        self.cursor.execute(
            "SELECT message_id,ordinal,sealed FROM ehr_patient_link_outbox WHERE link_id=%s "
            "AND sealed<>'' AND held_for IS NULL AND state NOT IN ('withheld','suppressed') "
            "ORDER BY ordinal DESC LIMIT 1 FOR UPDATE",
            (row["link_id"],))
        prior = self.cursor.fetchone()
        confirmed = row.get("confirmed")
        if confirmed and (not prior or confirmed["version"] >= prior[1]):
            return confirmed["fields"]
        if not prior:
            _check(row.get("field_keys"))
            return row["field_keys"]
        sent = self._decode(prior[2])
        _check(sent["message_id"] == prior[0] and sent["link_id"] == row["link_id"]
               and sent["payload"]["demographic_version"] == prior[1]
               and sent["subject"] == _subject(self.references(row)))
        return self._field_keys(sent["payload"]["snapshot"])

    @staticmethod
    def references(row):
        patient = row["subject"]["openpractice_patient"]
        target = row["target"]
        return dict(link_id=row["link_id"], practice_issuer=patient["issuer"], practice_namespace=patient["namespace"],
                    patient=patient["value"], ehr_issuer=target["issuer"], ehr_namespace=target["namespace"],
                    target=target["value"])

    def route_key(self):
        return self._index("route", asdict(self.route))

    def enqueue(self, message, *, cause=""):
        self.cursor.execute(
            "INSERT INTO ehr_patient_link_outbox(message_id,link_id,ordinal,sealed,route_key,cause) "
            "VALUES(%s,%s,%s,%s,%s,%s)",
            (message["message_id"], message["link_id"], message["payload"]["demographic_version"],
             self._seal(message), self.route_key(), cause),
        )

    def confirm_recovered(self, row, ticket, actor, version, snapshot, validator):
        # The registry snapshot and grants stay locked until the pair commits.
        _check(self.locked)
        uid = row["link_id"]
        # Share the lock used by ehr_links.revoke and receive whenever the
        # channel is provisioned. The isolated registry may be unbound.
        self.lock_channel()
        _check(row["state"] == "comparison_required" and not self._revoked(uid))
        patient = self._index("patient", row["patient"])
        target = self._index("target", row["target"])
        _check(not self._active_conflicts(patient, target))
        update = self._queue_republication(row, actor, version, snapshot, validator)
        row.update(state="active", recheck=dict(
            decision_id=ticket["decision_id"], actor=actor.roster_id, confirmed_at=_now(),
            comparison=ticket["fingerprint"], version=version, update_id=update,
        ))
        self.cursor.execute(
            "UPDATE ehr_patient_link SET state='active',evidence=%s,active_patient=%s,active_target=%s "
            "WHERE pair=%s AND link_id=%s AND state='comparison_required'",
            (self._seal(row), patient, target, self.pair, uid),
        )
        _check(self.cursor.rowcount == 1)
        self.cursor.execute("DELETE FROM ehr_patient_link_hold WHERE target_key=%s AND link_id=%s", (target, uid))
        _check(self.cursor.rowcount == 1 and not self._revoked(uid))
        receipt = self.receipt(uid)
        _check(receipt and receipt["status"] == "active")
        return receipt
