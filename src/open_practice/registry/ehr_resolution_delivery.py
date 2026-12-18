"""Deliver the registry's sealed EB-09 decisions through the patient-link integration."""

from time import time
from uuid import uuid4

from open_practice.ehr_contract import EhrRefusal, call_peer

from .ehr_correction_store import CorrectionJournal, _save, _unpack, close_ended
from .ehr_delivery import _Channel
from .ehr_link_store import _check
from .ehr_review import CORRECTION, TERMINAL, LinkReviews
from .ehr_staff import _require_key


_READY = (
    "SELECT c.resolution FROM ehr_patient_correction c JOIN ehr_patient_link l ON l.link_id=c.link_id "
    "WHERE c.route_key=%s AND c.delivery='queued' AND c.checked_at<=%s AND l.state='active' "
    "ORDER BY c.checked_at,c.due,c.work_id LIMIT %s"
)


def _contact(method, *args):
    try:
        return call_peer(method, *args)
    except (OSError, EhrRefusal):
        raise
    except Exception:
        # An unexpected adapter failure must leave the lease recoverable
        # without propagating the remote exception text or its context.
        pass
    raise RuntimeError("Correction exchange interrupted.")


class _NoticeChannel(_Channel):
    def bind(self, access):
        self.validator = self._admit_channel(access)
        self.subject = access.subject

    def _admit(self, patient_id):
        super()._admit(patient_id)
        _check(self.subject == patient_id)
        return self.validator


class _Notices(CorrectionJournal):
    """One attempt per instance. Acquire SQL locks only within short local transactions."""

    def __init__(self, host):
        key = host.links.tokens.secret
        self._site_key = key
        self._require_ready()
        super().__init__(host.links.route, key, host.owner)
        self.limit = host.max_attempts
        self.ticket = str(uuid4())
        self._dispatch = None

    def _require_ready(self):
        from .recovery import require_serving

        require_serving()
        _require_key(self._site_key)

    def _lock(self):
        if not self.locked:
            self._require_ready()
        super()._lock()

    def queued(self, limit):
        with self.transaction():
            self.cursor.execute(_READY, (self.route_key(), int(time()), limit))
            return [row[0] for row in self.cursor.fetchall()]

    def defer_unreadable(self, mid):
        # Never try to re-seal corrupt records. Defer only the advisory
        # queue index so another decision can progress while this one is repaired.
        with self.transaction():
            now = int(time())
            self.cursor.execute(
                "UPDATE ehr_patient_correction SET checked_at=%s WHERE resolution=%s AND route_key=%s "
                "AND delivery='queued' AND checked_at<=%s", (now + 30, mid, self.route_key(), now))

    def follow_up(self):
        # Integration-only routing references, without patient or proposal content.
        with self.transaction():
            self.cursor.execute(
                "SELECT c.work_id,c.link_id,c.route_key,c.request_key,c.state,c.due,c.raised,c.resolution,c.delivery,c.evidence "
                "FROM ehr_patient_correction c JOIN ehr_patient_link l ON l.link_id=c.link_id "
                "LEFT JOIN ehr_revoked r ON r.pair=%s AND r.uid=c.link_id "
                "WHERE c.route_key=%s AND c.delivery='work' AND l.state='active' AND r.uid IS NULL "
                "ORDER BY c.due,c.work_id", (self.channel, self.route_key()))
            items = [_unpack(self, row[0], row) for row in self.cursor.fetchall()]
            return [{"message_id": item["resolution"], "owner": item["delivery_owner"]} for item in items]

    def _find(self, mid):
        self.cursor.execute(
            "SELECT work_id,link_id,route_key,request_key,state,due,raised,resolution,delivery,evidence "
            "FROM ehr_patient_correction WHERE resolution=%s AND route_key=%s FOR UPDATE", (mid, self.route_key()))
        saved = self.cursor.fetchone()
        if not saved:
            return None
        item = _unpack(self, saved[0], saved)
        notice = item["notice"]
        _check(item["resolution"] == notice["message_id"] == mid and notice["message_type"] == CORRECTION
               and item["link_id"] == notice["link_id"] and item["message_id"] == notice["correlation_id"]
               and item["state"] == notice["payload"]["outcome"] and item["state"] in ("applied", "declined")
               and item["request_id"] == notice["payload"]["request_id"])
        return item

    def _active(self, item):
        row = self.entry(item["link_id"])
        if row["state"] in TERMINAL:
            close_ended(self, row["link_id"], row["state"], int(time()))
        elif row["state"] == "active":
            return row["patient"]

    def _release(self, item, status):
        item.update(delivery=status, lease=None, expires=0)
        if status == "work":
            item["delivery_owner"] = self.owner
        _save(self, item, previous=item["state"], check_at=int(time()))
        return status

    def claim(self, mid):
        with self.transaction():
            item = self._find(mid)
            if not item or item["delivery"] != "queued":
                return None
            patient = self._active(item)
            if not patient or item.get("expires", 0) > time():
                return None
            if item.get("attempts", 0) >= self.limit:
                self._release(item, "work")
                return None
            item.update(lease=self.ticket, expires=int(time()) + 30, attempts=item.get("attempts", 0) + 1)
            _save(self, item, previous=item["state"], check_at=item["expires"])
            return patient

    def pending(self, mid):
        item = self._find(mid)
        if item and item.get("lease") == self.ticket and item["expires"] > time() and item["delivery"] == "queued":
            self._dispatch = item
            return item["notice"]

    def signed_resolution(self, message, signature):
        return self._dispatch["notice"] == message and self._dispatch["signature"] == signature

    def dispatched_notice(self, mid):
        item = self._dispatch
        _check(item["resolution"] == mid and item["lease"] == self.ticket and item["expires"] > time())
        item["dispatched"] = True
        _save(self, item, previous=item["state"])

    def release(self, mid, *, unsent=False, invalid=False):
        with self.transaction():
            item = self._find(mid)
            if item["delivery"] != "queued" or item.get("lease") != self.ticket:
                return item["delivery"]
            if not self._active(item):
                item = self._find(mid)
                if item["delivery"] != "queued":
                    return item["delivery"]
                if unsent:
                    # Negotiation overlapped a new identity hold. No send
                    # was possible and confirmation should resume this work.
                    item["attempts"] -= 1
            exhausted = invalid or item["attempts"] >= self.limit
            return self._release(item, "work" if exhausted else "queued")

    def sent(self, mid):
        item = self._find(mid)
        if (item and item.get("dispatched") and item["delivery"] in ("queued", "work")
                and self.entry(item["link_id"])["state"] not in TERMINAL):
            return item["notice"]

    def finish(self, mid, result):
        if result == "suppressed":
            self._active(self._dispatch)
        else:
            _check(result in ("received", "rejected"))
            self._release(self._find(mid), result)

    def remember(self, message, digest, reply):
        # Review receipts are indexed by the incoming envelope. Keep the full
        # acknowledgment (including a coded rejection) sealed alongside its digest.
        self.remember_review(message, digest, dict(reply, correlation_id=message["message_id"]))


class ResolutionDelivery:
    """Companion of SiteDelivery. The host supplies the admitted transport and retry policy."""

    def __init__(self, host):
        self.host = host

    def _reviews(self):
        links = self.host.links
        return LinkReviews(_NoticeChannel(links.route, session=None, patient=None, peer=links.peer,
                                    journal=_Notices(self.host), tokens=links.tokens, schema_path=links.schema_path))

    def drain(self, *, limit):
        if type(limit) is not int or limit < 1:
            raise ValueError("A positive batch size is required.")
        store = _Notices(self.host)
        results = []
        for mid in store.queued(limit):
            try:
                results.append(self.deliver(mid))
            except EhrRefusal:
                store.defer_unreadable(mid)
                results.append("blocked")
        return results

    def follow_up(self):
        return _Notices(self.host).follow_up()

    def deliver(self, message_id):
        reviews = self._reviews()
        store = reviews.journal
        patient = store.claim(message_id)
        if not patient:
            return "skipped"
        peer = reviews.links.peer
        try:
            access = _contact(peer.access, patient)
            reviews.links.bind(access)
            _check(access.subject == patient)
        except (OSError, EhrRefusal):
            return store.release(message_id, unsent=True)
        # Re-read the link and signed notice after negotiation. A crash after
        # dispatch leaves an expiring lease and preserves the original envelope.
        try:
            notice = reviews.outgoing(message_id)
        except EhrRefusal:
            return store.release(message_id, unsent=True, invalid=True)
        if notice is None:
            state = store.release(message_id, unsent=True)
            return "work" if state == "work" else "skipped"
        try:
            reply = _contact(peer.accept, notice)
            _check(isinstance(reply, dict) and reply.get("correlation_id") == message_id)
            return self.acknowledge(reply, access=access)
        except (OSError, EhrRefusal):
            return store.release(message_id)

    def acknowledge(self, message, *, access):
        """Accept an inline response or a delayed authenticated integration receipt."""
        reviews = self._reviews()
        reviews.links.bind(access)
        _check(_contact(reviews.links.peer.access, access.subject) == access)
        reviews.acknowledge(message, access=access)
        return message["payload"]["result"]
