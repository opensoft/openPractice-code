"""Bind a completed Practice Setup to a stable registry practice and office."""

from dataclasses import dataclass
from hashlib import sha256
import json
from unicodedata import normalize

import frappe


SETUP = "OpenPractice Practice Setup"
PRACTICE = "Registry Practice"
OFFICE = "Registry Office"
SESSION_LOCATION = "Registry Session Location"
ORGANIZATION = "Registry Party"
CONNECTED = "Company connected"


class PracticeBindingError(RuntimeError):
    """The saved setup link cannot be reconciled with its registry scope."""


@dataclass(frozen=True, slots=True)
class PracticeScope:
    practice_id: str
    office_id: str


def _insert(doctype, **fields):
    return frappe.get_doc({"doctype": doctype, **fields}).insert(ignore_permissions=True).name


def _ensure_primary_clinic(setup_name, office):
    fields = {"office": office, "setup_source": setup_name}
    if not frappe.db.get_value(SESSION_LOCATION, fields, "name", for_update=True):
        _insert(SESSION_LOCATION, **fields)


def bind_completed_setup(setup_name: str) -> PracticeScope | None:
    """Bind stored setup under its row lock in the caller's transaction."""
    source = frappe.db.get_value(
        SETUP, setup_name,
        ("modified", "connection_status", "openhr_company", "openhr_site",
         "office_name", "office_address", "legal_entity_name"),
        as_dict=True, for_update=True,
    )
    if not source or source.connection_status != CONNECTED or not all((
        source.openhr_site, source.openhr_company, source.office_name,
        source.office_address, source.legal_entity_name,
    )):
        return None

    revision = str(source.modified)
    existing = frappe.db.get_value(
        PRACTICE, {"setup_source": setup_name},
        ("name", "primary_office", "organization_party", "setup_source_revision"),
        as_dict=True, for_update=True,
    )
    if existing:
        if (
            not existing.primary_office or not existing.organization_party
            or not frappe.db.get_value(
                OFFICE, {"name": existing.primary_office, "practice": existing.name}, "name",
                for_update=True,
            )
            or not frappe.db.get_value(
                ORGANIZATION,
                {"name": existing.organization_party, "practice": existing.name, "kind": "organization"},
                "name", for_update=True,
            )
        ):
            raise PracticeBindingError("The registry practice setup binding is inconsistent.")
        if existing.setup_source_revision != revision:
            frappe.db.set_value(PRACTICE, existing.name, "setup_source_revision", revision)
        _ensure_primary_clinic(setup_name, existing.primary_office)
        return PracticeScope(existing.name, existing.primary_office)

    practice = _insert(PRACTICE, setup_source=setup_name, setup_source_revision=revision)
    name = source.legal_entity_name
    match_name = normalize("NFC", " ".join(name.casefold().split()))
    organization = _insert(
        ORGANIZATION, practice=practice, kind="organization",
        legal_name_json=json.dumps({"single": name}, ensure_ascii=False),
        legal_name_key=sha256(match_name.encode()).hexdigest(),
    )
    office = _insert(OFFICE, practice=practice)
    frappe.db.set_value(PRACTICE, practice, {"organization_party": organization, "primary_office": office})
    _ensure_primary_clinic(setup_name, office)
    return PracticeScope(practice, office)


def on_setup_update(doc, method=None):
    """Bind future completed setups through the existing onboarding save."""
    if doc.connection_status == CONNECTED:
        bind_completed_setup(doc.name)
