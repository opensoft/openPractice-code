"""Practice-reviewed representation and My Accounts for the isolated SQL host.

The host supplies verified identities, staff references and transaction factories.
Only scheduling and account display are in scope. No chart or financial rights.
"""

from datetime import datetime, timezone
import json

from .accounts import Grant, PortalSession, _references
from .family_intake import FamilyForm, family_forms
from .registry_family_intake import RegistryIntake
from .views import text
from .workflows import digest, opaque, require


def _active_patients(db, actor, *, office_scope=None):
    """Share the current eligibility query between session checks and the web panel."""
    query = """
        SELECT a.id, a.practice, a.patient, a.relationship, a.scheduling, a.expires, p.display
        FROM family_access a JOIN people p
        ON a.patient=p.id AND a.practice=p.practice AND a.office=p.office
        JOIN practices s ON s.id=a.practice
        WHERE p.active=1 AND s.enabled=1 AND a.actor=? AND a.revoked IS NULL
        AND a.issued<=portal_now() AND a.expires>portal_now()
    """
    params = (actor,)
    if office_scope is not None:
        query += " AND a.practice=? AND a.office=?"
        params += office_scope
    return db.execute(query + " ORDER BY a.issued,a.rowid", params).fetchall()


class FamilyAccess(RegistryIntake):
    @staticmethod
    def install(db):
        RegistryIntake.install(db)
        db.execute("""
            CREATE TABLE IF NOT EXISTS family_access(
                id TEXT PRIMARY KEY, receipt TEXT NOT NULL UNIQUE,
                practice TEXT NOT NULL, office TEXT NOT NULL, actor TEXT NOT NULL,
                patient TEXT NOT NULL, relationship TEXT NOT NULL,
                reviewer TEXT NOT NULL, proof TEXT NOT NULL, scheduling INTEGER NOT NULL,
                issued INTEGER NOT NULL, expires INTEGER NOT NULL, revoked INTEGER, closed_by TEXT,
                UNIQUE(practice, proof)
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS family_match_proof ON family_intake(proof)")
        db.execute("CREATE INDEX IF NOT EXISTS family_submission ON family_intake(submission)")
        db.execute("CREATE INDEX IF NOT EXISTS family_match_patient ON family_intake(patient)")
        db.execute("CREATE INDEX IF NOT EXISTS family_patient ON family_access(patient)")
        db.execute("CREATE INDEX IF NOT EXISTS family_actor ON family_access(actor,practice,patient)")
        # Retiring or transferring a person also invalidates an unapproved match.
        # A later return to this office requires a fresh intake and review.
        db.execute("CREATE TABLE IF NOT EXISTS retired_matches(receipt TEXT PRIMARY KEY)")
        for event, condition in (
            ("DELETE", ""),
            ("UPDATE", "WHEN OLD.id IS NOT NEW.id OR OLD.practice IS NOT NEW.practice "
                       "OR OLD.office IS NOT NEW.office OR NEW.active IS NOT 1"),
        ):
            db.execute(f"""
                CREATE TRIGGER IF NOT EXISTS retire_family_{event} AFTER {event} ON people {condition}
                BEGIN
                    INSERT OR IGNORE INTO retired_matches SELECT receipt FROM family_intake WHERE patient=OLD.id;
                    UPDATE family_access SET revoked=portal_now(), closed_by='registry'
                    WHERE patient=OLD.id AND revoked IS NULL;
                END
            """)

    def _authority(self, api, staff):
        self._enabled(api)
        api.one("SELECT 1 FROM grants WHERE actor=? AND practice=? AND office=? "
                "AND capability='review_representation'", staff, self.practice, self.office)

    def approve(self, api, staff, receipt, *, evidence, scheduling, expires):
        """Approve a single matched receipt using an independent practice decision."""
        self._authority(api, staff)
        _references(receipt, evidence)
        require(type(scheduling) is bool and type(expires) is int and api.now < expires <= 253402300799)
        row = api.one("SELECT * FROM family_intake WHERE receipt=? AND practice=? AND office=? "
                      "AND withdrawn IS NULL AND reviewed<=? AND receipt NOT IN (SELECT receipt FROM retired_matches)",
                      receipt, self.practice, self.office, api.now)
        person = api.patient(row["patient"])
        require((person["practice"], person["office"]) == (self.practice, self.office))
        proof = digest(evidence)
        prior = api.sql("SELECT * FROM family_access WHERE receipt=?", receipt).fetchone()
        if prior:
            require(prior["revoked"] is None and prior["issued"] <= api.now)
            require((staff, proof, scheduling, expires) ==
                    (prior["reviewer"], prior["proof"], prior["scheduling"], prior["expires"]))
            return prior["id"]

        relationship = json.loads(row["form"])["relationship"]
        require(not api.sql("SELECT 1 FROM family_intake WHERE receipt=? OR proof=? OR submission=? "
                            "UNION ALL SELECT 1 FROM invites WHERE id=? OR secret=?",
                            evidence, proof, proof, evidence, proof).fetchone())
        require(not api.sql("SELECT 1 FROM family_access WHERE practice=? AND proof=?",
                            self.practice, proof).fetchone())
        require(not api.sql("SELECT 1 FROM family_access WHERE practice=? AND actor=? AND revoked IS NULL "
                            "AND expires>? AND (patient=? OR (relationship='self' AND ?='self'))",
                            self.practice, row["actor"], api.now, row["patient"], relationship).fetchone())
        grant = opaque()
        api.sql("INSERT INTO family_access(id,receipt,practice,office,actor,patient,relationship,reviewer,"
                "proof,scheduling,issued,expires) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                grant, receipt, self.practice, self.office, row["actor"], row["patient"], relationship,
                staff, proof, int(scheduling), api.now, expires)
        api.audit(staff, row["patient"], "representation", "approved")
        return grant

    def revoke(self, api, staff, grant):
        self._authority(api, staff)
        row = api.one("SELECT patient,revoked FROM family_access WHERE practice=? AND office=? AND id=?",
                      self.practice, self.office, grant)
        if row["revoked"] is None:
            api.sql("UPDATE family_access SET revoked=?,closed_by=? WHERE id=?", api.now, staff, grant)
            api.audit(staff, row["patient"], "representation", "revoked")

    def withdraw_registration(self, api, principal, receipt):
        """Withdraw one personal registration before a representation decision."""
        self._enabled(api)
        actor = api.identity_key(principal)
        row = api.one("SELECT withdrawn FROM family_intake WHERE receipt=? AND practice=? AND office=? "
                      "AND actor=? AND purpose='register' AND NOT EXISTS "
                      "(SELECT 1 FROM family_access WHERE receipt=?)",
                      receipt, self.practice, self.office, actor, receipt)
        if row["withdrawn"] is None:
            api.sql("UPDATE family_intake SET withdrawn=? WHERE receipt=?", api.now, receipt)
            api.audit(actor, None, "registration", "withdrawn")

    def session(self, accounts, principal, command, connection):
        return FamilySession(accounts, self, principal, command, connection)


class FamilySession(PortalSession):
    """Keep existing staff and site memberships. Patient rights come only from SQL."""

    def __init__(self, accounts, access, principal, command, connection):
        with command() as api:
            super().__init__(accounts, api.identity_key(principal), verified=True)
        self._access, self._principal = access, principal
        self._command, self._connection = command, connection

    def _submit(self, practice, purpose, submission_id, forms):
        require(practice == self._access.practice)
        if not all(type(form) is FamilyForm for form in forms):
            require(not any(isinstance(form, FamilyForm) for form in forms))
            forms = family_forms(forms)
        with self._command() as api, self._store._lock:
            self._check_session()
            require(api.identity_key(self._principal) == self._actor)
            return self._access.submit(api, self._principal, submission_id, forms, purpose=purpose)

    def withdraw_registration(self, receipt):
        with self._command() as api, self._store._lock:
            self._check_session()
            require(api.identity_key(self._principal) == self._actor)
            self._access.withdraw_registration(api, self._principal, receipt)

    def _patients(self):
        # Use the owner clock even if the in-memory staff clock differs.
        with self._connection() as db:
            rows = _active_patients(db, self._actor)
        return tuple((Grant(r["id"], r["practice"], "patient", r["patient"], None, r["relationship"],
                            frozenset(("view", "schedule") if r["scheduling"] else ("view",)),
                            datetime.fromtimestamp(r["expires"], timezone.utc)), r["display"]) for r in rows)

    def _accounts(self, now):
        other = tuple(g for g in super()._accounts(now) if g.kind != "patient")
        return tuple(grant for grant, _ in self._patients()) + other

    def patient_panel(self):
        """Render the patient section of the host's protected My Accounts form."""
        with self._store._lock:
            self._check_session()
            buttons = []
            for grant, name in self._patients():
                role = "Self" if grant.relationship == "self" else "Dependent"
                rights = "Scheduling available" if "schedule" in grant.operations else "View only"
                buttons.append(f'<button type="submit" name="account" value="{text(grant.id)}">'
                               f'{text(name)} · {text(grant.practice)} · {role} · {rights}</button>')
            return '<section><h2>Patients</h2>' + "".join(buttons) + (
                '<button type="submit" name="add" value="patient">Add patient</button></section>')
