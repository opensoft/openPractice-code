"""Local synthetic patient owner contracts. Never registered as production routes."""

from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from secrets import token_urlsafe
from uuid import UUID, uuid4

from .calendar import render_appointment_calendar


SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE practices(id TEXT PRIMARY KEY, enabled INTEGER, account TEXT UNIQUE);
CREATE TABLE people(id TEXT PRIMARY KEY, practice TEXT, office TEXT, display TEXT,
 active INTEGER, email TEXT, sms TEXT, email_revision INTEGER, sms_revision INTEGER);
CREATE TABLE grants(actor TEXT, practice TEXT, office TEXT, capability TEXT,
 PRIMARY KEY(actor,practice,office,capability));
CREATE TABLE invites(id TEXT PRIMARY KEY, patient TEXT, actor TEXT, destination TEXT,
 version INTEGER, expires INTEGER, state TEXT, secret TEXT UNIQUE, assisted INTEGER);
CREATE INDEX invites_patient ON invites(patient);
CREATE TABLE pending(ticket TEXT PRIMARY KEY, invite TEXT, subject TEXT, expires INTEGER);
CREATE TABLE access(subject TEXT PRIMARY KEY, patient TEXT UNIQUE, epoch TEXT UNIQUE);
CREATE TABLE clinicians(practice TEXT, clinician TEXT, enabled INTEGER, human INTEGER, designated INTEGER,
 PRIMARY KEY(practice,clinician));
CREATE TABLE slots(id TEXT PRIMARY KEY, practice TEXT, office TEXT, clinician TEXT,
 location TEXT, starts INTEGER, ends INTEGER, zone TEXT, enabled INTEGER, review INTEGER,
 cutoff INTEGER, instructions TEXT, revision INTEGER NOT NULL);
CREATE TABLE visits(id TEXT PRIMARY KEY, patient TEXT, slot TEXT, state TEXT,
 version INTEGER NOT NULL, uid TEXT UNIQUE, eligible INTEGER);
CREATE TABLE commands(patient TEXT, nonce TEXT, action TEXT, outcome TEXT, visit TEXT,
 PRIMARY KEY(patient,nonce));
CREATE TABLE history(visit TEXT, prior_slot TEXT, next_slot TEXT, at INTEGER);
CREATE TABLE cancellations(visit TEXT PRIMARY KEY, actor TEXT, at INTEGER, reason TEXT, disposition TEXT);
CREATE TABLE money(id TEXT PRIMARY KEY, patient TEXT,
 amount INTEGER CHECK(amount IS NULL OR typeof(amount)='integer'), explanation TEXT,
 version INTEGER NOT NULL, readable INTEGER, eligible INTEGER, guest INTEGER);
CREATE TABLE documents(id TEXT PRIMARY KEY, bill TEXT, version INTEGER,
 kind TEXT, body TEXT, issued INTEGER, current INTEGER, single_patient INTEGER);
CREATE TABLE checkout(id TEXT PRIMARY KEY, bill TEXT, version INTEGER, amount INTEGER,
 account TEXT, held_event TEXT UNIQUE, held_at INTEGER, UNIQUE(bill,version));
CREATE TABLE paid(checkout TEXT PRIMARY KEY, event TEXT UNIQUE, receipt TEXT UNIQUE, at INTEGER);
CREATE TABLE links(secret TEXT PRIMARY KEY, id TEXT UNIQUE, patient TEXT, purpose TEXT,
 target TEXT, version TEXT, destination TEXT, expires INTEGER, revoked INTEGER);
CREATE TABLE acknowledgments(visit TEXT, version TEXT, actor TEXT, at INTEGER, PRIMARY KEY(visit,version));
CREATE TABLE audit(at INTEGER, actor TEXT, patient TEXT, action TEXT, outcome TEXT);
CREATE TRIGGER audit_stopped AFTER UPDATE OF state ON invites
WHEN NEW.state='stopped' AND OLD.state!='stopped'
BEGIN
 INSERT INTO audit VALUES(portal_now(),NEW.actor,NEW.patient,
 CASE NEW.assisted WHEN 1 THEN 'assisted' ELSE 'email' END,'stopped');
END;
CREATE TRIGGER revision_floor BEFORE UPDATE OF version ON money WHEN NEW.version<OLD.version
BEGIN SELECT RAISE(ABORT,'Stale financial version'); END;
CREATE TRIGGER revise_money AFTER UPDATE OF patient,readable,eligible,guest,explanation,amount ON money
WHEN NEW.version=OLD.version AND (
 OLD.patient IS NOT NEW.patient OR OLD.readable IS NOT NEW.readable
 OR OLD.eligible IS NOT NEW.eligible OR OLD.guest IS NOT NEW.guest
 OR OLD.explanation IS NOT NEW.explanation OR (OLD.amount IS NOT NEW.amount AND
 NOT (NEW.amount IS 0 AND EXISTS(SELECT 1 FROM checkout c JOIN paid p ON c.id=p.checkout
 WHERE c.bill=NEW.id AND c.version=NEW.version))))
BEGIN UPDATE money SET version=version+1 WHERE id=NEW.id; END;
CREATE TRIGGER revise_task AFTER UPDATE OF instructions,starts,ends,location,clinician,zone ON slots
WHEN NEW.revision<=OLD.revision AND (
 OLD.instructions IS NOT NEW.instructions OR OLD.starts IS NOT NEW.starts
 OR OLD.ends IS NOT NEW.ends OR OLD.location IS NOT NEW.location
 OR OLD.clinician IS NOT NEW.clinician OR OLD.zone IS NOT NEW.zone)
BEGIN UPDATE slots SET revision=OLD.revision+1 WHERE id=NEW.id; END;
CREATE TRIGGER task_floor BEFORE UPDATE OF revision ON slots WHEN NEW.revision<OLD.revision
BEGIN SELECT RAISE(ABORT,'Stale instruction version'); END;
CREATE TRIGGER revise_thread AFTER UPDATE OF slot,patient ON visits
WHEN NEW.version<=OLD.version AND (OLD.slot IS NOT NEW.slot OR OLD.patient IS NOT NEW.patient)
BEGIN UPDATE visits SET version=OLD.version+1 WHERE id=NEW.id; END;
CREATE TRIGGER thread_floor BEFORE UPDATE OF version ON visits WHEN NEW.version<OLD.version
BEGIN SELECT RAISE(ABORT,'Stale visit version'); END;
CREATE TRIGGER changed_booking AFTER UPDATE OF starts,ends,location,clinician,zone ON slots
WHEN OLD.starts IS NOT NEW.starts OR OLD.ends IS NOT NEW.ends OR OLD.location IS NOT NEW.location
 OR OLD.clinician IS NOT NEW.clinician OR OLD.zone IS NOT NEW.zone
BEGIN
 UPDATE visits SET version=version+1 WHERE slot=NEW.id AND state IN ('confirmed','pending');
END;
CREATE TRIGGER obsolete_request AFTER UPDATE OF eligible,version ON visits
WHEN OLD.state='pending' AND NEW.state='pending' AND (NEW.eligible=0 OR NEW.version!=OLD.version)
BEGIN
 UPDATE visits SET state='confirmed',version=MAX(OLD.version+1,NEW.version) WHERE id=NEW.id;
 UPDATE commands SET outcome='superseded' WHERE visit=NEW.id AND outcome='pending';
 INSERT INTO audit VALUES(portal_now(),'schedule',NEW.patient,'cancel','superseded');
END;
CREATE TRIGGER stop_changed_invitation AFTER UPDATE OF email,email_revision,active,office,practice ON people
WHEN OLD.email IS NOT NEW.email OR OLD.email_revision!=NEW.email_revision OR OLD.active!=NEW.active
 OR OLD.office!=NEW.office OR OLD.practice!=NEW.practice
BEGIN
 UPDATE invites SET state='stopped' WHERE patient=NEW.id AND state IN ('preview','confirmed','sent');
 UPDATE links SET revoked=1 WHERE patient=NEW.id AND purpose='visit';
END;
CREATE TRIGGER stop_sms AFTER UPDATE OF sms,sms_revision ON people
WHEN OLD.sms IS NOT NEW.sms OR OLD.sms_revision!=NEW.sms_revision
BEGIN UPDATE links SET revoked=1 WHERE patient=NEW.id AND purpose='payment'; END;
CREATE TRIGGER stop_changed_scope AFTER UPDATE OF active,practice,office ON people
WHEN OLD.active!=NEW.active OR OLD.practice!=NEW.practice OR OLD.office!=NEW.office
BEGIN
 DELETE FROM access WHERE patient=NEW.id;
 UPDATE links SET revoked=1 WHERE patient=NEW.id;
 UPDATE visits SET eligible=0 WHERE patient=NEW.id AND state IN ('confirmed','pending');
END;
CREATE TRIGGER stop_withdrawn_grant AFTER DELETE ON grants WHEN OLD.capability IN ('invite','assist')
BEGIN
 UPDATE invites SET state='stopped' WHERE actor=OLD.actor AND state IN ('preview','confirmed')
 AND (OLD.capability='invite' OR assisted=1) AND patient IN (SELECT id FROM people WHERE office=OLD.office AND practice=OLD.practice);
END;
CREATE TRIGGER stop_bill_change AFTER UPDATE OF readable,eligible,guest,version,patient ON money
WHEN OLD.readable IS NOT NEW.readable OR OLD.eligible IS NOT NEW.eligible
 OR OLD.guest IS NOT NEW.guest OR OLD.version IS NOT NEW.version
 OR OLD.patient IS NOT NEW.patient
BEGIN UPDATE links SET revoked=1 WHERE purpose='payment' AND target=NEW.id; END;
CREATE TRIGGER stop_visit_change AFTER UPDATE OF state,version,slot,eligible,patient ON visits
WHEN OLD.state IS NOT NEW.state OR OLD.version IS NOT NEW.version
 OR OLD.slot IS NOT NEW.slot OR OLD.eligible IS NOT NEW.eligible
 OR OLD.patient IS NOT NEW.patient
BEGIN UPDATE links SET revoked=1 WHERE purpose='visit' AND target=NEW.id; END;
CREATE TRIGGER stop_instruction_change AFTER UPDATE OF instructions,revision,starts,ends,location,clinician,zone ON slots
WHEN OLD.instructions IS NOT NEW.instructions OR OLD.starts IS NOT NEW.starts
 OR OLD.ends IS NOT NEW.ends OR OLD.location IS NOT NEW.location
 OR OLD.clinician IS NOT NEW.clinician OR OLD.zone IS NOT NEW.zone
 OR OLD.revision IS NOT NEW.revision
BEGIN UPDATE links SET revoked=1 WHERE purpose='visit' AND target IN (SELECT id FROM visits WHERE slot=NEW.id); END;
"""


class Held(Exception):
    """Generic denial. No patient details in diagnostic output."""


class InvitationUnavailable(Held):
    """The isolated handoff failed and its confirmation has been retired."""


class ContactRestricted(Exception):
    """The registry confirmed that this channel has no permitted destination."""


class _InvitationChanged(Held):
    def __init__(self, ref):
        super().__init__()
        self.ref = ref


class _StaleConfirmation(Held):
    def __init__(self, checkout, event):
        super().__init__()
        self.checkout, self.event = checkout, event


class _ContactChanged(Held):
    def __init__(self, ref, *, restricted):
        super().__init__()
        self.ref = ref
        self.restricted = restricted


class CancellationChanged(Held):
    """The pending request shown to staff is no longer current."""


class SlotTaken(Held):
    """The authorized offering conflicted before the booking committed."""


def require(test):
    if not test:
        raise Held()


def instruction_version(visit):
    """Completion belongs to one visit revision and one edition of its instructions."""
    return f"{visit['version']}/{visit['revision']}"


def opaque():
    return token_urlsafe(24)


def digest(value):
    require(isinstance(value, str) and 0 < len(value) <= 512)
    return sha256(value.encode()).hexdigest()


def current_reservation(visit, slot, version, revision):
    """A replay may return only the originally confirmed, still eligible occurrence."""
    return (visit["eligible"] and visit["state"] == "confirmed" and visit["id"] == slot
            and visit["version"] == version and (revision is None or visit["revision"] == revision))


class Portal:
    """One connection per request. Identity and delivery adapters are server-owned."""

    def __init__(self, db, clock, deliver, *, registry_email, schedule=None, keycloak=None):
        self.keycloak = keycloak
        self.contacts = registry_email
        self.schedule = schedule
        self.db, self.clock, self.deliver = db, clock, deliver
        self.db.create_function("portal_now", 0, clock)

    @contextmanager
    def command(self):
        self.db.execute("BEGIN IMMEDIATE")
        self.now = self.clock()
        self.queue = []
        stopped = False
        try:
            self.db.execute("SAVEPOINT portal_request")
            try:
                yield self
            except _InvitationChanged as changed:
                self.db.execute("ROLLBACK TO portal_request")
                self.sql("UPDATE invites SET state='stopped',secret=NULL WHERE id=? AND state='sent'", changed.ref)
                self.sql("DELETE FROM pending WHERE invite=?", changed.ref)
                self.db.commit()
                raise Held() from None
            except _StaleConfirmation as stale:
                # Retain only the verified evidence for owner reconciliation.
                # Never attribute the old payment to a new responsible party.
                self.db.execute("ROLLBACK TO portal_request")
                self.sql("UPDATE checkout SET held_event=?,held_at=? WHERE id=? AND held_event IS NULL",
                         stale.event, self.now, stale.checkout)
                self.db.commit()
                raise Held() from None
            except _ContactChanged as changed:
                # Discard all effects of the denied request, then retain only
                # the observed contact revocation under the same write lock.
                self.db.execute("ROLLBACK TO portal_request")
                link = self.sql("SELECT patient,purpose FROM links WHERE id=? AND revoked=0",
                                changed.ref).fetchone()
                if link:
                    self._stop_contact("guest", link["patient"], link["purpose"],
                                       ref=None if changed.restricted else changed.ref)
                self.db.commit()
                raise Held() from None
            # Isolated handoff is synchronous and in memory. Serialize permission
            # changes through acceptance. External delivery needs its own outbox.
            for attempt, delivery in self.queue:
                try:
                    self.deliver(*delivery)
                except (TimeoutError, ConnectionError):
                    if attempt is None:
                        raise  # Guest link issuance rolls back as before.
                    # Discard the provisional send, inbox row and response. The
                    # invitation trigger audits the stop under the same lock.
                    self.db.execute("ROLLBACK TO portal_request")
                    self.sql("UPDATE invites SET state='stopped',secret=NULL "
                             "WHERE id=? AND state='confirmed'", attempt)
                    stopped = True
                    break
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        if stopped:
            # The registry may own the outer commit. Do not roll back the stop.
            raise InvitationUnavailable()

    def sql(self, statement, *args):
        return self.db.execute(statement, args)

    def one(self, statement, *args):
        row = self.sql(statement, *args).fetchone()
        require(row is not None)
        return row

    def audit(self, actor, patient, action, outcome):
        self.sql("INSERT INTO audit VALUES(?,?,?,?,?)", self.now, actor, patient, action, outcome)

    def patient(self, key, *, portal=True):
        row = self.one("SELECT p.*,s.enabled,s.account FROM people p JOIN practices s "
                       "ON p.practice=s.id WHERE p.id=? AND p.active=1", key)
        require(not portal or row["enabled"])
        return row

    def staff(self, actor, patient, capability):
        p = self.patient(patient, portal=False)
        self.one("SELECT 1 FROM grants WHERE actor=? AND practice=? AND office=? AND capability=?",
                 actor, p["practice"], p["office"], capability)
        return p

    def roster(self, actor, *, patient=None):
        return self.sql(
            "SELECT p.id,p.display,CASE WHEN EXISTS(SELECT 1 FROM grants g WHERE g.actor=? "
            "AND g.practice=p.practice AND g.office=p.office AND g.capability='invite') "
            "THEN coalesce((SELECT CASE WHEN state IN ('sent','preview','confirmed') AND expires<=? "
            "THEN 'expired' ELSE state END FROM invites WHERE patient=p.id ORDER BY rowid DESC LIMIT 1),"
            "'none') END AS state FROM people p WHERE p.active=1 AND (? IS NULL OR p.id=?) "
            "AND EXISTS(SELECT 1 FROM grants g "
            "WHERE g.actor=? AND g.practice=p.practice AND g.office=p.office "
            "AND g.capability IN ('invite','schedule','assist','verify','revoke','issue_visit','issue_payment')) "
            "ORDER BY p.id", actor, self.now, patient, patient, actor,
        ).fetchall()

    def outstanding(self, actor, patient):
        self.staff(actor, patient, "revoke")
        row = self.sql("SELECT id FROM invites WHERE patient=? AND state IN "
                       "('preview','confirmed','sent') AND expires>? ORDER BY rowid DESC LIMIT 1",
                       patient, self.now).fetchone()
        return row["id"] if row else None

    def revoke_invitation(self, actor, patient, key):
        """A stale detail page must not cancel a replacement or remove verified access."""
        require(key and self.outstanding(actor, patient) == key)
        self.sql("UPDATE invites SET state='stopped',secret=NULL WHERE id=? AND patient=?", key, patient)
        self.sql("DELETE FROM pending WHERE invite=?", key)
        self.audit(actor, patient, "invitation", "revoked")

    def access_revision(self, actor, patient):
        attempt = self.outstanding(actor, patient)
        row = self.sql("SELECT epoch FROM access WHERE patient=?", patient).fetchone()
        return digest(repr((actor, patient, row["epoch"] if row else None, attempt)))

    def revoke(self, actor, patient):
        self.staff(actor, patient, "revoke")
        self.sql("DELETE FROM access WHERE patient=?", patient)
        self._stop(patient)
        self.audit(actor, patient, "access", "revoked")

    def _stop(self, patient):
        self.sql("UPDATE invites SET state='stopped',secret=NULL WHERE patient=? AND state IN "
                 "('preview','confirmed','sent')", patient)
        self.sql("DELETE FROM pending WHERE invite IN "
                 "(SELECT id FROM invites WHERE patient=? AND state='stopped')", patient)

    def preview(self, actor, patient, *, assisted=False):
        p = self.staff(actor, patient, "invite")
        require(p["enabled"])
        self._stop(patient)
        if assisted:
            self.staff(actor, patient, "assist")
        key = opaque()
        contact = None if assisted else self.contacts(actor, p, key)
        state = "preview" if assisted or contact else "stopped"
        self.sql("INSERT INTO invites VALUES(?,?,?,?,?,?,?,NULL,?)", key, patient, actor,
                 contact[1] if contact else None, p["email_revision"],
                 self.now+86400, state, int(assisted))
        self.audit(actor, patient, "assisted" if assisted else "email", state)
        label = "In person" if assisted else self._masked(contact[0]) if contact else "Contact held"
        return key, state, label

    @staticmethod
    def _masked(destination):
        local, _, domain = destination.partition("@")
        return local[:1]+"***@"+domain

    def advance(self, actor, key, *, dispatch=False):
        state, _ = self.advance_with_summary(actor, key, dispatch=dispatch)
        return state

    def advance_with_summary(self, actor, key, *, dispatch):
        """Build the staff summary from the destination just checked in this command."""
        item = self.one("SELECT * FROM invites WHERE id=? AND actor=?", key, actor)
        patient = item["patient"]
        require(item["state"] == ("confirmed" if dispatch else "preview"))
        destination = actor
        try:
            p = self.staff(actor, patient, "invite")
            require(p["enabled"] and item["expires"] > self.now)
            if item["assisted"]:
                self.staff(actor, patient, "assist")
            else:
                contact = self.contacts(actor, p, key)
                require(contact and item["version"] == p["email_revision"])
                destination, binding = contact
                require(binding == item["destination"])
        except Held:
            self._stop(patient)
            self.audit(actor, patient, "invitation", "stopped")
            return "stopped", None
        state = "sent" if dispatch else "confirmed"
        secret = opaque() if dispatch else None
        transition = self.sql("UPDATE invites SET state=?,secret=? WHERE id=? AND state=?",
                              state, digest(secret) if secret else None, key, item["state"])
        require(transition.rowcount == 1)
        if dispatch:
            medium = "assisted" if item["assisted"] else "email"
            self.queue.append((key, (medium, destination, secret)))
        self.audit(actor, patient, "assisted" if item["assisted"] else "email", state)
        if dispatch:
            return state, None
        return state, (p["display"], "In person" if item["assisted"] else self._masked(destination))

    def _check_invitation(self, person, invite):
        if not invite["assisted"]:
            current = self.contacts.invitation_binding(person, invite["actor"], invite["id"])
            if not current or current != invite["destination"] or invite["version"] != person["email_revision"]:
                raise _InvitationChanged(invite["id"])

    def identity_key(self, identity):
        require(self.keycloak is not None)
        try:
            return self.keycloak.actor(identity)
        except PermissionError:
            raise Held from None

    def pending(self, identity, secret):
        subject = self.identity_key(identity)
        invite = self.one("SELECT * FROM invites WHERE secret=? AND state='sent' AND expires>?",
                          digest(secret), self.now)
        self._check_invitation(self.patient(invite["patient"]), invite)
        ticket = opaque()
        self.sql("INSERT INTO pending VALUES(?,?,?,?)", digest(ticket), invite["id"], subject,
                 min(self.now+600, invite["expires"]))
        self.audit("patient", invite["patient"], "identity", "pending")
        return ticket

    def activate(self, verifier, patient, ticket, *, verified_in_person):
        self.staff(verifier, patient, "verify")
        person = self.patient(patient)
        require(verified_in_person is True)
        row = self.one("SELECT p.subject,i.id,i.actor,i.assisted,i.destination,i.version FROM pending p JOIN invites i ON i.id=p.invite "
                       "WHERE p.ticket=? AND p.expires>? AND i.state='sent' AND i.expires>? AND i.patient=?",
                       digest(ticket), self.now, self.now, patient)
        self._check_invitation(person, row)
        require(not self.sql("SELECT 1 FROM access WHERE patient=? OR subject=?",
                             patient, row["subject"]).fetchone())
        self.sql("INSERT INTO access VALUES(?,?,?)", row["subject"], patient, opaque())
        self.sql("UPDATE invites SET state='used',secret=NULL WHERE id=?", row["id"])
        self.sql("DELETE FROM pending WHERE invite=?", row["id"])
        self.audit(verifier, patient, "identity", "verified")

    def login(self, identity):
        subject = self.identity_key(identity)
        epoch = self.one("SELECT epoch FROM access WHERE subject=?", subject)["epoch"]
        self.bound(epoch)
        return epoch

    def bound(self, epoch):
        patient = self.one("SELECT patient FROM access WHERE epoch=?", epoch)["patient"]
        return self.patient(patient)

    def visits(self, epoch):
        p = self.bound(epoch)
        if self.schedule:
            self.schedule.reconcile(p, self.now)
        visits = self.sql("SELECT v.id AS thread,v.state,v.version,v.eligible,s.* FROM visits v JOIN slots s "
                          "ON v.slot=s.id WHERE v.patient=? AND s.practice=? AND s.office=? "
                          "ORDER BY s.starts,v.id", p["id"], p["practice"], p["office"]).fetchall()
        if self.schedule:
            self.schedule.verify_many(p, visits)
        completed = self.sql(
            "SELECT a.visit,a.version FROM acknowledgments a JOIN visits v ON v.id=a.visit "
            "JOIN slots s ON s.id=v.slot WHERE v.patient=? AND s.practice=? AND s.office=? "
            "AND v.state='confirmed' AND v.eligible=1 AND s.starts>?",
            p["id"], p["practice"], p["office"], self.now,
        ).fetchall()
        keys = {(row["visit"], row["version"]) for row in completed}
        return [dict(v, instructions_done=(v["thread"], instruction_version(v)) in keys) for v in visits]

    def staff_visits(self, actor, patient):
        """Find published Desk visits for staff even if the patient has never signed in."""
        for capability in ("schedule", "assist", "issue_visit"):
            try:
                person = self.staff(actor, patient, capability)
            except Held:
                continue
            break
        else:
            return
        if self.schedule:
            self.schedule.reconcile(person, self.now)
        rows = self.sql("SELECT v.id AS thread,v.state,v.version,v.uid,v.eligible,s.* FROM visits v "
                        "JOIN slots s ON s.id=v.slot WHERE v.patient=? AND v.eligible=1 "
                        "AND s.practice=? AND s.office=? AND (v.state='pending' OR "
                        "(v.state='confirmed' AND s.starts>?)) ORDER BY s.starts,v.id",
                        patient, person["practice"], person["office"], self.now).fetchall()
        if self.schedule:
            self.schedule.verify_many(person, rows)
        for visit in rows:
            if visit["eligible"]:
                yield visit

    def _visit(self, patient, key):
        p = self.patient(patient, portal=False)
        visit = self.one("SELECT v.id AS thread,v.state,v.version,v.uid,v.eligible,s.* FROM visits v "
                         "JOIN slots s ON s.id=v.slot WHERE v.id=? AND v.patient=? "
                         "AND s.practice=? AND s.office=?", key, patient, p["practice"], p["office"])
        if self.schedule:
            self.schedule.verify(p, visit, now=self.now)
        return visit

    def calendar(self, epoch, key, *, displayed=None):
        p = self.bound(epoch)
        row = self._visit(p["id"], key)
        require(row["eligible"] and row["state"] in ("confirmed", "pending") and row["starts"] > self.now)
        if displayed is not None:
            require(displayed == instruction_version(row))
        self.audit("patient", p["id"], "calendar", "download")
        return render_appointment_calendar(
            calendar_uid=UUID(row["uid"]), starts_at=datetime.fromtimestamp(row["starts"], timezone.utc),
            ends_at=datetime.fromtimestamp(row["ends"], timezone.utc), time_zone=row["zone"],
            location=row["location"], issued_at=datetime.fromtimestamp(self.now, timezone.utc),
        )

    def _published(self, p, slot=None):
        # Installed publications identify providers through the native roster.
        # Only the standalone fixture uses a clinician label as its local key.
        # Keep the exact-slot lookup indexable during grouped confirmations.
        target = "" if slot is None else "AND s.id=? "
        params = () if slot is None else (slot,)
        return self.sql(
            "SELECT s.* FROM slots s WHERE s.practice=? AND s.office=? AND s.enabled=1 "
            f"AND s.starts>? AND s.cutoff>? AND s.ends>s.starts {target}"
            "AND (?=1 OR EXISTS(SELECT 1 FROM clinicians c WHERE c.practice=s.practice "
            "AND c.clinician=s.clinician AND c.enabled=1 AND c.human=1 AND c.designated=1)) "
            "ORDER BY s.starts,s.id",
            p["practice"], p["office"], self.now, self.now, *params, int(self.schedule is not None),
        ).fetchall()

    def _offering(self, p, slot, exclude, *, override=False):
        require(slot)
        rows = self._published(p, slot)
        if not rows:
            # The source visit was checked first. A withdrawn offer or a
            # passed cutoff has the same outcome as losing a capacity race.
            raise SlotTaken()
        require(len(rows) == 1)
        s, = rows
        if self.schedule:
            self.schedule.available(p, s, exclude, override=override)
        else:
            conflicts = self.sql("SELECT v.patient FROM visits v JOIN slots s ON s.id=v.slot "
                                 "WHERE v.id<>? AND v.state IN ('confirmed','pending') AND s.practice=? "
                                 "AND s.starts<? AND s.ends>? AND (s.clinician=? OR v.patient=?)",
                                 exclude, p["practice"], s["ends"], s["starts"], s["clinician"], p["id"]).fetchall()
            if conflicts and not (override and all(c[0] != p["id"] for c in conflicts)):
                raise SlotTaken()
        return s

    def booking_choices(self, epoch, visits):
        """Project new bookings and all eligible moves together. Never reuse this read for a write."""
        return self._booking_choices_for(self.bound(epoch), visits)

    def _booking_choices_for(self, p, visits):
        """Internal projection for an already authorized, current registry patient."""
        targets = {"": None}
        for visit in visits:
            if (visit["eligible"] and visit["state"] == "confirmed" and visit["enabled"]
                    and visit["starts"] > self.now and visit["cutoff"] > self.now):
                targets[visit["thread"]] = visit["id"]
        offers = self._published(p)
        if self.schedule:
            return self.schedule.choices(p, offers, targets)
        reservations = self.sql(
            "SELECT v.id AS thread,v.patient,s.clinician,s.starts,s.ends FROM visits v "
            "JOIN slots s ON s.id=v.slot WHERE v.state IN ('confirmed','pending') AND s.practice=? AND s.ends>?",
            p["practice"], self.now,
        ).fetchall()
        choices = {key: [] for key in targets}
        for offer in offers:
            conflicts = {r["thread"] for r in reservations
                         if (r["patient"] == p["id"] or r["clinician"] == offer["clinician"])
                         and r["starts"] < offer["ends"] and r["ends"] > offer["starts"]}
            for thread, previous in targets.items():
                if previous != offer["id"] and not conflicts - {thread}:
                    choices[thread].append(offer)
        return choices

    def offerings(self, epoch):
        return self.booking_choices(epoch, ())[""]

    def book(self, epoch, nonce, slot, *, thread="", version=0, target_revision=None):
        return self._reserve(self.bound(epoch), nonce, slot, thread, version, "patient", "", target_revision)

    def staff_book(self, actor, patient, nonce, slot, *, reason="", target_revision=None):
        p = self.staff(actor, patient, "schedule")
        if reason:
            self.staff(actor, patient, "override")
            require(reason == "approved_extra_capacity")
        return self._reserve(p, nonce, slot, "", 0, actor, reason, target_revision)

    def _retry(self, p, nonce, action):
        require(isinstance(nonce, str) and 1 <= len(nonce) <= 150)
        row = self.sql("SELECT * FROM commands WHERE patient=? AND nonce=?", p, nonce).fetchone()
        if row:
            require(row["action"] == action)
            return row["outcome"], row["visit"]

    def _reserve(self, p, nonce, slot, thread, version, actor, reason, target_revision):
        patient = p["id"]
        intent = ("reserve", slot, thread, version, actor, reason)
        if target_revision is not None:
            require(type(target_revision) is int)
            intent += (target_revision,)
        action = repr(intent)
        result = self._retry(patient, nonce, action)
        if result:
            current = self._visit(patient, result[1])
            if not current_reservation(current, slot, version + 1 if thread else 1, target_revision):
                return "changed", result[1]
            return result
        previous = self._visit(patient, thread) if thread else None
        if previous:
            require(previous["eligible"] and previous["state"] == "confirmed"
                    and previous["version"] == version and previous["starts"] > self.now
                    and previous["cutoff"] > self.now
                    and previous["enabled"] and previous["id"] != slot)
        offer = self._offering(p, slot, thread, override=bool(reason))
        if target_revision is not None and offer["revision"] != target_revision:
            raise SlotTaken()
        if previous:
            self.sql("UPDATE visits SET slot=?,version=version+1 WHERE id=?", slot, thread)
        else:
            thread = opaque()
            self.sql("INSERT INTO visits VALUES(?,?,?,'confirmed',1,?,1)", thread, patient, slot, str(uuid4()))
        if self.schedule:
            self.schedule.save(p, thread, offer, previous)
        self.sql("INSERT INTO history VALUES(?,?,?,?)", thread, previous["id"] if previous else None, slot, self.now)
        self.sql("INSERT INTO commands VALUES(?,?,?,'confirmed',?)", patient, nonce, action, thread)
        self.audit(actor, patient, "appointment", reason or "confirmed")
        return "confirmed", thread

    def cancel(self, epoch, nonce, thread, version):
        patient = self.bound(epoch)["id"]
        action = repr(("cancel", thread, version))
        retry = self._retry(patient, nonce, action)
        if retry:
            if self.schedule and retry[0] == "pending":
                # A check-in can supersede this request before any other read.
                self._visit(patient, thread)
                return self._retry(patient, nonce, action)
            return retry
        old = self._visit(patient, thread)
        require(old["eligible"] and old["version"] == version and old["state"] == "confirmed"
                and old["starts"] > self.now and old["cutoff"] > self.now and old["enabled"])
        state = "pending" if old["review"] else "cancelled"
        self.sql("INSERT INTO commands VALUES(?,?,?,?,?)", patient, nonce, action, state, thread)
        if state == "pending":
            self.sql("UPDATE visits SET state='pending' WHERE id=?", thread)
            self.audit("patient", patient, "cancel", state)
        else:
            self._finish(patient, thread, "patient", "requested")
        return state, thread

    def resolve_cancel(self, actor, patient, thread, *, version, approve):
        self.staff(actor, patient, "schedule")
        visit = self._visit(patient, thread)
        # Declines and moves advance the version while preserving the visit thread.
        # Match the request staff saw inside the transaction that resolves it.
        if not visit["eligible"] or visit["state"] != "pending" or visit["version"] != version:
            raise CancellationChanged()
        if approve:
            self._finish(patient, thread, actor, "approved")
        else:
            self.sql("UPDATE visits SET state='confirmed',version=version+1 WHERE id=?", thread)
            self.sql("UPDATE commands SET outcome='declined' WHERE visit=? AND outcome='pending'", thread)
            self.audit(actor, patient, "cancel", "declined")

    def _finish(self, patient, thread, actor, reason):
        if self.schedule:
            self.schedule.retire(self._visit(patient, thread), reason)
        self.sql("UPDATE visits SET state='cancelled',version=version+1 WHERE id=?", thread)
        self.sql("UPDATE commands SET outcome='cancelled' WHERE visit=? AND outcome='pending'", thread)
        self.sql("INSERT INTO cancellations VALUES(?,?,?,?,'no_fee')", thread, actor, self.now, reason)
        self.audit(actor, patient, "cancel", "cancelled")

    def _billing_rows(self, person, *, key=None, guest=False):
        """Read current checkout availability without returning merchant details."""
        where, args = "m.patient=? AND m.readable=1", [person["id"]]
        # Only the signed-in summary may show an unavailable amount. A bill
        # offered to staff, guests or checkout must still have a known value.
        if key is None and not guest:
            where += " AND (m.amount>=0 OR m.amount IS NULL)"
        else:
            where += " AND m.amount>=0"
        if key is not None:
            where += " AND m.id=?"
            args.append(key)
        if guest:
            where += " AND m.guest=1 AND m.eligible=1"
        rows = self.sql(
            "SELECT m.id,m.amount,m.explanation,m.version,m.eligible,"
            "ck.id AS prior_id,ck.amount AS prior_amount,ck.account AS prior_account,"
            "EXISTS(SELECT 1 FROM checkout WHERE bill=m.id AND held_event IS NOT NULL) AS held,"
            "EXISTS(SELECT 1 FROM checkout c WHERE c.bill=m.id "
            "AND NOT EXISTS(SELECT 1 FROM paid WHERE checkout=c.id)) AS pending,"
            "EXISTS(SELECT 1 FROM checkout c WHERE c.bill=m.id AND c.version<>m.version "
            "AND NOT EXISTS(SELECT 1 FROM paid WHERE checkout=c.id)) AS other_pending "
            "FROM money m LEFT JOIN checkout ck ON ck.bill=m.id AND ck.version=m.version "
            "WHERE " + where + " ORDER BY m.id", *args
        )
        result = []
        for row in rows:
            bill = dict(row)
            prior = bill.pop("prior_id")
            amount, account = bill.pop("prior_amount"), bill.pop("prior_account")
            ready = bill["amount"] is not None and self._merchant_ready(person, bill, prior, amount, account)
            bill["merchant_ready"] = ready
            other_pending = bill.pop("other_pending")
            bill["can_retry"] = ready and not other_pending and not bill["held"]
            result.append(bill)
        return result

    @staticmethod
    def _merchant_ready(person, bill, prior, amount, account):
        return bool(person["account"] and (prior is None or
                    (account == person["account"] and amount == bill["amount"])))

    def balances(self, epoch):
        return self._billing_rows(self.bound(epoch))

    def staff_bills(self, actor, patient):
        person = self.staff(actor, patient, "issue_payment")
        return [bill for bill in self._billing_rows(person, guest=True) if not bill["held"]]

    def documents(self, epoch):
        patient = self.bound(epoch)["id"]
        return self.sql("SELECT d.id,d.kind,d.issued FROM documents d JOIN money m ON d.bill=m.id "
                        "WHERE d.current=1 AND d.single_patient=1 AND d.version=m.version "
                        "AND m.patient=? AND m.readable=1 AND d.issued<=? ORDER BY d.issued,d.id", patient, self.now).fetchall()

    def document(self, epoch, key):
        patient = self.bound(epoch)["id"]
        doc = self.one("SELECT d.body,d.kind FROM documents d JOIN money m ON d.bill=m.id "
                       "WHERE d.id=? AND d.current=1 AND d.single_patient=1 AND d.version=m.version "
                       "AND m.patient=? AND m.readable=1 AND d.issued<=?", key, patient, self.now)
        self.audit("patient", patient, "document", doc["kind"])
        return doc["body"].encode("utf-8")

    def _bill(self, person, key, *, guest=False):
        require(key is not None)
        rows = self._billing_rows(person, key=key, guest=guest)
        require(len(rows) == 1)
        return rows[0]

    def checkout(self, epoch, key, version):
        p = self.bound(epoch)
        row = self._bill(p, key)
        require(row["version"] == version)
        return self._checkout(p, row, "patient")

    def _require_payable(self, key):
        require(not self._held(key))

    def _held(self, key):
        return self.sql("SELECT 1 FROM checkout WHERE bill=? AND held_event IS NOT NULL", key).fetchone()

    def _other_unsettled(self, key, version):
        # Older data may have several unresolved revisions of one bill.
        return self.sql("SELECT 1 FROM checkout c WHERE c.bill=? AND c.version<>? "
                        "AND NOT EXISTS(SELECT 1 FROM paid WHERE checkout=c.id)",
                        key, version).fetchone()

    def _checkout(self, p, row, actor):
        require(row["amount"] > 0 and row["eligible"] and row["can_retry"])
        key = row["id"]
        self._require_payable(key)
        require(not self._other_unsettled(key, row["version"]))
        prior = self.sql("SELECT * FROM checkout WHERE bill=? AND version=?", key, row["version"]).fetchone()
        if prior:
            require(self._merchant_ready(p, row, prior["id"], prior["amount"], prior["account"]))
            return prior["id"]
        code = opaque()
        self.sql("INSERT INTO checkout(id,bill,version,amount,account) VALUES(?,?,?,?,?)", code, key, row["version"],
                 row["amount"], p["account"])
        self.audit(actor, p["id"], "checkout", "pending")
        return code

    def confirm_processor(self, *, checkout, account, currency, amount, event):
        """Trusted processor adapter only. A browser return cannot invoke this command."""
        row = self.one("SELECT * FROM checkout WHERE id=?", checkout)
        require(type(amount) is int and currency == "USD" and amount == row["amount"]
                and account == row["account"] and isinstance(event, str) and 0 < len(event) <= 150)
        existing = self.sql("SELECT * FROM paid WHERE checkout=? OR event=?", checkout, event).fetchall()
        if existing:
            require(len(existing) == 1 and existing[0]["checkout"] == checkout
                    and existing[0]["event"] == event)
            return existing[0]["receipt"]
        require(not self.sql("SELECT 1 FROM checkout WHERE held_event=?", event).fetchone())
        # A prior hold blocks posting, but every separately verified checkout
        # still needs its own evidence for the billing owner.
        bill = self.sql("SELECT m.* FROM money m JOIN people p ON m.patient=p.id "
                        "JOIN practices s ON s.id=p.practice WHERE m.id=? AND m.amount=? "
                        "AND m.version=? AND m.readable=1 AND m.eligible=1 AND p.active=1 AND s.account=?",
                        row["bill"], amount, row["version"], account).fetchone()
        # A matching current confirmation is also held while an older charge needs review.
        if not bill or self._held(row["bill"]) or self._other_unsettled(row["bill"], row["version"]):
            raise _StaleConfirmation(checkout, event)
        receipt = opaque()
        self.sql("INSERT INTO paid VALUES(?,?,?,?)", checkout, event, receipt, self.now)
        self.sql("UPDATE money SET amount=0 WHERE id=?", row["bill"])
        self.sql("INSERT INTO documents VALUES(?,?,?,'Receipt',?,?,1,1)",
                 receipt, row["bill"], row["version"], f"Paid USD {amount//100}.{amount%100:02}", self.now)
        self.audit("processor", bill["patient"], "payment", "posted")
        return receipt

    def _resource(self, p, purpose, target):
        if purpose == "visit":
            v = self._visit(p["id"], target)
            require(v["eligible"] and v["state"] == "confirmed" and v["starts"] > self.now
                    and v["instructions"])
            return v, instruction_version(v)
        require(purpose == "payment")
        row = self._bill(p, target, guest=True)
        self._require_payable(target)
        return row, str(row["version"])

    def issue_displayed(self, actor, patient, purpose, target, version, nonce):
        """A lost response must never send a second message or replace the first link."""
        require(purpose in ("visit", "payment"))
        person = self.staff(actor, patient, "issue_"+purpose)
        _, current = self._resource(person, purpose, target)
        require(current == version)
        action = repr(("issue", actor, purpose, target, version))
        prior = self._retry(patient, nonce, action)
        if prior:
            ref, _ = prior
            if ref:
                self.one("SELECT 1 FROM links WHERE id=? AND patient=? AND revoked=0 AND expires>?",
                         ref, patient, self.now)
            return ref
        ref = self.issue(actor, patient, purpose, target)
        self.sql("INSERT INTO commands VALUES(?,?,?,?,NULL)", patient, nonce, action, ref)
        return ref

    def issue(self, actor, patient, purpose, target):
        require(purpose in ("visit", "payment"))
        p = self.staff(actor, patient, "issue_"+purpose)
        obj, version = self._resource(p, purpose, target)
        expires = self.now+86400
        if purpose == "visit":
            expires = min(obj["starts"], expires)
        else:
            require(obj["amount"] > 0 and obj["merchant_ready"])
        ref = opaque()
        try:
            contact = self.contacts.issue_guest(actor, p, purpose, ref)
        except ContactRestricted:
            self._stop_contact(actor, patient, purpose)
            contact = None
        if not contact:
            self.audit(actor, patient, "guest_"+purpose, "held")
            return None
        destination, binding = contact
        self.sql("UPDATE links SET revoked=1 WHERE patient=? AND purpose=? AND target=?",
                 patient, purpose, target)
        secret = opaque()
        self.sql("INSERT INTO links VALUES(?,?,?,?,?,?,?,?,0)", digest(secret), ref,
                 patient, purpose, target, version, binding, expires)
        self.queue.append((None, (purpose, destination, secret)))
        self.audit(actor, patient, "guest_"+purpose, "issued")
        return ref

    def _stop_contact(self, actor, patient, purpose, *, ref=None):
        # A restriction covers all current deliveries on this channel. A valid
        # different binding only proves that the presented link is obsolete.
        updated = self.sql("UPDATE links SET revoked=1 WHERE patient=? AND purpose=? AND revoked=0 "
                           "AND (? IS NULL OR id=?)", patient, purpose, ref, ref)
        if updated.rowcount:
            self.audit(actor, patient, "guest_"+purpose, "contact_changed")

    def revoke_link(self, actor, patient, ref):
        item = self.one("SELECT purpose FROM links WHERE patient=? AND id=?", patient, ref)
        self.staff(actor, patient, "issue_"+item["purpose"])
        self.sql("UPDATE links SET revoked=1 WHERE id=?", ref)
        self.audit(actor, patient, "guest_"+item["purpose"], "revoked")

    def _grant(self, secret, purpose):
        link = self.one("SELECT * FROM links WHERE secret=? AND purpose=? AND revoked=0 AND expires>?",
                        digest(secret), purpose, self.now)
        p = self.patient(link["patient"], portal=False)
        obj, version = self._resource(p, purpose, link["target"])
        require(version == link["version"])
        binding = self.contacts.guest_binding(p, purpose, link["id"])
        if not binding or binding != link["destination"]:
            raise _ContactChanged(link["id"], restricted=not binding)
        return p, link, obj

    def guest(self, secret, purpose):
        p, link, obj = self._grant(secret, purpose)
        self.audit("guest", p["id"], purpose, "read")
        if purpose == "visit":
            done = self.sql("SELECT 1 FROM acknowledgments WHERE visit=? AND version=?",
                            link["target"], link["version"]).fetchone()
            return dict(instructions=obj["instructions"], done=bool(done))
        return dict(amount=obj["amount"], explanation=obj["explanation"], pending=bool(obj["pending"]),
                    can_retry=obj["can_retry"])

    def guest_checkout(self, secret):
        p, _, obj = self._grant(secret, "payment")
        return self._checkout(p, obj, "guest")

    def guest_ack(self, secret):
        p, link, _ = self._grant(secret, "visit")
        return self._ack(p, link["target"], link["version"], "guest")

    def assist(self, actor, patient, thread, version):
        p = self.staff(actor, patient, "assist")
        return self._ack(p, thread, version, actor)

    def patient_ack(self, epoch, thread, version):
        return self._ack(self.bound(epoch), thread, version, "patient")

    def _ack(self, p, thread, version, actor):
        _, expected = self._resource(p, "visit", thread)
        require(version == expected)
        inserted = self.sql("INSERT OR IGNORE INTO acknowledgments VALUES(?,?,?,?)",
                            thread, version, actor, self.now).rowcount
        if inserted:
            self.audit(actor, p["id"], "instructions", "completed")
        return "Acknowledged"
