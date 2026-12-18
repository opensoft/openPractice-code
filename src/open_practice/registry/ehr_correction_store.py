"""EB-09 work, deadline routing and resolution outbox on the site link journal."""

from contextlib import contextmanager

from .ehr_delivery import _Jobs
from .ehr_link_store import _check
from .ehr_review import CORRECTION, TERMINAL


def _keys(journal, item):
    return (item["work_id"], item["link_id"], item["route_key"],
            journal._index("correction", [item["issuer"], item["request_id"]]),
            item["state"], item["due"], int(bool(item["raised"])), item.get("resolution"), item.get("delivery"))


def _sealed(journal, item):
    return journal._seal({**item, "sealed": item["sealed"].decode("ascii")})


def _work(journal, uid):
    journal.cursor.execute(
        "SELECT work_id,link_id,route_key,request_key,state,due,raised,resolution,delivery,evidence "
        "FROM ehr_patient_correction WHERE work_id=%s AND route_key=%s FOR UPDATE", (uid, journal.route_key()))
    saved = journal.cursor.fetchone()
    if not saved:
        return None
    return _unpack(journal, uid, saved)


def _unpack(journal, uid, saved):
    item = journal._decode(saved[-1])
    _check(isinstance(item, dict) and {"work_id", "request_id", "issuer", "link_id", "route_key", "state",
                                       "due", "raised", "sealed"} <= item.keys())
    _check(_keys(journal, item) == tuple(saved[:-1]) and item["work_id"] == uid
           and item["issuer"] == journal.route.ehr_issuer)
    item["sealed"] = item["sealed"].encode("ascii")
    return item


def _save(journal, item, *, previous="pending", check_at=None):
    journal.cursor.execute(
        "UPDATE ehr_patient_correction SET state=%s,raised=%s,resolution=%s,delivery=%s,evidence=%s,"
        "checked_at=COALESCE(%s,checked_at) "
        "WHERE work_id=%s AND link_id=%s AND route_key=%s AND state=%s",
        (item["state"], int(bool(item["raised"])), item.get("resolution"), item.get("delivery"),
         _sealed(journal, item), check_at, item["work_id"], item["link_id"], journal.route_key(), previous))
    _check(journal.cursor.rowcount == 1)


def close_ended(journal, link_id, reason, now):
    """Same locked transition as the link. No decision travels to a former peer."""
    _check(reason in TERMINAL and journal.locked)
    journal.cursor.execute(
        "SELECT work_id FROM ehr_patient_correction WHERE link_id=%s "
        "AND (state='pending' OR delivery IN ('queued','work')) FOR UPDATE", (link_id,))
    for uid, in journal.cursor.fetchall():
        item = _work(journal, uid)
        _check(item and item["link_id"] == link_id)
        previous = item["state"]
        if previous == "pending":
            item.update(state="closed_unapplied", reason=reason, closed=now)
        else:
            _check(previous in ("applied", "declined") and item["delivery"] in ("queued", "work"))
            item.update(delivery="suppressed", suppressed_at=now, suppression_reason=reason)
        _save(journal, item, previous=previous)


class CorrectionJournal(_Jobs):
    """Use the caller's registry transaction for receipts and decisions."""

    @contextmanager
    def transaction(self):
        if self._cursor is not None:
            _check(self.locked and self._stack is None)
            yield
        else:
            with super().transaction():
                self._lock()
                yield

    def request_by_issuer(self, issuer, request_id):
        self.cursor.execute("SELECT work_id FROM ehr_patient_correction WHERE request_key=%s FOR UPDATE",
                            (self._index("correction", [issuer, request_id]),))
        row = self.cursor.fetchone()
        if row:
            item = self.correction(row[0])
            _check(item and (item["issuer"], item["request_id"]) == (issuer, request_id))
            return item

    def correction(self, work_id):
        return _work(self, work_id)

    def add_correction(self, item):
        item = dict(item, route_key=self.route_key(), state="pending", raised={})
        self.cursor.execute(
            "INSERT INTO ehr_patient_correction(work_id,link_id,route_key,request_key,state,due,raised,resolution,delivery,evidence) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", (*_keys(self, item), _sealed(self, item)))

    def _pending(self, work_id, link_id):
        item = self.correction(work_id)
        _check(item and item["state"] == "pending" and item["link_id"] == link_id)
        return item

    def open_corrections(self, route, patient):
        _check(route == self.route)
        self.cursor.execute(
            "SELECT c.work_id,c.link_id,c.route_key,c.request_key,c.state,c.due,c.raised,c.resolution,c.delivery,c.evidence "
            "FROM ehr_patient_correction c JOIN ehr_patient_link l ON c.link_id=l.link_id "
            "WHERE c.route_key=%s AND l.patient_key=%s AND c.state='pending' ORDER BY c.due,c.work_id",
            (self.route_key(), self._index("patient", patient)))
        links = {}
        for saved in self.cursor.fetchall():
            uid, link = saved[:2]
            if link not in links:
                links[link] = self._read(link)
            row = links[link]
            _check(row and row["patient"] == patient)
            if row["state"] in ("active", "identity_review"):
                item = _unpack(self, uid, saved)
                yield dict(item, last_decision=row.get("last_decision"))

    def candidates(self, cursor, now):
        # A separate withdrawal may have ended a link even after escalation.
        cursor.execute(
            "SELECT c.work_id,c.link_id,c.route_key,c.request_key,c.state,c.due,c.raised,c.resolution,c.delivery,c.evidence "
            "FROM ehr_patient_correction c JOIN ehr_patient_link l ON c.link_id=l.link_id "
            "LEFT JOIN ehr_revoked r ON r.pair=%s AND r.uid=c.link_id "
            "WHERE c.route_key=%s AND ((c.state='pending' AND c.raised=0 AND c.due<=%s) "
            "OR ((c.state='pending' OR c.delivery IN ('queued','work')) "
            "AND (r.uid IS NOT NULL OR l.state IN ('revoked','superseded')))) ORDER BY c.checked_at,c.due,c.work_id LIMIT 100",
            (self.channel, self.route_key(), now))
        return cursor.fetchall()

    def due_corrections(self, route, now):
        _check(route == self.route)
        closed = set()
        for saved in self.candidates(self.cursor, now):
            uid, link = saved[:2]
            if link in closed:
                continue
            row = self.entry(link)
            if row["state"] in TERMINAL:
                close_ended(self, link, row["state"], now)
                closed.add(link)
            else:
                item = _unpack(self, uid, saved)
                _check(item["state"] == "pending")
                _check(row["state"] in ("active", "identity_review") and not item["raised"] and item["due"] <= now)
                yield item

    def defer(self, work_id, now):
        # Rotate ineligible work behind unchecked items without changing
        # receipt time, deadline, or assignments. It remains due on retry.
        self.cursor.execute(
            "UPDATE ehr_patient_correction SET checked_at=%s WHERE work_id=%s AND route_key=%s AND state='pending'",
            (now, work_id, self.route_key()))

    def raise_work(self, work_id, recipient, raised):
        item = self.correction(work_id)
        _check(item and item["state"] == "pending" and recipient in (item["cover"], item["controller"])
               and raised >= item["due"] and recipient not in item["raised"])
        item["raised"][recipient] = raised
        _save(self, item)

    def was_raised(self, work_id, recipient):
        return recipient in self.correction(work_id)["raised"]

    def resolve_correction(self, work_id, message, actor, now, signature, audit):
        """The sealed decision doubles as the immutable resolution outbox entry."""
        item = self._pending(work_id, message["link_id"])
        data = message["payload"]
        _check(self.entry(item["link_id"])["state"] == "active" and message["message_type"] == CORRECTION
               and message["correlation_id"] == item["message_id"] and data["request_id"] == item["request_id"])
        item.update(state=data["outcome"], reason=data.get("decline_reason"), decider=actor, decided=now,
                    resolution=message["message_id"], signature=signature, notice=message,
                    audit=audit.decode("ascii") if audit else None, delivery="queued")
        _save(self, item, check_at=0)
