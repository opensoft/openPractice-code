"""Offline, single-practice recovery rehearsal for the synthetic clinical journal.

The trusted source has one connection and no other writers. Invalidate the
checkpoint before resuming that connection. No peer or site is enabled here.
"""

from hashlib import sha256
import hmac
import sqlite3
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken

from open_practice.charting import CONTRACT
from open_practice.clinical_handoff import SCHEMA_SHA256
from open_practice.registry.context import RegistryActor
from clinical_changes_fixture import ClinicalJournal
from test_recovery import audit, recovery


_ACTION = "synthetic_clinical_backup"


def _binding(tokens, practice, image):
    return tokens.fingerprint("clinical_restore", [
        practice, CONTRACT, "1.0", SCHEMA_SHA256, sha256(image).hexdigest(),
    ])


def _operator(practice, operator, expected):
    site = audit.frappe
    if (not recovery.is_serving() or getattr(site.local, "request", None) is not None
            or getattr(site.local, "job", None) is not None):
        raise recovery.RecoveryUnavailable("Only the offline source can capture an archive.")
    if recovery._trusted_checkpoint(practice, **expected) != audit.verified_checkpoint(practice):
        raise recovery.RecoveryUnavailable("Registry source checkpoint changed.")
    party = site.db.get_value(
        "Registry Roster Binding", {"name": operator, "practice": practice, "active": 1, "actor_kind": "human"},
        "party_id", for_update=True,
    )
    if not party:
        raise recovery.RecoveryUnavailable("Unknown source operator.")
    return RegistryActor(operator, party, "site_operator", practice, None)


def checkpoint(journal, practice, operator, expected, key):
    """Return only encrypted bytes and the separately published registry head."""
    try:
        if journal.db.execute("PRAGMA query_only").fetchone()[0]:
            raise recovery.RecoveryUnavailable("The source is already sealed.")
        with journal.transaction():
            actor = _operator(practice, operator, expected)
            practices = journal.db.execute(
                "SELECT practice_id FROM approvals UNION SELECT practice FROM staff "
                "UNION SELECT practice FROM clinical_events UNION SELECT practice FROM mismatches "
                "UNION SELECT practice FROM counts"
            )
            if {row[0] for row in practices} != {practice}:
                raise recovery.RecoveryUnavailable("Unexpected journal scope.")
            image = Fernet(key).encrypt(journal.db.serialize())
            event_id = audit._append_event(
                actor, _ACTION, uuid4().hex, [], None, {}, source="site_operator",
                proof={"archive": _binding(journal.tokens, practice, image)},
            )
            # Keep even an uncertain publication closed until reconciliation.
            journal.db.execute("PRAGMA query_only=ON")
            audit.commit_and_anchor(practice)
            sequence, digest = audit.verified_checkpoint(practice)
            coordinate = {"expected_sequence": sequence, "expected_digest": digest}
            if _archive_event(practice, coordinate)["event_id"] != event_id:
                raise recovery.RecoveryUnavailable("Archive confirmation changed before publication.")
            journal.archive_seal = (journal.db, practice, event_id)
            return image, coordinate
    finally:
        audit.frappe.db.rollback()


def resume_source(journal, practice, operator, expected):
    """Invalidate the previous archive in the outside trail before any new write."""
    try:
        actor = _operator(practice, operator, expected)
        if not journal.db.execute("PRAGMA query_only").fetchone()[0]:
            raise recovery.RecoveryUnavailable("Expected a sealed source.")
        event = _archive_event(practice, expected)
        if getattr(journal, "archive_seal", None) != (journal.db, practice, event["event_id"]):
            raise recovery.RecoveryUnavailable("The checkpoint belongs to a different source.")
        audit._append_event(actor, "synthetic_clinical_resume", uuid4().hex, [], None, {}, source="site_operator")
        audit.commit_and_anchor(practice)
        journal.db.execute("PRAGMA query_only=OFF")
        del journal.archive_seal
    finally:
        audit.frappe.db.rollback()


def _archive_event(practice, head):
    current = audit._event_rows(practice, last=True)
    if not current:
        raise recovery.RecoveryUnavailable("Missing clinical checkpoint.")
    event = audit._verify_event(practice, current[0], head["expected_sequence"])
    if event["action"] != _ACTION or event["source"] != "site_operator":
        raise recovery.RecoveryUnavailable("The clinical archive is no longer current.")
    return event


def restore(practice, head, image, key, tokens, channels):
    """Never return a receiver until the registry and exact archive agree.

    Install the authenticated bytes into a private in-memory copy. Take current
    delivery authority from the caller, never from the backup.
    """
    journal = ClinicalJournal(":memory:", tokens, channels)
    try:
        with recovery._verified_recovery({practice: head}):
            event = _archive_event(practice, head)
            if type(image) is not bytes or not hmac.compare_digest(event["archive"], _binding(tokens, practice, image)):
                raise recovery.RecoveryUnavailable("Clinical archive differs from the signed checkpoint.")
            journal.db.deserialize(Fernet(key).decrypt(image))
            if journal.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise recovery.RecoveryUnavailable("Damaged clinical archive.")
            # Deserialization replaces even the tables created by the constructor.
            journal.install_retirement_table()
        return journal
    except (InvalidToken, sqlite3.Error):
        journal.db.close()
        raise recovery.RecoveryUnavailable("Clinical archive verification failed.") from None
    except BaseException:
        journal.db.close()
        raise
