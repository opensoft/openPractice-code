"""Ephemeral synthetic owner records for isolated acceptance only."""

from contextlib import contextmanager
from pathlib import Path
import sqlite3

from open_practice.patient_portal.identity import Keycloak
from open_practice.patient_portal.workflows import Portal, SCHEMA, digest

START = 1800000000
IDP = Keycloak("https://identity.test/realms/test", "synthetic-portal")
ALICE = IDP._verified_subject("synthetic-alice")
BOB = IDP._verified_subject("synthetic-bob")
STAFF = "aster-staff"


class FixtureContacts:
    def __call__(self, actor, person, attempt):
        address = person["email"]
        return (address, digest(address)) if address else None

    def invitation_binding(self, person, issuer, ref):
        return digest(person["email"]) if person["email"] else None

    def guest_binding(self, person, purpose, ref):
        kind = "email" if purpose == "visit" else "sms"
        if person[kind]:
            return digest(repr((person[kind], person[kind+"_revision"])))
        return None

    def issue_guest(self, actor, person, purpose, ref):
        binding = self.guest_binding(person, purpose, ref)
        address = person["email" if purpose == "visit" else "sms"]
        return (address, binding) if binding else None


class Site:
    def __init__(self, directory, *, registry_email=None, reopen=False, keycloak=IDP):
        self.keycloak = keycloak
        self.registry_email = FixtureContacts() if registry_email is None else registry_email
        self.path = Path(directory) / "synthetic.sqlite"
        self.now = START
        self.sent = []
        if reopen:
            if not self.path.is_file():
                raise FileNotFoundError("Missing synthetic portal site")
            return
        assert not self.path.exists()
        with self.connection() as db:
            db.executescript(SCHEMA)
            db.executemany("INSERT INTO practices VALUES(?,1,?)", [("A", "merchant-A"), ("B", "merchant-B")])
            for person, practice, office, display in [
                ("a", "A", "west", "Alice Test"), ("b", "A", "west", "Brett Example"),
                ("c", "B", "west", "Carol Test"), ("d", "A", "east", "Dawn Example"),
            ]:
                db.execute("INSERT INTO people VALUES(?,?,?,?,1,?,?,1,1)",
                           (person, practice, office, display, "shared@example.invalid", "+13035550155"))
            for actor, practice, office in [(STAFF, "A", "west"), ("birch-staff", "B", "west"),
                                             ("east-staff", "A", "east")]:
                for grant in ["invite", "verify", "assist", "revoke", "schedule", "issue_visit", "issue_payment"]:
                    db.execute("INSERT INTO grants VALUES(?,?,?,?)", (actor, practice, office, grant))
            db.execute("INSERT INTO grants VALUES('lead','A','west','schedule')")
            db.execute("INSERT INTO grants VALUES('lead','A','west','override')")
            db.execute("INSERT INTO clinicians VALUES('A','Dr Aspen',1,1,1)")
            db.execute("INSERT INTO clinicians VALUES('A','Dr Lake',1,1,1)")
            for key, office, location, day, review, doctor in [
                ("past", "west", "West clinic", -2, 0, "Dr Lake"),
                ("first", "west", "West clinic", 2, 1, "Dr Aspen"),
                ("second", "west", "Remote consultation", 3, 0, "Dr Aspen"),
                ("remote", "west", "Video visit", 2, 0, "Dr Aspen"),
                ("east", "east", "East clinic", 2, 0, "Dr Aspen"),
                ("extra", "west", "North clinic", 4, 0, "Dr Lake"),
            ]:
                start = START + day*86400
                db.execute("INSERT INTO slots VALUES(?,?,?,?,?,?,?,'America/Denver',1,?,?,?,1)",
                           (key, "A", office, doctor, location, start, start+1800, review,
                            start-3600, "Arrive ten minutes early. Bring your ID."))
            db.execute("INSERT INTO visits VALUES('history','a','past','completed',1,"
                       "'4c6f4080-ebd7-4c70-b05b-32e337ab66a5',1)")
            db.execute("INSERT INTO money VALUES('a1','a',1275,'Your visit share',1,1,1,1)")
            db.execute("INSERT INTO money VALUES('a2','a',72000,'Restricted guarantor',1,0,0,0)")
            db.execute("INSERT INTO money VALUES('b1','b',0,'No payment due',1,1,0,0)")
            db.execute("INSERT INTO documents VALUES('statement','a1',1,'Statement','Statement USD 12.75',?,1,1)", (START,))
            db.execute("INSERT INTO documents VALUES('family','a1',1,'Statement','Other family member',?,1,0)", (START,))
            db.execute("INSERT INTO documents VALUES('retired','a1',1,'Statement','Retired',?,0,1)", (START,))
            db.commit()

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.create_function("portal_now", 0, lambda: self.now)
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def command(self):
        with self.connection() as db:
            deliveries = []
            service = Portal(db, lambda: self.now, lambda *args: deliveries.append(args),
                             registry_email=self.registry_email, keycloak=self.keycloak)
            with service.command() as portal:
                yield portal
            self.sent.extend(deliveries)

    def call(self, method, *args, **kwargs):
        with self.command() as api:
            return getattr(api, method)(*args, **kwargs)

    def change(self, query, *args):
        with self.connection() as db:
            db.execute(query, args)
            db.commit()

    def count(self, table):
        with self.connection() as db:
            return db.execute("SELECT count(*) FROM "+table).fetchone()[0]

    def enroll(self, patient="a", identity=ALICE, *, assisted=False):
        key, state, _ = self.call("preview", STAFF, patient, assisted=assisted)
        assert state == "preview"
        assert self.call("advance", STAFF, key) == "confirmed"
        assert self.call("advance", STAFF, key, dispatch=True) == "sent"
        pending = self.call("pending", identity, self.sent[-1][2])
        self.call("activate", STAFF, patient, pending, verified_in_person=True)
        return self.call("login", identity)
