"""Synthetic install, MariaDB and HTTP acceptance on the disposable registry bench."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import sys
from time import monotonic, sleep, time
from unittest.mock import patch
import warnings
from urllib.error import HTTPError
from urllib.parse import quote, unquote_plus, urlparse
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)


FIXTURE_MANIFEST_PATH = Path(os.environ.get(
    "REGISTRY_BENCH_FIXTURE_MANIFEST", Path(__file__).with_name("fixtures") / "standalone.json",
))
SEED_USER_FAMILY = "Registry Demo"
BROWSER_PATIENT_GIVEN = "Synthetic Juniper"
BROWSER_PATIENT_FAMILY = "Synthetic Fieldmark"
BROWSER_PATIENT_NAME = f"{BROWSER_PATIENT_GIVEN} {BROWSER_PATIENT_FAMILY}"
BROWSER_PATIENT_PREFERRED = "Synthetic Preferred"
BROWSER_PATIENT_BIRTH_DATE = "1990-12-12"
BROWSER_PATIENT_EMAIL = "synthetic.old@registry.test"
BROWSER_PATIENT_REVISED_EMAIL = "synthetic.new@registry.test"
BROWSER_PATIENT_ORIGINAL_MEMBER_ID = "SYNTHETIC-ORIGINAL"
BROWSER_PATIENT_MEMBER_ID = "SYNTHETIC-CORRECTED"
BROWSER_PATIENT_CONFLICT_MEMBER_ID = "SYNTHETIC-OVERLAP"
BROWSER_PATIENT_SCHEDULED_MEMBER_ID = "SYNTHETIC-SCHEDULED"
BROWSER_PATIENT_FUTURE_MEMBER_ID = "SYNTHETIC-FUTURE"


# Format-constrained synthetic identifiers for isolated 837P coverage tests only.
# The first matches the synthetic CSV. Neither establishes payer test approval.
# Public CMS format examples only. See fixture-provenance.md.
SYNTHETIC_ROSTER_MBI = "1EG4TE5MK73"
SYNTHETIC_CORRECTED_MBI = "1EG4TE5MK72"


def check_browser_patient_fixture():
    """Validate split fields before seeding. Never echo rejected patient values."""
    groups = (
        (r"Synthetic [A-Za-z][A-Za-z ]{0,79}",
         (BROWSER_PATIENT_GIVEN, BROWSER_PATIENT_FAMILY, BROWSER_PATIENT_PREFERRED)),
        (r"synthetic\.[a-z0-9][a-z0-9.-]*@registry\.test",
         (BROWSER_PATIENT_EMAIL, BROWSER_PATIENT_REVISED_EMAIL)),
        (r"SYNTHETIC-[A-Z0-9]+(?:-[A-Z0-9]+)*",
         (BROWSER_PATIENT_ORIGINAL_MEMBER_ID, BROWSER_PATIENT_MEMBER_ID, BROWSER_PATIENT_CONFLICT_MEMBER_ID,
          BROWSER_PATIENT_SCHEDULED_MEMBER_ID, BROWSER_PATIENT_FUTURE_MEMBER_ID)),
    )
    for pattern, values in groups:
        if not all(isinstance(value, str) and re.fullmatch(pattern, value) for value in values):
            raise ValueError("Browser patient fields must be marked synthetic.")
        if len(set(values)) != len(values):
            raise ValueError("Browser patient fixture values must be distinct.")


def check_fixture_actor(email):
    if not isinstance(email, str) or not re.fullmatch(r"synthetic\.[a-z0-9][a-z0-9.-]*@registry\.test", email):
        raise ValueError("Registry fixture actors must use reserved registry.test addresses.")


def load_fixture_manifest(path):
    def unique_fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Registry fixture has duplicate fields.")
        return result

    def fields(record, expected):
        if not isinstance(record, dict) or record.keys() != expected:
            raise ValueError("Registry fixture has missing or unexpected fields.")

    def matches(pattern, values):
        return all(isinstance(value, str) and re.fullmatch(pattern, value) for value in values)

    manifest = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    fields(manifest, {"practices", "dates", "audit", "dependencies"})
    practices = manifest["practices"]
    if not isinstance(practices, list) or len(practices) != 2:
        raise ValueError("Registry fixture requires two distinct practices.")
    scoped_fields = {"practice", "office", "roster_binding", "party", "grant"}
    for practice in practices:
        fields(practice, scoped_fields | {"user"})
    users = [practice["user"] for practice in practices]
    for email in users:
        check_fixture_actor(email)

    dependencies = manifest["dependencies"]
    fields(dependencies, {"payer_party", "openhr_site", "openhr_company", "lifetime_overrides"})
    ids = [practice[field] for practice in practices for field in scoped_fields]
    ids.extend((dependencies["payer_party"], dependencies["openhr_site"]))
    if not matches(r"synthetic-[a-z0-9]+(?:-[a-z0-9]+)*", ids):
        raise ValueError("Registry fixture references must be opaque synthetic IDs.")
    if len(set(ids + users)) != len(ids + users):
        raise ValueError("Registry fixture scope IDs and actors must be distinct.")

    dates = manifest["dates"]
    fields(dates, {"birth_date", "corrected_birth_date", "expired_evidence", "valid_evidence"})
    try:
        parsed = {key: date.fromisoformat(value) for key, value in dates.items()}
    except (TypeError, ValueError):
        raise ValueError("Registry fixture requires valid ISO dates.") from None
    if any(parsed[key].isoformat() != value for key, value in dates.items()):
        raise ValueError("Registry fixture requires valid ISO dates.")
    if not (parsed["birth_date"] < parsed["corrected_birth_date"] < parsed["expired_evidence"]
            < parsed["valid_evidence"]):
        raise ValueError("Registry fixture dates must be in chronological order.")

    audit = manifest["audit"]
    fields(audit, {"patient_name", "before_preferred_name", "after_preferred_name"})
    if not matches(r"Synthetic [A-Za-z][A-Za-z ]{0,79}", [*audit.values(), dependencies["openhr_company"]]):
        raise ValueError("Registry fixture audit and Company values must use synthetic display names.")
    if audit["before_preferred_name"] == audit["after_preferred_name"]:
        raise ValueError("Registry fixture audit values must describe a change.")
    if dependencies["lifetime_overrides"] != {
        "seed-historical-ehr": {"ehr_historical_link": "present"},
        "seed-unknown-lifetime": {"audit_hold": "unknown"},
    }:
        raise ValueError("Registry fixture lifetime cases must exercise historical and unknown evidence.")
    return manifest


check_browser_patient_fixture()
FIXTURES = load_fixture_manifest(FIXTURE_MANIFEST_PATH)
FIXTURE_PRACTICE_A, FIXTURE_PRACTICE_B = FIXTURES["practices"]

SITE = "registry.localhost"
RECOVERY_SITE = "registry-recovery.localhost"
UPGRADE_SITE = "practicelab.localhost"
REGISTRAR = FIXTURE_PRACTICE_A["user"]
AUTHORITY_STAFF = "synthetic.own-coverage@registry.test"
AUTHORITY_OFFICE = "synthetic-own-coverage-office"
AUTHORITY_PATIENT = "synthetic-own-coverage-patient"
AUTHORITY_PARTY = "synthetic-own-coverage-party"
AUTHORITY_ROSTER = "synthetic-own-coverage-roster"
AUTHORITY_PEER_GRANT = "synthetic-own-coverage-peer-grant"
AUTHORITY_GUARANTOR_REVIEWER = "synthetic.guarantor-reviewer@registry.test"
AUTHORITY_GUARANTOR_ROSTER = "synthetic-own-guarantor-reviewer-roster"
AUTHORITY_GUARANTOR_GRANT = "synthetic-own-guarantor-peer-grant"
AUTHORITY_DEPENDENT = "synthetic-own-guarantor-dependent"
AUTHORITY_ACCOUNTANT = "synthetic-outside-accountant"
AUTHORITY_ACCOUNTANT_PARTY = "synthetic-outside-accountant-party"
AUTHORITY_NOTICE_GRANT = "synthetic-own-coverage-accountant-grant"
AUTHORITY_STAFF_GRANT = "synthetic-conflicting-accountant-role"
OWNER_BROWSER_PARTY = "synthetic-browser-owner-party"
OWNER_CORRECTION_PARTY = "synthetic-correction-owner-party"
OWNER_MANAGER_PARTY = "synthetic-registered-practice-actor"
OWNER_SOLE_PARTY = "synthetic-sole-owner-party"
OWNER_SOLE_ROSTER = "synthetic-sole-owner-roster"
OWNER_OTHER_PARTY = "synthetic-other-owner-party"
OWNER_OTHER_ROSTER = "synthetic-other-owner-roster"
OWNER_OTHER_GRANT = "synthetic-other-owner-grant"
OWNER_WRITE = "practice.owner.update"
OWNER_REVIEW = "practice.owner.review"
OWNER_ACCOUNTANT = "synthetic-owner-fresh-accountant"
OWNER_ACCOUNTANT_GRANT = "synthetic-owner-fresh-accountant-review"
RACE_REGISTRAR = "synthetic.concurrent-registrar@registry.test"
OTHER_REGISTRAR = FIXTURE_PRACTICE_B["user"]
OFFICE_REGISTRAR = "synthetic.office-registrar@registry.test"
GUARANTOR_READER = "synthetic.guarantor-reader@registry.test"
SETUP_ONLY = "synthetic.setup@registry.test"
SYSTEM_MANAGER = "synthetic.system-manager@registry.test"
SETUP_ROLE = "OpenPractice Practice Administrator"
DESK_ONLY = "synthetic.desk-only@registry.test"
PRACTICE_A = FIXTURE_PRACTICE_A["practice"]
PRACTICE_B = FIXTURE_PRACTICE_B["practice"]
OFFICE_A = FIXTURE_PRACTICE_A["office"]
OFFICE_REVOKED = "synthetic-qa-office-revoked"
OFFICE_B = FIXTURE_PRACTICE_B["office"]
BINDING_A = FIXTURE_PRACTICE_A["roster_binding"]
RACE_BINDING = "synthetic-qa-concurrent-binding"
BINDING_B = FIXTURE_PRACTICE_B["roster_binding"]
OFFICE_BINDING = "synthetic-qa-office-binding"
GRANT_A = FIXTURE_PRACTICE_A["grant"]
GRANT_REVOKED = "synthetic-qa-grant-revoked"
GRANT_B = FIXTURE_PRACTICE_B["grant"]
CAPABILITY = "patient.read"
ROLE = "registrar"
APP_NAME = "open_practice"
LEGACY_SETUP = "synthetic-legacy-practice-setup"
FUTURE_SETUP = "synthetic-future-practice-setup"
SCOPE_OFFICE = "Synthetic primary office"
SCOPE_ADDRESS = "1 Synthetic Way"
SCOPE_ENTITY = "Synthetic Binding Practice LLC"
FUTURE_SCOPE_ENTITY = "Synthetic Owner Review Practice LLC"
SCOPE_SITE = FIXTURES["dependencies"]["openhr_site"]
SCOPE_COMPANY = FIXTURES["dependencies"]["openhr_company"]
BOUND_SCOPE_FILE = Path(__file__).with_name("registry-bound-scope.json")
OWNER_SCOPE_FILE = Path(__file__).with_name("registry-owner-scope.json")
PROBE_MODULE = f"{APP_NAME}.registry._bench_acceptance"
REGISTRY_API = f"/api/method/{APP_NAME}.registry.api.v1"
SYNTHETIC_NAME = {"single": "Synthetic Ada Évidence"}
SYNTHETIC_DOB = FIXTURES["dates"]["birth_date"]
SYNTHETIC_CORRECTED_DOB = FIXTURES["dates"]["corrected_birth_date"]
PAGED_NAME = {"single": "Synthetic Paginated Identity"}
PAGED_BIRTH = "1993-02-08"
PAGED_PATIENT = "synthetic-page-patient-"
PAGED_PARTY = "synthetic-page-party-"
SYNTHETIC_PAYER = FIXTURES["dependencies"]["payer_party"]
SCOPE_PAYER = "synthetic-bound-practice-payer"
GUARANTOR = "synthetic-bound-guarantor"
GUARANTOR_ASSIGNMENT = "synthetic-bound-guarantor-assignment"
GUARANTOR_ACCOUNT = "synthetic-bound-guarantor-account"
GUARANTOR_CHILD = "synthetic-bound-guarantor-child"
GUARANTOR_NAME = {"single": "Synthetic Existing Guarantor"}
GUARANTOR_VERIFIER = "synthetic-bound-registry-guarantor-verifier"
LINKED_GUARANTOR = "synthetic-linked-role-guarantor"
LINKED_NAME = {"single": "Synthetic Linked Role Guarantor"}
LINK_RACE_PARTY = "synthetic-link-race-guarantor"
LINK_RACE_NAME = {"single": "Synthetic Identity Link Race Guarantor"}
BROWSER_REVIEW_NAME = {"single": "Synthetic Identity Review Jordan"}
BROWSER_REVIEW_PATIENT = "synthetic-browser-identity-patient"
BROWSER_REVIEW_GUARANTOR = "synthetic-browser-identity-guarantor"
MISTAKEN_FIRST = "synthetic-distinct-first"
MISTAKEN_SECOND = "synthetic-distinct-second"
DUPLICATE_RECORD = "synthetic-retirement-duplicate"
STAYING_RECORD = "synthetic-retirement-staying"
STAYING_EHR_TARGET = "OC-PATIENT-000001"
RETIREMENT_MONDAY = "2025-06-02"
FOLLOWUP_WEDNESDAY = "2025-06-04"
BROWSER_DUPLICATE_RECORD = "synthetic-browser-retirement-duplicate"
BROWSER_STAYING_RECORD = "synthetic-browser-retirement-staying"
BROWSER_DUPLICATE_NAME = "Synthetic Browser Duplicate"
BROWSER_STAYING_NAME = "Synthetic Browser Staying"
BROWSER_LIFECYCLE_PREFIX = "Synthetic Browser Lifecycle"
VISIT_DUPLICATE = "synthetic-visit-duplicate"
VISIT_STAYING = "synthetic-visit-staying"
BOOKED_DUPLICATE = "synthetic-booked-duplicate"
BOOKED_STAYING = "synthetic-booked-staying"
BOOKED_DUPLICATE_NAME = "Synthetic Booked Duplicate"
BOOKED_STAYING_NAME = "Synthetic Booked Staying"
BOUNDARY_LEFT = "synthetic-boundary-left"
BOUNDARY_RIGHT = "synthetic-boundary-right"
SOLO_RETIREMENT_RECORD = "synthetic-retirement-solo-duplicate"
SOLO_STAYING_RECORD = "synthetic-retirement-solo-staying"
RETIREMENT_ACCOUNTANT_USER = "synthetic.retirement-accountant@registry.test"
RETIREMENT_ACCOUNTANT = "synthetic-retirement-accountant"
LINK_REVIEW_GRANT = "patient.identity.link"
LINKED_STAFF_ROSTER = "synthetic-linked-identity-staff"
LINKED_POLICY = "synthetic-linked-roster-policy"
SAFE_STAFF_PARTY = "synthetic-safeguards-staff-party"
SAFE_OFFICE = "synthetic-safeguards-office"
SAFE_PATIENT_PARTY = "synthetic-safeguards-patient-party"
SAFE_PATIENT = "synthetic-safeguards-patient"
SAFE_SUBJECT_USER = "synthetic.linked-subject@registry.test"
SAFE_SUBJECT_ROSTER = "synthetic-safeguards-patient-roster"
SAFE_GUARANTOR = "synthetic-safeguards-guarantor"
SAFE_CHILD = "synthetic-safeguards-child"
GUARANTOR_READER_BINDING = "synthetic-bound-guarantor-reader"
OTHER_GUARANTOR_OFFICE = "synthetic-bound-other-guarantor-office"


def read_password():
    password = os.environ.get("REGISTRY_TEST_PASSWORD")
    if not password:
        raise RuntimeError("Disposable fixture password was not provided.")
    return password


def credentials(password):
    return tuple(
        hashlib.sha256(f"registry-fixture:{purpose}:{password}".encode()).hexdigest()[:15]
        for purpose in ("key", "secret")
    )


def insert_fixture(frappe, doctype, name, **fields):
    return frappe.get_doc({"doctype": doctype, **fields}).insert(
        ignore_permissions=True, set_name=name
    )


def seed_user(frappe, email, password, *, role=None, api_token=False):
    from frappe.utils.password import update_password

    # The upgrade and recovery fixtures also seed actors outside the manifest.
    check_fixture_actor(email)
    fields = {
        "email": email,
        "first_name": "Synthetic",
        "last_name": SEED_USER_FAMILY,
        "enabled": 1,
        "send_welcome_email": 0,
    }
    if role:
        fields["roles"] = [{"role": role}]
    if api_token:
        fields["api_key"], fields["api_secret"] = credentials(password)
    user = frappe.get_doc({"doctype": "User", **fields}).insert(ignore_permissions=True)
    update_password(user.name, password)


def require_disposable_site(frappe, *, allow_recovery=False):
    permitted = (SITE, RECOVERY_SITE) if allow_recovery else (SITE,)
    if frappe.local.site not in permitted or frappe.conf.get("registry_bench_acceptance") != 1:
        raise frappe.PermissionError("Registry acceptance fixture is disabled on this site.")


def verify_registry_schema(frappe):
    leading_indexes = {
        "Registry Practice": {"setup_source"},
        "Registry Office": {"practice"},
        "Registry Party": {"practice", "legal_name_key", "birth_date"},
        "Registry Roster Binding": {"practice", "user"},
        "Registry Staff Grant": {"roster_binding"},
        "Registry Audit Event": {"practice", "sequence"},
        "Registry Own Record Review": {"practice"},
        "Registry Boundary Intent": {"practice", "patient"},
    }
    installed = frappe.get_all("DocType", filters={"module": "Open Practice", "name": ["like", "Registry %"]},
                               pluck="name")
    assert leading_indexes.keys() <= set(installed)
    for doctype in installed:
        meta = frappe.get_meta(doctype)
        assert not (meta.permissions or meta.allow_import or meta.get("allow_guest_to_view")), (
            f"{doctype} unexpectedly enables direct registry access."
        )
    indexes = set(frappe.db.sql(
        "SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND SEQ_IN_INDEX = 1"
    ))
    missing = {(doctype, field) for doctype, fields in leading_indexes.items() for field in fields
               if (f"tab{doctype}", field) not in indexes}
    assert not missing, f"Missing registry lookup indexes: {sorted(missing)}"
    print("PASS: Installed registry schema preserves lookup indexes and private DocType defaults")


RENDERER = "synthetic-rendering-clinician"


def seed_clinician(frappe, practice, roster=RENDERER):
    user = f"synthetic.{roster}@registry.test"
    seed_user(frappe, user, read_password())
    party = roster + "-party"
    seed_staff_party(frappe, practice, party, "Synthetic Visit Clinician")
    insert_fixture(frappe, "Registry Roster Binding", roster, practice=practice,
                   user=user, party_id=party, actor_kind="human", is_clinician=1, active=1)


def seed_staff_party(frappe, practice, party, label, *, birth_date=None):
    from open_practice.registry.patients import parse_party_name

    person = parse_party_name({"single": label})
    insert_fixture(
        frappe, "Registry Party", party, practice=practice, kind="person",
        legal_name_json=json.dumps(person["legal_name"]), legal_name_key=person["match_key"],
        birth_date=birth_date,
    )


def verify_nonhuman_roster(frappe, must_deny):
    """PR-15 checks the registry boundary on the disposable site only."""
    doctype = "Registry Roster Binding"
    parties = set(frappe.get_all("Registry Party", pluck="name"))
    frappe.db.savepoint("synthetic_roster")
    try:
        human = frappe.get_doc(doctype, BINDING_A)
        original = human.party_id
        human.party_id = original.swapcase()
        assert human.party_id != original
        try:
            human.save(ignore_permissions=True)
        except frappe.ValidationError as error:
            assert "person in this practice" in str(error)
        else:
            raise AssertionError("A differently spelled ID could bypass own-record review.")
        assert frappe.get_doc(doctype, BINDING_A).party_id == original

        # Use existing unbound logins so rollback leaves no User after-commit work.
        for kind, user in (("agent", SETUP_ONLY), ("integration", DESK_ONLY)):
            assert not frappe.db.exists(doctype, {"practice": PRACTICE_A, "user": user})
            name = f"synthetic-{kind}-binding"
            insert_fixture(
                frappe, doctype, name, user=user, practice=PRACTICE_A, actor_kind=kind,
                sponsor_roster=BINDING_A, active=1,
            )
            entry = frappe.get_doc(doctype, name)
            assert entry.actor_kind == kind and not entry.party_id and entry.sponsor_roster == BINDING_A
            assert set(frappe.get_all("Registry Party", pluck="name")) == parties
            insert_fixture(
                frappe, "Registry Staff Grant", f"{name}-grant", roster_binding=name,
                role=ROLE, capability=CAPABILITY, office=OFFICE_A, active=1,
            )
            must_deny(f"{kind} using a human staff grant", user=user)
            entry.is_clinician = 1
            try:
                entry.save(ignore_permissions=True)
            except frappe.ValidationError as error:
                assert "named human roster entry" in str(error)
                # A failed save advances the document's in-memory modification time.
                entry = frappe.get_doc(doctype, name)
                assert not entry.is_clinician
            else:
                raise AssertionError("Nonhuman clinician designation accepted")
            entry.party_id = FIXTURE_PRACTICE_A["party"]
            try:
                entry.save(ignore_permissions=True)
            except frappe.ValidationError as error:
                assert "cannot reference a party" in str(error)
            else:
                raise AssertionError("A nonhuman binding borrowed a human party.")
            assert not frappe.get_doc(doctype, name).party_id
    finally:
        frappe.db.rollback(save_point="synthetic_roster")
    print("PASS: Agent and integration bindings created no parties and could not use staff grants")


def seed(site, sites_path, idle_expiry):
    """Use real Frappe document validation and the running site database."""
    import frappe

    from open_practice.registry.audit import initialize_practice_anchor
    from open_practice.registry.patients import parse_identity
    from open_practice.registry.context import RegistryAccessDenied
    from open_practice.registry.frappe_context import resolve_staff_actor

    password = read_password()
    frappe.init(site=site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    frappe.set_user("Administrator")
    try:
        require_disposable_site(frappe)
        assert set(frappe.get_installed_apps()) == {"frappe", APP_NAME}
        verify_registry_schema(frappe)
        assert not frappe.conf.get("ignore_csrf")
        set_disposable_idle_expiry(frappe, idle_expiry)
        assert frappe.db.exists("Role", SETUP_ROLE)
        assert frappe.db.exists("OpenPractice Desk Patient", "demo-01")
        assert frappe.db.exists("OpenPractice Desk Facility", "clinic")
        seed_user(frappe, REGISTRAR, password, api_token=True)
        seed_user(frappe, AUTHORITY_STAFF, password)
        seed_user(frappe, AUTHORITY_GUARANTOR_REVIEWER, password)
        seed_user(frappe, SAFE_SUBJECT_USER, password)
        seed_user(frappe, RACE_REGISTRAR, password)
        seed_user(frappe, OTHER_REGISTRAR, password)
        seed_user(frappe, OFFICE_REGISTRAR, password)
        seed_user(frappe, GUARANTOR_READER, password)
        seed_user(frappe, RETIREMENT_ACCOUNTANT_USER, password)
        seed_user(frappe, SETUP_ONLY, password, role=SETUP_ROLE)
        seed_user(frappe, SYSTEM_MANAGER, password, role="System Manager")
        seed_user(frappe, DESK_ONLY, password, role="OpenPractice Scheduler")
        assert SETUP_ROLE in frappe.get_roles(SETUP_ONLY)
        assert "System Manager" in frappe.get_roles(SYSTEM_MANAGER)

        for practice in (PRACTICE_A, PRACTICE_B):
            insert_fixture(frappe, "Registry Practice", practice, active=1)
        for office, practice in (
            (OFFICE_A, PRACTICE_A),
            (OFFICE_REVOKED, PRACTICE_A),
            (OFFICE_B, PRACTICE_B),
        ):
            insert_fixture(frappe, "Registry Office", office, practice=practice, active=1)
        for binding, user, practice, party_id in (
            (BINDING_A, REGISTRAR, PRACTICE_A, FIXTURE_PRACTICE_A["party"]),
            (RACE_BINDING, RACE_REGISTRAR, PRACTICE_A, "synthetic-qa-concurrent-party"),
            (BINDING_B, OTHER_REGISTRAR, PRACTICE_B, FIXTURE_PRACTICE_B["party"]),
            (OFFICE_BINDING, OFFICE_REGISTRAR, PRACTICE_A, "synthetic-qa-office-party"),
        ):
            seed_staff_party(frappe, practice, party_id, f"Synthetic Staff {binding}")
            insert_fixture(
                frappe,
                "Registry Roster Binding",
                binding,
                user=user,
                practice=practice,
                party_id=party_id,
                actor_kind="human",
                active=1,
            )
        for grant, binding, office in (
            (GRANT_A, BINDING_A, OFFICE_A),
            (GRANT_REVOKED, BINDING_A, OFFICE_REVOKED),
            (GRANT_B, BINDING_B, OFFICE_B),
        ):
            insert_fixture(
                frappe,
                "Registry Staff Grant",
                grant,
                roster_binding=binding,
                role=ROLE,
                capability=CAPABILITY,
                office=office,
                active=1,
            )
        for grant, binding, office in (
            (GRANT_A, BINDING_A, OFFICE_A),
            (GRANT_B, BINDING_B, OFFICE_B),
        ):
            for capability in (
                "patient.search", "patient.register", "patient.update",
                "patient.contact.update", "patient.coverage.update",
            ):
                insert_fixture(
                    frappe,
                    "Registry Staff Grant",
                    f"{grant}-{capability}",
                    roster_binding=binding,
                    role=ROLE,
                    capability=capability,
                    office=office if capability != "patient.search" else None,
                    active=1,
                )
        for capability in ("patient.search", "patient.register"):
            insert_fixture(
                frappe, "Registry Staff Grant", f"{RACE_BINDING}-{capability}",
                roster_binding=RACE_BINDING, role=ROLE, capability=capability,
                office=OFFICE_A if capability == "patient.register" else None, active=1,
            )
            insert_fixture(
                frappe,
                "Registry Staff Grant",
                f"{OFFICE_BINDING}-{capability}",
                roster_binding=OFFICE_BINDING,
                role=ROLE,
                capability=capability,
                office=OFFICE_A,
                active=1,
            )
        frappe.db.commit()

        for practice in (PRACTICE_A, PRACTICE_B):
            initialize_practice_anchor(practice)
        frappe.db.commit()

        payer_identity = parse_identity({"single": "Synthetic Payer"}, SYNTHETIC_DOB)
        insert_fixture(
            frappe, "Registry Party", SYNTHETIC_PAYER,
            practice=PRACTICE_A, kind="organization",
            legal_name_json=json.dumps(payer_identity["legal_name"]),
            legal_name_key=payer_identity["match_key"],
        )
        other_role_identity = parse_identity({"single": "Synthetic Nonpatient Role"}, SYNTHETIC_DOB)
        insert_fixture(
            frappe, "Registry Party", "synthetic-nonpatient-party",
            practice=PRACTICE_A, kind="person",
            legal_name_json=json.dumps(other_role_identity["legal_name"]),
            legal_name_key=other_role_identity["match_key"],
        )
        frappe.db.commit()

        candidate = parse_identity(PAGED_NAME, PAGED_BIRTH)
        for index in range(27):
            suffix = f"{index:02d}"
            insert_fixture(
                frappe, "Registry Party", PAGED_PARTY + suffix,
                practice=PRACTICE_A, kind="person", legal_name_json=json.dumps(candidate["legal_name"]),
                legal_name_key=candidate["match_key"], birth_date=PAGED_BIRTH,
            )
            insert_fixture(
                frappe, "Registry Patient Role", PAGED_PATIENT + suffix, practice=PRACTICE_A,
                office=OFFICE_A if index < 26 else OFFICE_REVOKED, party=PAGED_PARTY + suffix,
                active=1, revision_token=f"synthetic-page-revision-{suffix}",
                administrative_sex="unknown",
            )
            if index == 25:
                # Load a pre-command dormant row without exercising the protected write path.
                frappe.db.set_value("Registry Patient Role", PAGED_PATIENT + suffix, "active", 0)
        frappe.db.commit()

        assert frappe.db.get_value("Registry Office", OFFICE_A, "practice") == PRACTICE_A
        assert frappe.db.get_value("Registry Roster Binding", BINDING_A, "user") == REGISTRAR
        assert frappe.db.get_value("Registry Staff Grant", GRANT_A, "active") == 1

        def resolve(user=REGISTRAR, practice=PRACTICE_A, office=OFFICE_A):
            return resolve_staff_actor(
                user, practice_id=practice, capability=CAPABILITY, office_id=office
            )

        def must_deny(label, **selection):
            try:
                resolve(**selection)
            except RegistryAccessDenied:
                return
            raise AssertionError(f"Database authorization did not refuse {label}.")

        verify_nonhuman_roster(frappe, must_deny)
        assert resolve().role == ROLE
        assert resolve(user=OTHER_REGISTRAR, practice=PRACTICE_B, office=OFFICE_B).role == ROLE
        must_deny("a different practice", practice=PRACTICE_B, office=OFFICE_B)
        must_deny("an office outside the selected practice", office=OFFICE_B)
        must_deny("a practice-level request without a practice-wide grant", office=None)
        must_deny("a setup-only role", user=SETUP_ONLY)
        must_deny("an unscoped System Manager", user=SYSTEM_MANAGER)
        assert resolve(office=OFFICE_REVOKED).office_id == OFFICE_REVOKED
        frappe.db.set_value("Registry Staff Grant", GRANT_REVOKED, "active", 0)
        frappe.db.commit()
        assert frappe.db.get_value("Registry Staff Grant", GRANT_REVOKED, "active") == 0
        must_deny("a grant revoked in the database", office=OFFICE_REVOKED)
        for name, owner in ((LEGACY_SETUP, SETUP_ONLY), (FUTURE_SETUP, SYSTEM_MANAGER)):
            insert_fixture(
                frappe, "OpenPractice Practice Setup", name,
                practice_admin=owner, office_name=SCOPE_OFFICE, office_address=SCOPE_ADDRESS,
                legal_entity_name=SCOPE_ENTITY if name == LEGACY_SETUP else FUTURE_SCOPE_ENTITY,
                practice_type="Group", request_id=f"{name}-company-request",
            )
        # Model a connected setup already persisted by the older application before the registry existed.
        frappe.db.set_value(
            "OpenPractice Practice Setup", LEGACY_SETUP,
            {"openhr_site": SCOPE_SITE, "openhr_company": SCOPE_COMPANY, "connection_status": "Company connected"},
        )
        assert not frappe.db.exists("Registry Practice", {"setup_source": LEGACY_SETUP})
        frappe.db.commit()
        print("PASS: Installed registry tables, persisted grants, and fail-closed database authorization")
    finally:
        frappe.destroy()



def verify_setup_binding(site, sites_path):
    """Exercise upgrade replay and a separate named grant against persisted rows."""
    import frappe

    from open_practice.patches.register_setup_clinics import execute
    from open_practice.registry.audit import initialize_practice_anchor
    from open_practice.registry.context import RegistryAccessDenied
    from open_practice.registry.frappe_context import resolve_staff_actor
    from open_practice.registry.patients import parse_identity

    frappe.init(site=site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    frappe.set_user("Administrator")
    try:
        require_disposable_site(frappe)
        verify_registry_schema(frappe)
        setup = frappe.get_doc("OpenPractice Practice Setup", LEGACY_SETUP)
        original = (setup.office_name, setup.office_address, setup.legal_entity_name,
                    setup.openhr_site, setup.openhr_company)
        assert original == (SCOPE_OFFICE, SCOPE_ADDRESS, SCOPE_ENTITY, SCOPE_SITE, SCOPE_COMPANY)
        fields = ("name", "primary_office", "organization_party", "setup_source_revision")
        filters = {"setup_source": LEGACY_SETUP}
        scope = frappe.db.get_value("Registry Practice", filters, fields, as_dict=True)
        assert scope and scope.primary_office and scope.organization_party
        assert scope.setup_source_revision == str(setup.modified)
        location_filter = {"office": scope.primary_office, "setup_source": LEGACY_SETUP}
        clinic = frappe.db.get_value("Registry Session Location", location_filter, "name")
        assert clinic and clinic != "clinic"
        execute()
        execute()
        assert frappe.db.count("Registry Session Location", location_filter) == 1
        assert frappe.db.get_value("Registry Session Location", location_filter, "name") == clinic
        assert not frappe.db.exists("OpenPractice Desk Facility", {"label": SCOPE_OFFICE})
        assert frappe.db.count("Registry Practice", filters) == 1
        assert frappe.db.get_value("Registry Practice", filters, fields, as_dict=True) == scope
        assert frappe.db.count("Registry Office", {"practice": scope.name}) == 1
        assert frappe.db.count("Registry Party", {"practice": scope.name, "kind": "organization"}) == 1
        assert not frappe.db.exists("Registry Practice", {"setup_source": FUTURE_SETUP})

        candidate = frappe.get_doc("OpenPractice Practice Setup", FUTURE_SETUP)
        candidate.openhr_site = SCOPE_SITE
        candidate.openhr_company = "Synthetic future Company"
        candidate.connection_status = "Company connected"
        candidate.save(ignore_permissions=True)
        fresh = frappe.db.get_value(
            "Registry Practice", {"setup_source": FUTURE_SETUP}, fields, as_dict=True,
        )
        assert fresh and fresh.name != scope.name and fresh.primary_office != scope.primary_office
        assert frappe.db.get_value("Registry Office", fresh.primary_office, "practice") == fresh.name
        new_clinic = frappe.db.get_value(
            "Registry Session Location", {"office": fresh.primary_office, "setup_source": FUTURE_SETUP}, "name",
        )
        assert new_clinic and new_clinic != clinic
        setup.reload()
        assert (setup.office_name, setup.office_address, setup.legal_entity_name,
                setup.openhr_site, setup.openhr_company) == original
        assert not frappe.db.exists("Registry Roster Binding", {"practice": scope.name})

        for user in (SETUP_ONLY, REGISTRAR, OTHER_REGISTRAR):
            try:
                resolve_staff_actor(user, practice_id=scope.name, office_id=scope.primary_office,
                                    capability="patient.read")
            except RegistryAccessDenied:
                continue
            raise AssertionError("Practice setup alone granted registry access.")

        # This explicit grant is part of the synthetic fixture, independent of setup and migration.
        seed_staff_party(frappe, scope.name, OWNER_MANAGER_PARTY, "Synthetic Manager Owner", birth_date=SYNTHETIC_DOB)
        seed_staff_party(frappe, scope.name, "synthetic-reader-actor", "Synthetic Office Reader")
        seed_staff_party(frappe, scope.name, "synthetic-guarantor-reader-actor", "Synthetic Guarantor Reader")
        seed_clinician(frappe, scope.name)
        seed_clinician(frappe, PRACTICE_B, "synthetic-other-clinician")
        roster = insert_fixture(
            frappe, "Registry Roster Binding", "synthetic-registered-practice-roster",
            user=REGISTRAR, practice=scope.name, party_id=OWNER_MANAGER_PARTY,
            actor_kind="human", active=1,
        )
        for capability, office in (
            ("patient.contact.update", scope.primary_office),
            ("patient.coverage.update", scope.primary_office),
            ("patient.guarantor.update", scope.primary_office),
            ("patient.guarantor.read", scope.primary_office),
            ("patient.communication.update", scope.primary_office),
            ("patient.communication.resolve", scope.primary_office),
            ("session.schedule", scope.primary_office),
        ):
            insert_fixture(
                frappe, "Registry Staff Grant", f"synthetic-registered-practice-{capability}",
                roster_binding=roster.name, role=ROLE, capability=capability, office=office, active=1,
            )
        insert_fixture(
            frappe, "Registry Staff Grant", "synthetic-other-practice-scheduling",
            roster_binding=BINDING_B, role=ROLE, capability="session.schedule", office=OFFICE_B, active=1,
        )
        reader = insert_fixture(
            frappe, "Registry Roster Binding", "synthetic-registered-practice-reader",
            user=OFFICE_REGISTRAR, practice=scope.name, party_id="synthetic-reader-actor",
            actor_kind="human", active=1,
        )
        for capability in ("patient.search", "patient.read"):
            insert_fixture(
                frappe, "Registry Staff Grant", f"synthetic-registered-reader-{capability}",
                roster_binding=reader.name, role=ROLE, capability=capability,
                office=scope.primary_office, active=1,
            )
        insert_fixture(
            frappe, "Registry Roster Binding", GUARANTOR_READER_BINDING, user=GUARANTOR_READER,
            practice=scope.name, party_id="synthetic-guarantor-reader-actor", actor_kind="human", active=1,
        )
        insert_fixture(
            frappe, "Registry Staff Grant", "synthetic-guarantor-relationship-read", roster_binding=GUARANTOR_READER_BINDING,
            role="guarantor_reader", capability="patient.guarantor.read", office=scope.primary_office, active=1,
        )
        insert_fixture(frappe, "Registry Staff Grant", "synthetic-owner-oversight-only",
                       roster_binding=GUARANTOR_READER_BINDING, role="controller_or_office_manager",
                       capability="practice.work.read", active=1)
        insert_fixture(frappe, "Registry Office", OTHER_GUARANTOR_OFFICE, practice=scope.name, active=1)
        payer = parse_identity({"single": "Synthetic Denver Payer"}, SYNTHETIC_DOB)
        insert_fixture(
            frappe, "Registry Party", SCOPE_PAYER, practice=scope.name, kind="organization",
            legal_name_json=json.dumps(payer["legal_name"]), legal_name_key=payer["match_key"],
        )
        for suffix, name, office in (
            ("", GUARANTOR_NAME, scope.primary_office),
            ("-browser", {"single": "Synthetic Browser Guarantor"}, scope.primary_office),
            ("-other-office", {"single": "Synthetic Other Office Guarantor"}, OTHER_GUARANTOR_OFFICE),
        ):
            guarantor = parse_identity(name, SYNTHETIC_DOB)
            insert_fixture(
                frappe, "Registry Party", GUARANTOR + suffix, practice=scope.name, kind="person",
                legal_name_json=json.dumps(guarantor["legal_name"]), legal_name_key=guarantor["match_key"],
            )
            if not suffix:
                insert_fixture(
                    frappe, "Registry Guarantor Account", GUARANTOR_ACCOUNT, practice=scope.name,
                    party=GUARANTOR, contact_kind="email", contact_value="synthetic.parent@example.invalid",
                )
            child_name = "Synthetic Browser Guarantor Child" if suffix == "-browser" else "Synthetic Guarantor Child"
            child = parse_identity({"single": child_name}, "2014-02-01")
            child_party = insert_fixture(
                frappe, "Registry Party", "synthetic-bound-child-party" + suffix, practice=scope.name,
                kind="person", legal_name_json=json.dumps(child["legal_name"]),
                legal_name_key=child["match_key"], birth_date=child["birth_date"],
            )
            insert_fixture(
                frappe, "Registry Patient Role", GUARANTOR_CHILD + suffix, practice=scope.name,
                office=office, party=child_party.name, active=1,
                revision_token="synthetic-child-revision", administrative_sex="unknown",
            )
            insert_fixture(
                frappe, "Registry Guarantor Assignment", GUARANTOR_ASSIGNMENT + suffix, practice=scope.name,
                patient=GUARANTOR_CHILD + suffix, guarantor_party=GUARANTOR + suffix, relationship="parent",
                account_ref=GUARANTOR_ACCOUNT + suffix, effective_on="2025-01-01",
            )
        insert_fixture(
            frappe, "Registry Staff Grant", GUARANTOR_VERIFIER, roster_binding=reader.name,
            role=ROLE, capability="patient.identity.verify", office=scope.primary_office, active=1,
        )
        for location, label in (
            ("alf-bound-fixture", "Synthetic Registry ALF"),
            ("alf-not-registered", "Synthetic Out-of-scope ALF"),
        ):
            insert_fixture(frappe, "OpenPractice Desk Facility", location, label=label, kind="alf", facility_type="alf")
        insert_fixture(
            frappe, "Registry Session Location", "synthetic-scope-alf-bound-fixture",
            office=scope.primary_office, facility="alf-bound-fixture",
        )
        initialize_practice_anchor(scope.name)
        insert_fixture(frappe, "Registry Office", AUTHORITY_OFFICE, practice=scope.name, active=1)
        identity = parse_identity({"single": "Synthetic Staff Coverage Patient"}, SYNTHETIC_DOB)
        insert_fixture(frappe, "Registry Party", AUTHORITY_PARTY, practice=scope.name, kind="person",
                       legal_name_json=json.dumps(identity["legal_name"]), legal_name_key=identity["match_key"],
                       birth_date=identity["birth_date"])
        insert_fixture(frappe, "Registry Patient Role", AUTHORITY_PATIENT, practice=scope.name,
                       office=AUTHORITY_OFFICE, party=AUTHORITY_PARTY, active=1,
                       revision_token="synthetic-authority-initial", administrative_sex="unknown")
        insert_fixture(frappe, "Registry Roster Binding", AUTHORITY_ROSTER, user=AUTHORITY_STAFF,
                       practice=scope.name, party_id=AUTHORITY_PARTY, actor_kind="human", active=1)
        for capability in ("patient.search", "patient.read", "patient.coverage.update", "patient.guarantor.update"):
            insert_fixture(frappe, "Registry Staff Grant", f"synthetic-own-coverage-{capability}",
                           roster_binding=AUTHORITY_ROSTER, role="coverage_staff", capability=capability,
                           office=AUTHORITY_OFFICE, active=1)
        insert_fixture(frappe, "Registry Staff Grant", AUTHORITY_PEER_GRANT,
                       roster_binding=reader.name, role="coverage_reviewer", capability="patient.coverage.update",
                       office=AUTHORITY_OFFICE, active=1)
        identity = parse_identity({"single": "Synthetic Guarantor Reviewer"}, SYNTHETIC_DOB)
        insert_fixture(frappe, "Registry Party", AUTHORITY_GUARANTOR_ROSTER + "-party", practice=scope.name, kind="person",
                       legal_name_json=json.dumps(identity["legal_name"]), legal_name_key=identity["match_key"],
                       birth_date=identity["birth_date"])
        insert_fixture(frappe, "Registry Roster Binding", AUTHORITY_GUARANTOR_ROSTER, user=AUTHORITY_GUARANTOR_REVIEWER,
                       practice=scope.name, party_id=AUTHORITY_GUARANTOR_ROSTER + "-party", actor_kind="human", active=1)
        insert_fixture(frappe, "Registry Staff Grant", AUTHORITY_GUARANTOR_GRANT,
                       roster_binding=AUTHORITY_GUARANTOR_ROSTER, role="guarantor_reviewer", capability="patient.guarantor.update",
                       office=AUTHORITY_OFFICE, active=1)
        identity = parse_identity({"single": "Synthetic Guarantor Review Dependent"}, "2014-03-01")
        insert_fixture(frappe, "Registry Party", AUTHORITY_DEPENDENT + "-party", practice=scope.name, kind="person",
                       legal_name_json=json.dumps(identity["legal_name"]), legal_name_key=identity["match_key"],
                       birth_date=identity["birth_date"])
        insert_fixture(frappe, "Registry Patient Role", AUTHORITY_DEPENDENT, practice=scope.name,
                       office=AUTHORITY_OFFICE, party=AUTHORITY_DEPENDENT + "-party", active=1,
                       revision_token="synthetic-own-guarantor-initial", administrative_sex="unknown")
        insert_fixture(frappe, "Registry Guarantor Account", AUTHORITY_DEPENDENT + "-account", practice=scope.name,
                       party=AUTHORITY_PARTY)
        insert_fixture(frappe, "Registry Guarantor Assignment", AUTHORITY_DEPENDENT + "-assignment", practice=scope.name,
                       patient=AUTHORITY_DEPENDENT, guarantor_party=AUTHORITY_PARTY, relationship="parent",
                       account_ref=AUTHORITY_DEPENDENT + "-account", effective_on="2025-01-01")
        accountant = parse_identity({"single": "Synthetic Outside Accountant"}, SYNTHETIC_DOB)
        insert_fixture(frappe, "Registry Party", AUTHORITY_ACCOUNTANT_PARTY, practice=scope.name, kind="person",
                       legal_name_json=json.dumps(accountant["legal_name"]), legal_name_key=accountant["match_key"],
                       birth_date=accountant["birth_date"])
        insert_fixture(frappe, "Registry Roster Binding", AUTHORITY_ACCOUNTANT, user=OTHER_REGISTRAR,
                       practice=scope.name, party_id=AUTHORITY_ACCOUNTANT_PARTY, actor_kind="human", active=1)
        insert_fixture(frappe, "Registry Staff Grant", AUTHORITY_NOTICE_GRANT,
                       roster_binding=AUTHORITY_ACCOUNTANT, role="outside_accountant",
                       capability="registry.review.accountant", office=AUTHORITY_OFFICE, active=0)
        insert_fixture(frappe, "Registry Staff Grant", AUTHORITY_STAFF_GRANT,
                       roster_binding=AUTHORITY_ACCOUNTANT, role="front_desk",
                       capability="patient.read", office=AUTHORITY_OFFICE, active=0)
        seed_staff_party(frappe, fresh.name, OWNER_SOLE_PARTY, "Synthetic Sole Owner", birth_date=SYNTHETIC_DOB)
        insert_fixture(frappe, "Registry Roster Binding", OWNER_SOLE_ROSTER, user=REGISTRAR,
                       practice=fresh.name, party_id=OWNER_SOLE_PARTY, actor_kind="human", active=1)
        for roster_id in (roster.name, OWNER_SOLE_ROSTER):
            insert_fixture(frappe, "Registry Staff Grant", "synthetic-owner-grant-" + roster_id,
                           roster_binding=roster_id, role="practice_manager", capability=OWNER_WRITE, active=1)
        insert_fixture(frappe, "Registry Staff Grant", "synthetic-owner-controller",
                       roster_binding=reader.name, role="controller_or_office_manager",
                       capability="practice.work.read", active=1)
        insert_fixture(frappe, "Registry Staff Grant", "synthetic-owner-controller-review",
                       roster_binding=reader.name, role="controller_or_office_manager",
                       capability=OWNER_REVIEW, active=1)
        seed_staff_party(frappe, fresh.name, "synthetic-owner-accountant-party", "Synthetic Owner Accountant")
        insert_fixture(frappe, "Registry Roster Binding", OWNER_ACCOUNTANT, user=OTHER_REGISTRAR,
                       practice=fresh.name, party_id="synthetic-owner-accountant-party", actor_kind="human", active=1)
        insert_fixture(frappe, "Registry Staff Grant", OWNER_ACCOUNTANT_GRANT, roster_binding=OWNER_ACCOUNTANT,
                       role="outside_accountant", capability="registry.review.accountant", active=0)
        owner_peer = parse_identity({"single": "Synthetic Later Owner Steward"}, SYNTHETIC_DOB)
        insert_fixture(frappe, "Registry Party", OWNER_OTHER_PARTY, practice=fresh.name, kind="person",
                       legal_name_json=json.dumps(owner_peer["legal_name"]),
                       legal_name_key=owner_peer["match_key"], birth_date=owner_peer["birth_date"])
        insert_fixture(frappe, "Registry Roster Binding", OWNER_OTHER_ROSTER, user=OFFICE_REGISTRAR,
                       practice=fresh.name, party_id=OWNER_OTHER_PARTY, actor_kind="human", active=1)
        insert_fixture(frappe, "Registry Staff Grant", OWNER_OTHER_GRANT, roster_binding=OWNER_OTHER_ROSTER,
                       role="practice_manager", capability=OWNER_WRITE, active=0)
        browser_owner = parse_identity({"single": "Synthetic Browser Owner"}, SYNTHETIC_DOB)
        insert_fixture(frappe, "Registry Party", OWNER_BROWSER_PARTY, practice=fresh.name, kind="person",
                       legal_name_json=json.dumps(browser_owner["legal_name"]), legal_name_key=browser_owner["match_key"],
                       birth_date=browser_owner["birth_date"])
        initialize_practice_anchor(fresh.name)
        frappe.db.commit()
        verify_registrar_provisioning(frappe, scope, roster.name, reader.name)
        verify_clinician_designation(frappe, scope.name, roster.name)
        assert resolve_staff_actor(REGISTRAR, practice_id=scope.name, office_id=scope.primary_office,
                                   capability="patient.read").roster_id == roster.name
        assert resolve_staff_actor(AUTHORITY_STAFF, practice_id=scope.name, office_id=AUTHORITY_OFFICE,
                                   capability="patient.read").roster_id == AUTHORITY_ROSTER
        frappe.db.commit()
        BOUND_SCOPE_FILE.write_text(
            json.dumps({"practice_id": scope.name, "office_id": scope.primary_office}),
            encoding="utf-8",
        )
        OWNER_SCOPE_FILE.write_text(
            json.dumps({"practice_id": scope.name, "fresh_practice_id": fresh.name}),
            encoding="utf-8",
        )
        print("PASS: Existing setup maps once after migration, new setup binds on save, and grants stay explicit")
    finally:
        frappe.destroy()


def verify_clinician_designation(frappe, practice, operator):
    """Rehearse opt-in for an existing binding, with no eligibility inherited from grants."""
    from open_practice.registry.context import RegistryAccessDenied
    from open_practice.registry.registrar_provisioning import set_rendering_clinician
    from open_practice.registry.sessions import _clinicians

    kind = "Registry Roster Binding"
    frappe.db.set_value(kind, RENDERER, "is_clinician", 0)
    frappe.db.commit()
    assert not _clinicians(practice)
    frappe.db.rollback()

    def apply(ref, enabled=True, target=RENDERER):
        return set_rendering_clinician(
            practice, target, operator_roster=operator, approval_ref=ref, enabled=enabled,
        )

    def reject(*args):
        try:
            apply(*args)
        except RegistryAccessDenied:
            return
        raise AssertionError("Invalid clinician designation accepted")

    reject("synthetic-self", True, operator)
    reject("synthetic-foreign", True, "synthetic-other-clinician")
    first = apply("synthetic-designation")
    assert first["is_clinician"] and first == apply("synthetic-designation")
    reject("synthetic-designation", False)
    user = frappe.db.get_value(kind, RENDERER, "user")
    frappe.db.set_value("User", user, "enabled", 0)
    frappe.db.set_value(kind, RENDERER, "active", 0)
    frappe.db.commit()
    assert not apply("synthetic-withdrawal", False)["is_clinician"]
    reject("synthetic-disabled")
    frappe.db.set_value("User", user, "enabled", 1)
    frappe.db.set_value(kind, RENDERER, "active", 1)
    frappe.db.commit()
    assert not _clinicians(practice, selected=RENDERER)
    reject("synthetic-designation")
    assert not _clinicians(practice)
    assert apply("synthetic-reapproved")["event_id"] != first["event_id"]
    assert [p["provider_id"] for p in _clinicians(practice)] == [RENDERER]
    assert not frappe.db.exists("Registry Staff Grant", {"roster_binding": RENDERER})
    document = frappe.get_doc(kind, RENDERER)
    document.party_id = OWNER_MANAGER_PARTY
    try:
        document.save(ignore_permissions=True)
    except frappe.ValidationError:
        frappe.db.rollback()
    else:
        raise AssertionError("Roster changed person under a stable booking ID")

    def omitted():
        assert not _clinicians(practice) and not _clinicians(practice, selected=RENDERER)
        frappe.db.rollback()

    frappe.db.set_value("User", user, "enabled", 0)
    omitted()
    frappe.db.set_value(kind, RENDERER, "active", 0)
    omitted()
    frappe.db.set_value(kind, RENDERER, "user", "Administrator")
    omitted()
    frappe.db.set_value(kind, RENDERER, "user", REGISTRAR)
    omitted()
    assert _clinicians(practice, selected=RENDERER)
    frappe.db.rollback()


def verify_registrar_provisioning(frappe, scope, registrar, operator):
    from open_practice.registry import audit
    from open_practice.registry.context import RegistryAccessDenied
    from open_practice.registry.frappe_context import resolve_staff_actor
    from open_practice.registry.registrar_provisioning import provision_registrar

    filters = {"roster_binding": registrar, "capability": "patient.register"}
    assert not frappe.db.exists("Registry Staff Grant", filters)
    approval = "synthetic-bound-registrar-approval"
    for target, approver in ((registrar, BINDING_B), (BINDING_B, operator), (registrar, registrar)):
        try:
            provision_registrar(scope.name, target, operator_roster=approver, approval_ref=approval)
        except RegistryAccessDenied:
            continue
        raise AssertionError("Unscoped or self-approved registrar provisioning succeeded.")
    with patch.object(frappe.local, "request", object(), create=True):
        try:
            provision_registrar(scope.name, registrar, operator_roster=operator, approval_ref=approval)
        except RegistryAccessDenied:
            pass
        else:
            raise AssertionError("A request was able to provision registrar grants.")
    assert not frappe.db.exists("Registry Staff Grant", filters)

    checkpoint = audit.verified_checkpoint(scope.name)
    receipt = provision_registrar(scope.name, registrar, operator_roster=operator, approval_ref=approval)
    assert provision_registrar(scope.name, registrar, operator_roster=operator, approval_ref=approval) == receipt
    for target, approver, reference in (
        (operator, registrar, approval),
        (registrar, operator, "synthetic-overlapping-registrar-approval"),
    ):
        try:
            provision_registrar(scope.name, target, operator_roster=approver, approval_ref=reference)
        except RegistryAccessDenied:
            continue
        raise AssertionError("Registrar provisioning duplicated or reassigned an approval.")
    event_head, events = audit._read_chain(scope.name, checkpoint)
    event, = events
    assert audit.verified_checkpoint(scope.name) == event_head
    assert (event["event_id"], event["actor_id"], event["role"], event["source"], event["office_id"]) == (
        receipt["event_id"], operator, "site_operator", "site_operator", scope.primary_office,
    )
    assert event["subjects"] == [registrar, *receipt["grant_ids"].values()]
    assert event["reason_code"] == "explicit_registrar_approval"
    assert event["values"] == {}
    assert frappe.db.count("Registry Staff Grant", filters) == 1
    assert set(receipt["grant_ids"]) == {
        "patient.search", "patient.register", "patient.read", "patient.update", "patient.lifecycle",
    }
    for office in (AUTHORITY_OFFICE, None):
        try:
            resolve_staff_actor(REGISTRAR, practice_id=scope.name, capability="patient.register", office_id=office)
        except RegistryAccessDenied:
            continue
        raise AssertionError("The new registrar grant exceeded its primary office.")
    print("PASS: Offline registrar provisioning is scoped, explicit, idempotent and anchored")


def assert_audit_evidence(frappe, audit, patient_id):
    rows, events = audit_fixture_events(frappe)
    audit.verify_practice(PRACTICE_A)
    scoped = [
        row for row in events
        if patient_id in row["subjects"] and row["actor_id"] == BINDING_A and row["role"] == ROLE
    ]
    for action in ("search_candidates", "read_patient"):
        assert any(row["action"] == action for row in scoped), f"No attributable {action} event."

    registrations = [
        row for row in scoped
        if row["action"] == "register_patient" and "after" in row["values"]
    ]
    updates = [
        row for row in scoped
        if row["action"] == "update_patient" and "before" in row["values"]
    ]
    assert len(registrations) == 1, "Retransmission posted another registration."
    assert len(updates) == 1, "Unexpected patient update evidence count."
    register = registrations[0]
    change = updates[0]
    assert register["source"] == change["source"] == "staff_api"
    assert change["reason_code"] == "verified_correction"
    assert register["request_id"] and change["request_id"] and change["occurred_at"]
    assert audit._decrypt_value(PRACTICE_A, register["values"]["after"])["birth_date"] == SYNTHETIC_DOB
    assert audit._decrypt_value(PRACTICE_A, change["values"]["before"])["birth_date"] == SYNTHETIC_DOB
    assert (
        audit._decrypt_value(PRACTICE_A, change["values"]["after"])["birth_date"]
        == SYNTHETIC_CORRECTED_DOB
    )
    for event in events:
        metadata = json.dumps(event, ensure_ascii=False)
        assert "Évidence" not in metadata and SYNTHETIC_DOB not in metadata
        assert SYNTHETIC_CORRECTED_DOB not in metadata
    before_value_id = change["values"]["before"]["value_id"]
    ciphertext = frappe.db.get_value("Registry Audit Value", before_value_id, "ciphertext")
    assert ciphertext and SYNTHETIC_DOB not in ciphertext
    assert frappe.db.get_value("Registry Audit Key", before_value_id, "wrapped_key")

    def require_detected(label, damage):
        try:
            damage()
            try:
                audit.verify_practice(PRACTICE_A)
            except audit.AuditUnavailable:
                return
            raise AssertionError(f"Verifier accepted {label}.")
        finally:
            frappe.db.rollback()

    def alter_metadata():
        altered = {**events[-1], "actor_id": "synthetic-forged-roster"}
        frappe.db.set_value("Registry Audit Event", rows[-1]["name"], "metadata", json.dumps(altered))

    require_detected("modified event metadata", alter_metadata)
    require_detected(
        "missing encrypted value",
        lambda: frappe.db.delete("Registry Audit Value", {"name": before_value_id}),
    )
    require_detected(
        "audit chain truncation",
        lambda: frappe.db.delete("Registry Audit Event", {"name": rows[-1]["name"]}),
    )
    audit.verify_practice(PRACTICE_A)
    return {"passed": True, "inspected": True}


def assert_dated_audit_evidence(frappe, audit, patient_id):
    _, events = audit_fixture_events(frappe)
    audit.verify_practice(PRACTICE_A)
    selected = [
        event for event in events
        if patient_id in event["subjects"] and event["actor_id"] == BINDING_A
    ]
    changes = [event for event in selected if event["action"] == "change_patient_fact"]
    assert len(changes) == 10, "A failed or replayed operation posted a dated fact change."
    assert sum(event["action"] == "replay_change_patient_fact" for event in selected) == 2
    assert all(event["role"] == ROLE and event["source"] == "staff_api" for event in changes)

    entries = []
    for event in changes:
        facts = {
            side: audit._decrypt_value(PRACTICE_A, reference)
            for side, reference in event["values"].items()
        }
        assert facts["after"]["facts"], "Missing dated fact after-values."
        entries.append(facts)
    preference_change = next(
        entry for entry in entries
        if entry["after"]["fact_kind"] == "phone"
        and any(fact["values"]["number"] == "+15550100002" for fact in entry["after"]["facts"])
    )
    assert {
        fact["values"]["number"]: fact["values"]["preferred"]
        for fact in preference_change["before"]["facts"]
    } == {"+15550100001": True}
    assert {
        fact["values"]["number"]: fact["values"]["preferred"]
        for fact in preference_change["after"]["facts"]
    } == {"+15550100001": False, "+15550100002": True}
    correction_event, correction = next(
        (event, entry) for event, entry in zip(changes, entries)
        if entry["after"]["fact_kind"] == "coverage"
        and any(fact["values"]["member_id"] == "synthetic-member-v2" for fact in entry["after"]["facts"])
    )
    old = next(
        fact for fact in correction["before"]["facts"]
        if fact["values"]["member_id"] == "synthetic-member-v1"
    )
    new = next(
        fact for fact in correction["after"]["facts"]
        if fact["values"]["member_id"] == "synthetic-member-v2"
    )
    assert old["fact_id"] == new["fact_id"] and old["version_id"] != new["version_id"]
    assert old["effective_through"] == "2025-06-30"
    coverage_versions = {old["version_id"], new["version_id"]}
    assert any(
        event["action"] == "read_patient" and coverage_versions <= set(event["subjects"])
        for event in selected
    ), "The dated history read did not identify both disclosed coverage versions in audit."
    value_id = correction_event["values"]["before"]["value_id"]
    ciphertext = frappe.db.get_value("Registry Audit Value", value_id, "ciphertext")
    assert ciphertext and "synthetic-member-v1" not in ciphertext
    assert frappe.db.get_value("Registry Audit Key", value_id, "wrapped_key")
    metadata = json.dumps(changes, ensure_ascii=False)
    assert all(
        value not in metadata for value in (
            "+15550100001", "+15550100002", "1 Synthetic Old Road",
            "synthetic-member-v1", "synthetic-member-v2",
        )
    ), "Dated fact plaintext appeared in signed audit metadata."

    outbox = frappe.get_all(
        "Registry Coverage Event",
        filters={"practice": PRACTICE_A, "patient": patient_id},
        fields=["version_id", "coverage_fact_id", "kind", "affected_from", "affected_through"],
    )
    assert len(outbox) == 3, "Failed or retried coverage command posted an outbox event."
    assert {row["kind"] for row in outbox} == {"coverage_changed"}
    by_version = {row["version_id"]: row for row in outbox}
    assert old["version_id"] in by_version, "Correction removed the original version's event."
    corrected_event = by_version[new["version_id"]]
    assert corrected_event["coverage_fact_id"] == new["fact_id"]
    assert str(corrected_event["affected_from"]) == "2025-04-01"
    assert str(corrected_event["affected_through"]) == "2025-06-30"


def audit_fixture_events(frappe):
    rows = frappe.get_all(
        "Registry Audit Event",
        filters={"practice": PRACTICE_A},
        fields=["name", "metadata"],
        order_by="sequence asc",
    )
    return rows, [
        json.loads(row["metadata"]) if isinstance(row["metadata"], str) else row["metadata"]
        for row in rows
    ]

# The bench copies this fixture into the installed package only on its disposable site.
# The source is outside setuptools package discovery and has no production route.
if __name__ == PROBE_MODULE:
    import frappe

    @frappe.whitelist(methods=["GET"])
    def csrf_token():
        require_disposable_site(frappe, allow_recovery=True)
        token = frappe.sessions.get_csrf_token()
        frappe.db.commit()
        return token

    @frappe.whitelist(methods=["POST"])
    def authorization_probe(practice_id, office_id=None):
        from open_practice.registry.frappe_context import authorize_request

        require_disposable_site(frappe)
        actor = authorize_request(
            practice_id=practice_id, capability=CAPABILITY, office_id=office_id
        )
        return {
            "role": actor.role,
            "practice_id": actor.practice_id,
            "office_id": actor.office_id,
        }


    @frappe.whitelist(methods=["POST"])
    def charge_fixture(action):
        from open_practice.registry import audit, charge_reconciliation
        from open_practice.registry.api.v1 import _handle_key
        from open_practice.registry.frappe_context import authorize_request

        require_disposable_site(frappe)
        practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name", for_update=True)
        actor = authorize_request(practice_id=practice, capability="patient.identity.link", for_update=True)
        facts = {
            "post-split": (BOUNDARY_RIGHT, "2025-06-01", "synthetic-after-split", "new"),
            "ledger-reissue": (STAYING_RECORD, "2025-06-01", "synthetic-reissued", "new"),
            "encounter-reissue": (STAYING_RECORD, "2025-06-07", "synthetic-original-encounter", "corrected"),
            "new-reference": (BOUNDARY_RIGHT, "2025-06-01", "synthetic-new-encounter", "new"),
            "different-date": (BOUNDARY_RIGHT, "2025-06-04", "synthetic-unrelated-encounter", "new"),
            "retired-new-visit": (DUPLICATE_RECORD, FOLLOWUP_WEDNESDAY, "synthetic-followup-encounter", "new"),
            "retired-correction": (STAYING_RECORD, "2025-06-04", "synthetic-original-encounter", "corrected"),
            "retired-retraction": (STAYING_RECORD, "2025-06-04", "synthetic-original-encounter", "retracted"),
            "ended-link-retraction": (DUPLICATE_RECORD, "2025-06-01", "synthetic-original-encounter", "retracted"),
        }
        if action == "surviving-new-visit":
            # Resolve the synthetic EHR subject after retirement, without accepting a caller-supplied patient.
            patient, _ = surviving_ehr_patient(frappe, practice)
            facts[action] = (patient, FOLLOWUP_WEDNESDAY, "synthetic-followup-encounter", "new")
        if action in {"lifecycle-prior-service", "lifecycle-after-cutoff"}:
            patient = frappe.db.get_value("Registry Patient Role", {"practice": practice, "party": GUARANTOR}, "name")
            day = "2025-02-14" if action == "lifecycle-prior-service" else "2025-02-17"
            facts[action] = (patient, day, "synthetic-lifecycle-encounter", "new")
        patient, day, encounter, event = facts[action]
        result = charge_reconciliation.assess_fact(actor, {
            "patient_id": patient, "service_on": day, "encounter_ref": encounter,
            "fact_ref": "synthetic-charge-fact-" + action, "event": event, "filing_on": "2025-11-01",
        }, tokens=_handle_key(), request_id="synthetic-charge-" + action)
        audit.commit_and_anchor(practice)
        return result

    @frappe.whitelist(methods=["POST"])
    def hard_delete_eligibility(request=None):
        from open_practice.registry import hard_delete
        from open_practice.registry.api import v1

        require_disposable_site(frappe)

        def confirm(payload, practice, request_id):
            review, actor, patient = v1._scoped_hard_delete_review(practice, payload.get("review_id"))
            result = hard_delete.recheck(review, actor, patient, payload, tokens=v1._handle_key(),
                                        request_id=request_id)
            if isinstance(result, hard_delete.EligibilityHold):
                return result
            return {"eligible": True, "route": result.route.mode, "patient_id": patient["patient_id"]}

        return v1._response(confirm, hard_delete.CAPABILITY)

    @frappe.whitelist(methods=["POST"])
    def audit_fixture(action, patient_id=None):
        from open_practice.registry import audit

        require_disposable_site(frappe)
        if frappe.session.user != SYSTEM_MANAGER:
            raise frappe.PermissionError("Only the disposable manager can run this fixture.")
        if action == "diagnostic-accounts":
            return {"passed": True, "digests": diagnostic_account_digests(frappe, audit, patient_id)}
        path = audit._anchor_path(PRACTICE_A)
        held = path.with_name(path.name + ".fixture-held")
        if action == "pause":
            assert path.is_file() and not held.exists()
            path.rename(held)
        elif action == "restore":
            assert held.is_file() and not path.exists()
            held.rename(path)
        elif action == "inspect":
            assert isinstance(patient_id, str) and patient_id
            return assert_audit_evidence(frappe, audit, patient_id)
        elif action == "inspect-dated":
            assert isinstance(patient_id, str) and patient_id
            assert_dated_audit_evidence(frappe, audit, patient_id)
        elif action in {"revoke-browser-billing-evidence", "restore-browser-billing-evidence"}:
            # Target only the disposable registrar. Keep the Test Biller role so the batch stays readable.
            user = frappe.get_doc("User", REGISTRAR)
            role = "OpenPractice Billing Evidence"
            if action == "revoke-browser-billing-evidence":
                assert role in frappe.get_roles(REGISTRAR)
                user.remove_roles(role)
            else:
                user.add_roles(role)
            assert "OpenPractice Test Biller" in frappe.get_roles(REGISTRAR)
            assert (role in frappe.get_roles(REGISTRAR)) == (action == "restore-browser-billing-evidence")
        elif action == "configure-browser-flu-billing":
            from open_practice.tests.test_billing import FLU_SETTINGS

            practice, office = frappe.db.get_value(
                "Registry Practice", {"setup_source": LEGACY_SETUP}, ("name", "primary_office"),
            )
            assert frappe.db.exists("Registry Patient Role", {"name": patient_id, "practice": practice, "office": office})
            # This Desk booking uses the primary clinic. The HTTP tests use the ALF.
            (clinic,) = frappe.get_all(
                "Registry Session Location", filters={"office": office, "setup_source": LEGACY_SETUP},
                pluck="name", limit_page_length=2,
            )
            assert clinic and clinic != "alf-bound-fixture"
            # The HTTP fixture changes the live identity after freezing its submission.
            frappe.db.set_value("Registry Patient Role", patient_id, "administrative_sex", "female")
            config, _, _, _ = configure_novitas_fixture(
                frappe, practice, {"BILLING-TEST-000001": patient_id},
                renderer_rules=[synthetic_renderer_rule(practice, office, location_id=clinic)],
            )
            with patch.dict(frappe.conf, config):
                settings = frappe.get_single("OpenPractice EDI Settings")
                settings.update({**FLU_SETTINGS, "first_interchange_control": 720_001, "last_interchange_control": None})
                settings.save()
            return {"passed": True, "clinic_id": clinic}
        elif action == "inspect-sanctioned-redaction":
            assert_sanctioned_redaction(frappe, audit)
        elif action == "seed-staff-parent-booking":
            from open_practice.registry.frappe_context import resolve_staff_actor
            from open_practice.registry.guarantors import ACCOUNT, ASSIGNMENT

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP},
                                           "name", for_update=True)
            office = frappe.db.get_value("Registry Patient Role", {"practice": practice, "name": patient_id}, "office")
            actor = resolve_staff_actor(REGISTRAR, practice_id=practice, office_id=office,
                                        capability="session.schedule", for_update=True)
            account = insert_fixture(frappe, ACCOUNT, "synthetic-staff-parent-account",
                                     practice=practice, party=actor.party_id)
            insert_fixture(frappe, ASSIGNMENT, "synthetic-staff-parent-assignment", practice=practice,
                           patient=patient_id, guarantor_party=actor.party_id, relationship="parent",
                           account_ref=account.name, effective_on="2025-01-01")
            frappe.db.commit()
        elif action.startswith(("seed-independent-guarantor:", "inspect-guarded-removal:")):
            guarded_removal_fixture(frappe, audit, action, patient_id)
        elif action in {"seed-hard-delete-grants", "seed-clear-lifetime", "seed-refreshed-lifetime", "seed-historical-ehr",
                        "seed-conflicting-ledger",
                        "seed-expired-lifetime", "seed-unknown-lifetime", "seed-historical-edge",
                        "seed-open-identity-review", "close-fixture-identity-review"}:
            seed_hard_delete_evidence(frappe, audit, action, patient_id)
        elif action == "inspect-candidate-pages":
            _, events = audit_fixture_events(frappe)
            pages = [
                set(event["subjects"]) for event in events
                if event["action"] == "search_candidates" and event["actor_id"] == OFFICE_BINDING
                and any(subject.startswith(PAGED_PATIENT) for subject in event["subjects"])
            ]
            assert pages == [
                {f"{prefix}{index:02d}" for index in indexes for prefix in (PAGED_PATIENT, PAGED_PARTY)}
                for indexes in (range(25), [25])
            ]
            audit.verify_practice(PRACTICE_A)
        elif action in {"seed-owner-error-fallback", "inspect-held-owner-error", "dispatch-fallback-owner-error"}:
            owner_error_fallback_fixture(frappe, action, patient_id)
        elif action == "seed-owner-notice-contact":
            from open_practice.registry import contacts, privacy

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            assert practice
            identity = {"practice_id": practice, "patient_id": AUTHORITY_PATIENT, "party_id": AUTHORITY_PARTY}
            contacts.change(identity, fact_kind="email", action="create", effective_on="2025-01-01",
                            values={"address": "synthetic-owner-home@registry.test"})
            contacts.change(identity, fact_kind="postal_address", action="create", effective_on="2025-01-01",
                            values={"use": "home", "lines": ["11 Synthetic Avenue"], "city": "Denver",
                                    "region": "CO", "postal_code": "80202", "country": "US", "preferred": True})
            privacy.change(identity, action="create", effective_on="2025-01-01", effective_through=None,
                           fact_id=None, values={"restrictions": ["no_email", "no_home_mail"],
                                                "alternate_channels": {"postal_address": {
                                                    "use": "mailing", "lines": ["Synthetic PO Box 345"], "city": "Denver",
                                                    "region": "CO", "postal_code": "80202",
                                                    "country": "US", "preferred": True,
                                                }},
                                                "source_ref": "synthetic-owner-contact-policy"})
            frappe.db.commit()
        elif action == "inspect-browser-owner-notices":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": FUTURE_SETUP}, "name")
            assert practice
            rows = frappe.get_all("Registry Owner Notice Work", filters={"practice": practice, "review": patient_id},
                                  fields=["recipient_party", "owner_roster", "status"])
            assert len(rows) == 3
            assert {row.recipient_party for row in rows} == {OWNER_BROWSER_PARTY, OWNER_SOLE_PARTY, OWNER_OTHER_PARTY}
            assert all(row.owner_roster == OWNER_OTHER_ROSTER and row.status == "open" for row in rows)
            audit.verify_practice(practice)
        elif action == "inspect-owner-error-notice":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            assert practice
            records = frappe.get_all("Registry Owner Notice Work", filters={"practice": practice, "review": patient_id},
                                    fields=["name", "recipient_party", "owner_roster", "status", "notice_event"])
            rows = {row.recipient_party: row for row in records}
            assert len(records) == 2 and set(rows) == {AUTHORITY_PARTY, OWNER_MANAGER_PARTY}
            eligible, held = rows[AUTHORITY_PARTY], rows[OWNER_MANAGER_PARTY]
            assert eligible.status == "ready_for_delivery" and held.status == "open"
            for row in records:
                assert row.owner_roster == "synthetic-registered-practice-reader"
                value = audit.read_event_after(practice, row.notice_event, action="prepare_owner_ending_notice",
                                               subjects=[row.name, row.recipient_party, patient_id])
                assert value["template"] == "owner_link_corrected"
                assert "mistake_description" not in value
                if row.status == "ready_for_delivery":
                    assert value["channel"] == "postal_mail"
                    assert value["destination"]["lines"] == ["Synthetic PO Box 345"]
                else:
                    assert "channel" not in value and "destination" not in value
            audit.verify_practice(practice)
        elif action == "exercise-owner-notice-delivery":
            assert_owner_notice_delivery(frappe, patient_id)
        elif action == "reconcile-owner-notice-delivery":
            assert_owner_notice_reconciliation(frappe, patient_id)
        elif action in {"age-owner-review", "age-owner-acknowledgement", "age-owner-delivery"}:
            doctype = {
                "age-owner-review": "Registry Owner Link Review",
                "age-owner-acknowledgement": "Registry Review Notice",
                "age-owner-delivery": "Registry Owner Notice Work",
            }[action]
            assert frappe.db.exists(doctype, patient_id)
            frappe.db.set_value(doctype, patient_id, "due_at", "2025-01-01 12:00:00")
            frappe.db.commit()
        elif action == "inspect-dated-owner-link-changes":
            from open_practice.registry.owner_links import active_owners

            practice = frappe.db.get_value("Registry Practice", {"setup_source": FUTURE_SETUP}, "name")
            first = frappe.db.get_value("Registry Practice", practice, "first_owner_link")
            assert frappe.db.get_value("Registry Owner Link", first, "effective_on").isoformat() == "2025-01-01"
            assert OWNER_OTHER_PARTY not in active_owners(practice, "2025-02-14")
            assert OWNER_OTHER_PARTY in active_owners(practice, "2025-02-15")
            changes = frappe.get_all("Registry Owner Link Change", filters={"practice": practice},
                                     fields=["name", "owner_link", "recorded_actor", "review", "audit_event"])
            assert len(changes) == 4
            published, = [row for row in changes if row.review]
            assert published.recorded_actor == OWNER_OTHER_ROSTER
            review = frappe.get_doc("Registry Owner Link Review", published.review)
            assert review.proposer_roster == OWNER_SOLE_ROSTER and review.decider_roster == OWNER_OTHER_ROSTER
            audit.verify_practice(practice)
        elif action == "inspect-reviewed-owner-endings":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": FUTURE_SETUP}, "name")
            assert practice
            confirmations = frappe.get_all("Registry Owner Link Ending", filters={
                "practice": practice, "review": ["is", "set"],
            }, fields=["review", "recorded_actor", "recorded_role", "audit_event"], order_by="first_inactive_on asc")
            assert [row.recorded_actor for row in confirmations] == [OWNER_OTHER_ROSTER, OWNER_SOLE_ROSTER]
            assert all(row.recorded_role == "practice_manager" for row in confirmations)
            for row in confirmations:
                review = frappe.get_doc("Registry Owner Link Review", row.review)
                assert review.proposer_roster == OWNER_SOLE_ROSTER and review.decider_roster == row.recorded_actor
                assert review.state == "approved"
            audit.verify_practice(practice)
        elif action in {"enable-other-owner-manager", "disable-other-owner-manager"}:
            frappe.db.set_value("Registry Staff Grant", OWNER_OTHER_GRANT, "active",
                                int(action == "enable-other-owner-manager"))
            frappe.db.commit()
        elif action == "enable-owner-accountant":
            frappe.db.set_value("Registry Staff Grant", OWNER_ACCOUNTANT_GRANT, "active", 1)
            frappe.db.commit()
        elif action in {"disable-authority-peer", "enable-authority-peer"}:
            frappe.db.set_value("Registry Staff Grant", AUTHORITY_PEER_GRANT, "active",
                                int(action == "enable-authority-peer"))
            frappe.db.commit()
        elif action in {"disable-guarantor-peer", "enable-guarantor-peer", "disable-guarantor-accountant"}:
            grant = AUTHORITY_NOTICE_GRANT if action == "disable-guarantor-accountant" else AUTHORITY_GUARANTOR_GRANT
            frappe.db.set_value("Registry Staff Grant", grant, "active", int(action == "enable-guarantor-peer"))
            frappe.db.commit()
        elif action == "inspect-own-guarantor-review":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            events = [json.loads(row.metadata) if isinstance(row.metadata, str) else row.metadata
                      for row in frappe.get_all("Registry Audit Event", filters={"practice": practice},
                                                fields=["metadata"], order_by="sequence asc")]
            review = frappe.get_doc("Registry Own Record Review", patient_id)
            assert review.purpose == "guarantor_change" and review.proposer_roster == AUTHORITY_ROSTER
            assert review.state == "approved" and review.decider_roster == AUTHORITY_ROSTER
            decided, = [event for event in events if event["action"] == "decide_own_record"
                        and review.name in event["subjects"]]
            detail = audit._decrypt_value(practice, decided["values"]["after"])
            assert detail["route"] == "one_person" and detail["subject_role"] == "guarantor"
            changed, = [event for event in events if event["action"] == "change_patient_fact"
                        and review.name in event["subjects"]]
            assert changed["actor_id"] == AUTHORITY_ROSTER and changed["role"] == "coverage_staff"
            assert AUTHORITY_DEPENDENT + "-assignment" in changed["subjects"]
            prior = frappe.get_doc("Registry Guarantor Assignment", AUTHORITY_DEPENDENT + "-assignment")
            assert prior.guarantor_party == AUTHORITY_PARTY and prior.account_ref == AUTHORITY_DEPENDENT + "-account"
            audit.verify_practice(practice)
        elif action == "enable-authority-accountant":
            frappe.db.set_value("Registry Staff Grant", AUTHORITY_NOTICE_GRANT, "active", 1)
            frappe.db.commit()
        elif action in {"add-accountant-staff-role", "remove-accountant-staff-role"}:
            frappe.db.set_value("Registry Staff Grant", AUTHORITY_STAFF_GRANT, "active",
                                int(action == "add-accountant-staff-role"))
            frappe.db.commit()
        elif action in {"link-accountant-to-proposer", "remove-accountant-link-fixture"}:
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP},
                                           "name", for_update=True)
            edge = "synthetic-accountant-conflict-edge"
            if action == "link-accountant-to-proposer":
                party_a, party_b = sorted((AUTHORITY_PARTY, AUTHORITY_ACCOUNTANT_PARTY))
                insert_fixture(frappe, "Registry Same Person Edge", edge, practice=practice, party_a=party_a,
                               party_b=party_b, opened_at=datetime(2026, 1, 1), signer=AUTHORITY_ROSTER,
                               evidence_ref="synthetic-accountant-conflict", revision="synthetic-accountant-edge")
            else:
                frappe.db.delete("Registry Same Person Edge", {"practice": practice, "name": edge})
            frappe.db.commit()
        elif action == "inspect-own-coverage-review":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            rows = frappe.get_all("Registry Audit Event", filters={"practice": practice}, fields=["metadata"],
                                  order_by="sequence asc")
            events = [json.loads(row.metadata) if isinstance(row.metadata, str) else row.metadata for row in rows]
            approved = [event for event in events if event["action"] == "decide_own_record"]
            assert [event["actor_id"] for event in approved] == [
                "synthetic-registered-practice-reader", AUTHORITY_ROSTER,
            ]
            assert {event["role"] for event in approved} == {"coverage_reviewer", "coverage_staff"}
            own = audit._decrypt_value(practice, approved[-1]["values"]["after"])
            assert own["route"] == "one_person" and own["subject_role"] == "patient"
            ack, = [event for event in events if event["action"] == "acknowledge_review_notice"]
            assert ack["actor_id"] == AUTHORITY_ACCOUNTANT and ack["role"] == "outside_accountant"
            audit.verify_practice(practice)
        elif action == "seed-linked-safeguards-roster":
            from open_practice.registry.patients import parse_identity

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name", for_update=True)
            office = frappe.db.get_value("Registry Practice", practice, "primary_office")
            insert_fixture(frappe, "Registry Office", SAFE_OFFICE, practice=practice, active=1)
            for party, name, birth in (
                (SAFE_STAFF_PARTY, "Synthetic Linked Staff Member", SYNTHETIC_DOB),
                (SAFE_PATIENT_PARTY, "Synthetic Linked Patient Record", SYNTHETIC_DOB),
                (SAFE_GUARANTOR, "Synthetic Linked Guarantor Record", SYNTHETIC_DOB),
                (SAFE_CHILD + "-party", "Synthetic Linked Dependent Record", "2014-07-01"),
            ):
                identity = parse_identity({"single": name}, birth)
                insert_fixture(frappe, "Registry Party", party, practice=practice, kind="person",
                               legal_name_json=json.dumps(identity["legal_name"]), legal_name_key=identity["match_key"],
                               birth_date=birth)
            for patient, party, site_office in ((SAFE_PATIENT, SAFE_PATIENT_PARTY, SAFE_OFFICE),
                                                (SAFE_CHILD, SAFE_CHILD + "-party", office)):
                insert_fixture(frappe, "Registry Patient Role", patient, practice=practice, office=site_office,
                               party=party, active=1, administrative_sex="unknown", revision_token="synthetic-initial")
            insert_fixture(frappe, "Registry Guarantor Account", SAFE_GUARANTOR + "-account", practice=practice,
                           party=SAFE_GUARANTOR, contact_kind="email", contact_value="synthetic.linked-guarantor@registry.test")
            insert_fixture(frappe, "Registry Guarantor Assignment", SAFE_GUARANTOR + "-assignment",
                           practice=practice, patient=SAFE_CHILD, guarantor_party=SAFE_GUARANTOR,
                           relationship="parent", account_ref=SAFE_GUARANTOR + "-account", effective_on="2025-01-01")
            insert_fixture(frappe, "Registry Roster Binding", LINKED_STAFF_ROSTER, practice=practice,
                           user=RACE_REGISTRAR, party_id=SAFE_STAFF_PARTY, actor_kind="human", active=1)
            insert_fixture(frappe, "Registry Roster Binding", SAFE_SUBJECT_ROSTER, practice=practice,
                           user=SAFE_SUBJECT_USER, party_id=SAFE_PATIENT_PARTY, actor_kind="human", active=1)
            insert_fixture(frappe, "Registry Staff Grant", "synthetic-safeguards-patient-coverage",
                           roster_binding=SAFE_SUBJECT_ROSTER, capability="patient.coverage.update", role="registrar",
                           office=SAFE_OFFICE, active=1)
            insert_fixture(frappe, "Registry Staff Grant", "synthetic-safeguards-independent-coverage",
                           roster_binding="synthetic-registered-practice-reader", capability="patient.coverage.update",
                           role="coverage_reviewer", office=SAFE_OFFICE, active=1)
            for capability, scope in (("patient.read", SAFE_OFFICE), ("patient.read", office),
                                      ("patient.coverage.update", SAFE_OFFICE), ("patient.guarantor.update", office),
                                      (OWNER_WRITE, None)):
                insert_fixture(frappe, "Registry Staff Grant", f"synthetic-linked-staff-{capability}-{scope}",
                               roster_binding=LINKED_STAFF_ROSTER, capability=capability,
                               role="practice_manager" if capability == OWNER_WRITE else "registrar",
                               office=scope, active=1)
            for capability in ("patient.contact.update", "patient.communication.update", "patient.communication.resolve"):
                insert_fixture(frappe, "Registry Staff Grant", f"synthetic-linked-delivery-{capability}",
                               roster_binding="synthetic-registered-practice-roster", capability=capability,
                               role="registrar", office=SAFE_OFFICE, active=1)
            insert_fixture(frappe, "Registry Staff Grant", "synthetic-group-limited-search",
                           roster_binding=GUARANTOR_READER_BINDING, capability="patient.search",
                           role="registrar", office=office, active=1)
        elif action == "inspect-group-projections":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            metadata = frappe.get_all("Registry Audit Event", filters={"practice": practice}, pluck="metadata")
            events = [json.loads(raw) if isinstance(raw, str) else raw for raw in metadata]
            views = [event for event in events if event["action"] == "read_identity_group"]
            assert views and {event["actor_id"] for event in views} == {"synthetic-registered-practice-roster"}
            assert all(SAFE_STAFF_PARTY not in event["subjects"] for event in views)
            assert any({SAFE_PATIENT, SAFE_PATIENT_PARTY} <= set(event["subjects"]) for event in views)
            assert any({SAFE_GUARANTOR, SAFE_GUARANTOR + "-assignment"} <= set(event["subjects"]) for event in views)
            audit.verify_practice(practice)
        elif action == "seed-linked-roster-policy":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name", for_update=True)
            values = {"restrictions": ["no_home_mail", "no_email"], "source_ref": "synthetic-roster-direction",
                      "alternate_channels": {"postal_address": {
                          "use": "mailing", "lines": ["Synthetic PO Box 451"], "city": "Denver",
                          "region": "CO", "postal_code": "80202", "country": "US", "preferred": True,
                      }}}
            insert_fixture(frappe, "Registry Communication Version", LINKED_POLICY, practice=practice,
                           party=SAFE_STAFF_PARTY, fact_id=LINKED_POLICY, sequence=1,
                           effective_on="2025-01-01", active=1, values_json=json.dumps(values))
        elif action == "inspect-linked-safeguards":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            assert frappe.db.get_value("Registry Communication Version", LINKED_POLICY, "party") == SAFE_STAFF_PARTY
            holds = frappe.get_all("Registry Contact Hold", filters={
                "practice": practice, "patient": ["in", [SAFE_PATIENT, SAFE_CHILD]],
            }, fields=["name", "patient", "state", "owner_roster"])
            assert {row.patient: row.state for row in holds} == {SAFE_PATIENT: "Reviewed", SAFE_CHILD: "Open"}
            assert {row.owner_roster for row in holds} == {"synthetic-registered-practice-roster"}
            assert frappe.db.get_value("Registry Guarantor Assignment", SAFE_GUARANTOR + "-assignment",
                                       "guarantor_party") == SAFE_GUARANTOR
            metadata = frappe.get_all("Registry Audit Event", filters={"practice": practice}, pluck="metadata")
            events = [json.loads(raw) if isinstance(raw, str) else raw for raw in metadata]
            assert all(any({row.name, LINKED_POLICY} <= set(event["subjects"]) for event in events) for row in holds)
            assert any(event["action"] == "open_own_record" and event["actor_id"] == LINKED_STAFF_ROSTER
                       and SAFE_PATIENT in event["subjects"] for event in events)
            audit.verify_practice(practice)
        elif action == "grant-linked-staff-unlink-review":
            insert_fixture(frappe, "Registry Staff Grant", "synthetic-linked-own-unlink-grant",
                           roster_binding=LINKED_STAFF_ROSTER, capability=LINK_REVIEW_GRANT,
                           role="identity_reviewer", active=1)
        elif action == "age-and-inspect-split-review":
            from open_practice.registry.same_person import members, protected_members

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name", for_update=True)
            assert members(practice, SAFE_PATIENT_PARTY) == {SAFE_PATIENT_PARTY}
            assert members(practice, SAFE_GUARANTOR) == {SAFE_GUARANTOR, SAFE_STAFF_PARTY}
            assert protected_members(practice, SAFE_PATIENT_PARTY) == {SAFE_PATIENT_PARTY, SAFE_STAFF_PARTY, SAFE_GUARANTOR}
            split, = frappe.get_all("Registry Split Review", filters={"practice": practice},
                                    fields=["name", "edge", "ending_review"])
            assert split.name == patient_id
            pairs = frappe.get_all("Registry Pair Protection", filters={"practice": practice, "split_review": split.name},
                                   fields=["party_a", "party_b", "state"])
            assert {(row.party_a, row.party_b, row.state) for row in pairs} == {
                (*sorted((SAFE_PATIENT_PARTY, other)), "open") for other in (SAFE_STAFF_PARTY, SAFE_GUARANTOR)
            }
            edge = frappe.get_doc("Registry Same Person Edge", split.edge)
            assert edge.ended_at and edge.end_reason == "mistaken" and edge.end_event
            assert edge.signer == edge.end_signer == "synthetic-registered-practice-reader"
            assert edge.evidence_ref != edge.end_event
            assert not frappe.db.exists("Registry Patient Role", {"practice": practice, "party": SAFE_GUARANTOR})
            metadata = frappe.get_all("Registry Audit Event", filters={"practice": practice}, pluck="metadata")
            events = [json.loads(raw) if isinstance(raw, str) else raw for raw in metadata]
            opened, = [event for event in events if event["action"] == "open_split_scope_review"]
            assert opened["subjects"] == [split.name, edge.name, split.ending_review]
            work = audit._decrypt_value(practice, opened["values"]["after"])
            assert work["affected_registry_work"]["instruction_versions"][SAFE_STAFF_PARTY] == [LINKED_POLICY]
            assert work["affected_registry_work"]["contact_reviews"]
            audit.verify_practice(practice)
            frappe.db.set_value("Registry Split Review", split.name, "due_at", datetime(2024, 1, 1))
        elif action == "inspect-split-disposition":
            from open_practice.registry.same_person import protected_members

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            assert protected_members(practice, SAFE_PATIENT_PARTY) == {SAFE_PATIENT_PARTY}
            assert frappe.db.get_value("Registry Split Review", patient_id, "state") == "resolved"
            pairs = frappe.get_all("Registry Pair Protection", filters={"practice": practice, "split_review": patient_id},
                                   fields=["name", "party_a", "party_b", "state", "charge_state", "signer", "decision_event"])
            assert len(pairs) == 2
            for pair in pairs:
                assert (pair.state, pair.charge_state, pair.signer) == (
                    "released", "held", "synthetic-registered-practice-roster",
                )
                evidence = audit.read_event_after(practice, pair.decision_event, action="decide_split_pair",
                                                  subjects=[patient_id, pair.name, pair.party_a, pair.party_b])
                assert evidence["evidence_ref"].startswith("synthetic-distinct-")
                assert evidence["receipt"]["charge_state"] == "held"
                assert evidence["dispositions"]["contact_policy"] == "keep_for_recheck"
            audit.verify_practice(practice)
        elif action == "inspect-retained-split":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            assert frappe.db.get_value("Registry Split Review", patient_id, "state") == "resolved"
            pairs = frappe.get_all("Registry Pair Protection", filters={"practice": practice, "split_review": patient_id},
                                   fields=["name", "party_a", "party_b", "state", "charge_state", "decision_event"])
            assert {pair.state for pair in pairs} == {"retained", "released"}
            assert len(pairs) == 2 and {pair.charge_state for pair in pairs} == {"held"}
            retained, = [pair for pair in pairs if pair.state == "retained"]
            decision = audit.read_event_after(
                practice, retained.decision_event, action="decide_split_pair",
                subjects=[patient_id, retained.name, retained.party_a, retained.party_b],
            )
            assert decision["dispositions"]["restriction_policy"] == "retain"
            audit.verify_practice(practice)
        elif action == "finish-linked-safeguards":
            for roster in (LINKED_STAFF_ROSTER, SAFE_SUBJECT_ROSTER):
                frappe.db.set_value("Registry Roster Binding", roster, "active", 0)
        elif action in {"seed-duplicate-retirement", "seed-solo-retirement", "seed-browser-retirement",
                        "seed-boundary-effects", "seed-mistaken-retirement", "seed-visit-retirement"}:
            from open_practice.registry.patients import parse_identity

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name", for_update=True)
            office = frappe.db.get_value("Registry Practice", practice, "primary_office")
            role_fixtures = {
                "seed-visit-retirement": (
                    (VISIT_DUPLICATE, "Synthetic Visit Duplicate"), (VISIT_STAYING, "Synthetic Visit Staying"),
                ),
                "seed-mistaken-retirement": (
                    (MISTAKEN_FIRST, "Synthetic Rowan"), (MISTAKEN_SECOND, "Synthetic Arden"),
                ),
                "seed-duplicate-retirement": (
                    (DUPLICATE_RECORD, "Synthetic Retired Duplicate"), (STAYING_RECORD, "Synthetic Retired Duplicate"),
                ),
                "seed-solo-retirement": (
                    (SOLO_RETIREMENT_RECORD, "Synthetic Retired Duplicate"),
                    (SOLO_STAYING_RECORD, "Synthetic Retired Duplicate"),
                ),
                "seed-browser-retirement": (
                    (BROWSER_DUPLICATE_RECORD, BROWSER_DUPLICATE_NAME), (BROWSER_STAYING_RECORD, BROWSER_STAYING_NAME),
                    (BOOKED_DUPLICATE, BOOKED_DUPLICATE_NAME), (BOOKED_STAYING, BOOKED_STAYING_NAME),
                ),
                "seed-boundary-effects": (
                    (BOUNDARY_LEFT, "Synthetic Boundary Left"), (BOUNDARY_RIGHT, "Synthetic Boundary Right"),
                ),
            }
            for patient, name in role_fixtures[action]:
                birth = {MISTAKEN_FIRST: "1974-02-05", MISTAKEN_SECOND: "1991-10-12"}.get(patient, SYNTHETIC_DOB)
                if action == "seed-duplicate-retirement":
                    identity = parse_identity({"given": ["EXAMPLE"], "family": "SURVIVORTEST"}, "1950-01-01")
                else:
                    identity = parse_identity({"single": name}, birth)
                insert_fixture(frappe, "Registry Party", patient + "-party", practice=practice, kind="person",
                               legal_name_json=json.dumps(identity["legal_name"]), legal_name_key=identity["match_key"],
                               birth_date=identity["birth_date"])
                insert_fixture(frappe, "Registry Patient Role", patient, practice=practice, office=office,
                               party=patient + "-party", active=1,
                               administrative_sex="female" if action == "seed-duplicate-retirement" else "unknown",
                               revision_token="synthetic-retirement-initial")
            if action == "seed-duplicate-retirement":
                for roster in ("synthetic-registered-practice-roster", "synthetic-registered-practice-reader",
                               GUARANTOR_READER_BINDING):
                    insert_fixture(frappe, "Registry Staff Grant", roster + "-retire-duplicate",
                                   roster_binding=roster, capability="patient.identity.retire", role="identity_reviewer",
                                   active=1)
        elif action in {"retirement-evidence", "retirement-pending", "retirement-conflict",
                        "retirement-uncharged", "retirement-unbilled", "retirement-clear", "solo-retirement-evidence",
                        "browser-retirement-evidence", "mistaken-retirement-evidence", "visit-retirement-evidence"}:
            from open_practice.registry.dependencies import EVIDENCE

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name", for_update=True)
            evidence_roles = {
                "mistaken-retirement-evidence": (MISTAKEN_FIRST, MISTAKEN_SECOND),
                "visit-retirement-evidence": (VISIT_DUPLICATE, VISIT_STAYING),
                "retirement-evidence": (DUPLICATE_RECORD, STAYING_RECORD),
                "solo-retirement-evidence": (SOLO_RETIREMENT_RECORD, SOLO_STAYING_RECORD),
                "browser-retirement-evidence": (
                    BROWSER_DUPLICATE_RECORD, BROWSER_STAYING_RECORD, BOOKED_DUPLICATE, BOOKED_STAYING,
                ),
            }
            if action in evidence_roles:
                target = STAYING_EHR_TARGET if action == "retirement-evidence" else "synthetic-ehr-staying"
                for index, patient in enumerate(evidence_roles[action]):
                    remaining = index % 2 == 1 and action != "mistaken-retirement-evidence"
                    if patient == VISIT_STAYING:
                        target = "synthetic-ehr-visit-staying"
                    if patient == BOOKED_STAYING:
                        target = "synthetic-ehr-booked-staying"
                    insert_fixture(frappe, EVIDENCE, patient + "-evidence", practice=practice, patient=patient,
                                   source_ref="synthetic-controlled-retirement", valid_until=datetime(2099, 1, 1),
                                   ehr_state="active" if remaining else "none",
                                   ehr_target=target if remaining else None, activity_complete=1,
                                   claim_in_flight=int(not remaining), open_balance=int(not remaining))
            else:
                linked = action in {"retirement-pending", "retirement-conflict"}
                frappe.db.set_value(EVIDENCE, DUPLICATE_RECORD + "-evidence", {
                    "ehr_state": "pending" if linked else "none",
                    "ehr_target": ("synthetic-ehr-other" if action == "retirement-conflict"
                                   else STAYING_EHR_TARGET) if linked else None,
                    "uncharged_visit": int(action == "retirement-uncharged"),
                    "unbilled_charge": int(action == "retirement-unbilled"),
                })
        elif action in {"seed-gateway-handoff", "seed-existing-gateway-replacement", "gateway-verified",
                        "gateway-notice-failed", "gateway-notice-delivered", "gateway-continuity",
                        "gateway-result-other-request", "gateway-result-confirmed", "gateway-prior-revoked",
                        "inspect-gateway-intents", "inspect-existing-gateway-intents"}:
            from open_practice.registry.dependencies import EVIDENCE

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            account = ["synthetic-healthlinc", "healthlinc", "synthetic-account"]
            duplicate = SOLO_RETIREMENT_RECORD if "existing-gateway" in action else DUPLICATE_RECORD
            staying = SOLO_STAYING_RECORD if "existing-gateway" in action else STAYING_RECORD

            def current(patient):
                raw = frappe.db.get_value(EVIDENCE, patient + "-evidence", "gateway_evidence_json")
                return json.loads(raw) if raw else {}

            def save(patient, values):
                frappe.db.set_value(EVIDENCE, patient + "-evidence", "gateway_evidence_json", json.dumps(values),
                                    update_modified=False)

            old_link = duplicate + "-app"
            replacement_link = staying + "-app"
            if action.startswith("seed-"):
                save(duplicate, {"state": "active", "link_ref": old_link, "account": account,
                                 "granted": ["clinical_messaging_nonurgent", "medical_ai_consult",
                                             "scheduling_new_nonurgent"]})
                target = {"state": "active", "link_ref": replacement_link, "account": account} if (
                    action == "seed-existing-gateway-replacement"
                ) else {"state": "none"}
                save(staying, target)
                if action == "seed-gateway-handoff":
                    insert_fixture(frappe, "Registry Staff Grant", "synthetic-registered-gateway-reviewer",
                                   roster_binding="synthetic-registered-practice-reader",
                                   capability="patient.gateway.handoff", role="gateway_reviewer", active=1)
                    from open_practice.registry import privacy

                    privacy.change({"practice_id": practice, "patient_id": staying, "party_id": staying + "-party"},
                                   action="create", effective_on="2025-01-01", effective_through=None, fact_id=None,
                                   values={"restrictions": ["alternate_channel_only"],
                                           "source_ref": "synthetic-gateway-grace-channel",
                                           "alternate_channels": {
                                               "email": {"address": "synthetic-gateway-alternate@registry.test"},
                                           }})
            elif action == "gateway-verified":
                save(staying, {**current(staying), "verification": {
                    "method": "identity_document_and_prior_record", "evidence_ref": "synthetic-gateway-evidence",
                    "verified_at": "2025-03-01T09:00:00Z", "account": account, "patient_id": staying,
                }})
            elif action in {"gateway-notice-failed", "gateway-notice-delivered", "gateway-continuity"}:
                notice = {"policy_ref": "synthetic-approved-grace", "grace_seconds": 86400,
                          "outcome": "failed" if action == "gateway-notice-failed" else "delivered",
                          "delivered_at": RETIREMENT_MONDAY + "T18:00:00Z", "permitted_channel": True}
                if action == "gateway-continuity":
                    notice["continuity_until"] = "2099-01-01T00:00:00Z"
                save(duplicate, {**current(duplicate), "notice": notice})
            elif action in {"gateway-result-other-request", "gateway-result-confirmed"}:
                request = frappe.db.get_value("Registry Gateway Handoff", patient_id, "request_intent")
                assert request
                save(staying, {"state": "active", "link_ref": replacement_link, "account": account,
                               "request_ref": request if action == "gateway-result-confirmed" else "different-request"})
            elif action == "gateway-prior-revoked":
                save(duplicate, {**current(duplicate), "state": "revoked"})
            else:
                work = frappe.get_doc("Registry Gateway Handoff", patient_id)
                assert (work.practice, work.duplicate_patient, work.staying_patient) == (practice, duplicate, staying)
                assert bool(work.request_intent) == (action == "inspect-gateway-intents")
                assert work.revocation_intent
                for ref, kind, target in (
                    (work.request_intent, "gateway_link_request", staying),
                    (work.revocation_intent, "gateway_link_revocation", duplicate),
                ):
                    if not ref:
                        continue
                    row = frappe.get_doc("Registry Boundary Intent", ref)
                    assert (row.kind, row.patient, row.source_event) == (kind, target, work.binding_event)
                    values = audit.read_event_after(practice, row.audit_event, action="queue_gateway_retirement_intent",
                                                    subjects=[ref, work.name, work.binding_event])
                    assert values["prior_link_ref"] == old_link and values["staying_patient"] == staying
                    metadata = frappe.db.get_value("Registry Audit Event", row.audit_event, "metadata")
                    assert json.loads(metadata)["actor_id"] == "synthetic-registered-practice-reader"
                    if kind == "gateway_link_request":
                        assert values["verification"]["evidence_ref"] == "synthetic-gateway-evidence"
                    else:
                        assert values["replacement_link_ref"] == replacement_link
                        assert values["cause"] == "duplicate_retirement"
                assert frappe.db.get_value("Registry Patient Role", duplicate, "active") == 0
                assert frappe.db.get_value("Registry Patient Role", staying, "active") == 1
                audit.verify_practice(practice)
        elif action in {"expire-boundary-history", "restore-boundary-history"}:
            from open_practice.registry.dependencies import EVIDENCE

            expires = datetime(2000 if action == "expire-boundary-history" else 2099, 1, 1)
            frappe.db.set_value(EVIDENCE, BOUNDARY_LEFT + "-evidence", "valid_until", expires)
        elif action == "boundary-ehr-evidence":
            from open_practice.registry.dependencies import EVIDENCE

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name", for_update=True)
            for patient in (BOUNDARY_LEFT, BOUNDARY_RIGHT):
                insert_fixture(frappe, EVIDENCE, patient + "-evidence", practice=practice, patient=patient,
                               source_ref="synthetic-boundary-evidence", valid_until=datetime(2099, 1, 1),
                               ehr_state="active", ehr_target=patient + "-ehr-target", activity_complete=1,
                               charge_history_json=json.dumps([{
                                   "service_on": "2025-06-01", "encounter_ref": patient + "-charge-encounter",
                                   "charge_ref": patient + "-charge", "filing_on": "2025-10-01",
                               }]))
        elif action == "seed-duplicate-encounter-charge":
            from open_practice.registry.dependencies import EVIDENCE

            frappe.db.set_value(EVIDENCE, DUPLICATE_RECORD + "-evidence", "charge_history_json", json.dumps([{
                "service_on": "2025-06-01", "encounter_ref": "synthetic-original-encounter",
                "charge_ref": "synthetic-original-charge", "filing_on": "2025-10-01",
            }]))
        elif action == "inspect-duplicate-encounter-reconciliation":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            work = frappe.get_doc("Registry Charge Reconciliation", patient_id)
            assert work.practice == practice and work.state == "held" and work.kind == "void_rebill"
            assert work.escalated_on
            facts = audit.read_event_after(practice, work.audit_event, action="hold_charge_for_reconciliation",
                                           subjects=[work.name, work.patient_a, work.patient_b])
            assert facts["target_patient"] == STAYING_RECORD and facts["encounter_ref"] == "synthetic-original-encounter"
            assert facts["required_actions"] == ["reread_encounter", "void_or_credit_original", "rebill_staying"]
            assert frappe.db.get_value("Registry Patient Role", DUPLICATE_RECORD, "active") == 0
            assert frappe.db.get_value("Registry Patient Role", STAYING_RECORD, "active") == 1
            audit.verify_practice(practice)
        elif action in {"inspect-boundary-linked", "inspect-boundary-ended", "inspect-boundary-released"}:
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            edge = frappe.get_doc("Registry Same Person Edge", patient_id)
            assert edge.practice == practice
            assert all(frappe.db.get_value("Registry Patient Role", role, ("active", "party")) == (1, role + "-party")
                       for role in (BOUNDARY_LEFT, BOUNDARY_RIGHT))
            for role in (BOUNDARY_LEFT, BOUNDARY_RIGHT):
                assert frappe.db.get_value("Registry Retirement Evidence", role + "-evidence",
                                           ("ehr_state", "ehr_target")) == ("active", role + "-ehr-target")
            intents = frappe.get_all("Registry Boundary Intent", filters={"practice": practice,
                                     "patient": ["in", [BOUNDARY_LEFT, BOUNDARY_RIGHT]]}, fields=["*"])
            assert len(intents) == (3 if action == "inspect-boundary-released" else 2)
            initial = [row for row in intents if row.source_event == edge.evidence_ref]
            assert {row.patient for row in initial} == {BOUNDARY_LEFT, BOUNDARY_RIGHT}
            checkpoint = audit.verify_practice(practice)
            with audit._open_anchor(audit._anchor_path(practice)) as stream:
                published = audit._independent_frames(stream, practice)["protections"]
            work_sequences = {}
            for row in intents:
                payload = audit.read_event_after(
                    practice, row.audit_event, action="queue_ehr_snapshot_refresh",
                    subjects=[row.name, row.patient, row.source_event],
                )
                assert payload == {
                    "contract": "openpractice-registry-effects/1.0", "intent": "ehr_snapshot_refresh",
                    "restriction_codes": ["no_email"] if row in initial else [],
                }
                work, = [
                    (event["sequence"], record)
                    for event in published.values() if event["protection"]["kind"] == "held_work"
                    for record in event["protection"]["records"]
                    if record["doctype"] == "Registry Boundary Intent" and record["record"] == row.name
                ]
                audit.verify_held_work(practice, work[1])
                source_sequence = frappe.db.get_value("Registry Audit Event", row.source_event, "sequence")
                intent_sequence = frappe.db.get_value("Registry Audit Event", row.audit_event, "sequence")
                assert source_sequence < intent_sequence < work[0] <= checkpoint
                work_sequences[row.name] = work[0]
            if action == "inspect-boundary-released":
                release, = [row for row in intents if row.source_event != edge.evidence_ref]
                assert release.patient == BOUNDARY_RIGHT
                assert frappe.db.get_value("Registry Pair Protection", {"decision_event": release.source_event}, "state") == "released"
                release_sequence = frappe.db.get_value("Registry Audit Event", release.source_event, "sequence")
                assert max(work_sequences[row.name] for row in initial) < release_sequence
        elif action == "age-duplicate-conflict":
            from open_practice.registry.context import RegistryActor

            doctype = "Registry Duplicate Work"
            practice = frappe.db.get_value(doctype, patient_id, "practice")
            audit._lock_practice(practice)
            frappe.db.set_value(doctype, patient_id, "due_at", datetime(2024, 1, 1))
            fixture_actor = RegistryActor("synthetic-bench-operator", "synthetic-bench-party",
                                          "synthetic_fixture", practice, None)
            audit.record_held_work(fixture_actor, [(doctype, patient_id)], request_id="synthetic-age-duplicate-work")
            audit.commit_and_anchor(practice)
        elif action in {"expire-duplicate-evidence", "renew-duplicate-evidence"}:
            from open_practice.registry.dependencies import EVIDENCE

            frappe.db.set_value(EVIDENCE, DUPLICATE_RECORD + "-evidence", "valid_until",
                                datetime(2024 if action == "expire-duplicate-evidence" else 2099, 1, 1))
        elif action == "age-duplicate-booking":
            from open_practice.frappe_session_desk import APPOINTMENT

            assert frappe.db.get_value(APPOINTMENT, patient_id, "registry_patient") == DUPLICATE_RECORD
            frappe.db.set_value(APPOINTMENT, patient_id, "day", "2025-05-30")
        elif action in {"revoke-duplicate-signer", "restore-duplicate-signer"}:
            frappe.db.set_value("Registry Staff Grant", "synthetic-registered-practice-reader-retire-duplicate",
                                "active", int(action == "restore-duplicate-signer"))
        elif action in {"solo-retirement-authority", "restore-retirement-authority"}:
            for roster in ("synthetic-registered-practice-roster", "synthetic-registered-practice-reader"):
                frappe.db.set_value("Registry Staff Grant", roster + "-retire-duplicate",
                                    "active", int(action == "restore-retirement-authority"))
        elif action == "grant-retirement-accountant":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name", for_update=True)
            seed_staff_party(frappe, practice, "synthetic-retirement-accountant-party", "Synthetic Retirement Reviewer")
            insert_fixture(frappe, "Registry Roster Binding", RETIREMENT_ACCOUNTANT,
                           practice=practice, user=RETIREMENT_ACCOUNTANT_USER,
                           party_id="synthetic-retirement-accountant-party", actor_kind="human", active=1)
            insert_fixture(frappe, "Registry Staff Grant", RETIREMENT_ACCOUNTANT + "-notice",
                           roster_binding=RETIREMENT_ACCOUNTANT, role="outside_accountant",
                           capability="registry.review.accountant", active=1)
        elif action == "inspect-solo-retirement":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            review = frappe.get_doc("Registry Person Link Review", patient_id)
            assert review.route == "one_person" and review.decider_roster == GUARANTOR_READER_BINDING
            notice, = frappe.get_all("Registry Review Notice", filters={
                "practice": practice, "person_link_review": patient_id,
            }, fields=["name", "owner_roster", "state", "roster_json"])
            assert notice.owner_roster == RETIREMENT_ACCOUNTANT and notice.state == "acknowledged"
            assert any(item["roster_id"] == RETIREMENT_ACCOUNTANT for item in json.loads(notice.roster_json))
            assert "Synthetic Retired Duplicate" not in notice.roster_json
            audit.verify_practice(practice)
        elif action == "seed-overdue-queue":
            from open_practice.registry.context import RegistryActor

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name", for_update=True)
            office = frappe.db.get_value("Registry Practice", practice, "primary_office")
            audit._lock_practice(practice)
            records = []
            # Give another reviewer more than a page of overdue work, separate from the booked pair.
            for index in range(27):
                patient = f"synthetic-queue-patient-{index:02d}"
                seed_staff_party(frappe, practice, patient + "-party", f"Synthetic Queue {index}", birth_date=SYNTHETIC_DOB)
                insert_fixture(frappe, "Registry Patient Role", patient, practice=practice, office=office,
                               party=patient + "-party", active=1, administrative_sex="unknown",
                               revision_token="synthetic-queue-initial")
                if index == 0:
                    continue
                name = f"0000-synthetic-overdue-{index:02d}"
                insert_fixture(frappe, "Registry Duplicate Work", name, practice=practice,
                               duplicate_patient="synthetic-queue-patient-00", staying_patient=patient,
                               kind="retirement_hold", reason_code="different_identity_groups", state="open",
                               owner_roster="synthetic-registered-practice-reader", due_at=datetime(2024, 1, 1))
                records.append(("Registry Duplicate Work", name))
            fixture_actor = RegistryActor("synthetic-bench-operator", "synthetic-bench-party",
                                          "synthetic_fixture", practice, None)
            audit.record_held_work(fixture_actor, records, request_id="synthetic-queue-overdue")
            audit.commit_and_anchor(practice)
        elif action in {"pause-queue-manager", "restore-queue-manager"}:
            grant = "synthetic-owner-grant-synthetic-registered-practice-roster"
            assert frappe.db.get_value("Registry Staff Grant", grant, "capability") == OWNER_WRITE
            frappe.db.set_value("Registry Staff Grant", grant, "active", int(action == "restore-queue-manager"))
        elif action == "inspect-booked-duplicate-hold":
            from open_practice.frappe_session_desk import APPOINTMENT

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            work, = frappe.get_all("Registry Duplicate Work", filters={
                "practice": practice, "kind": "retirement_hold", "reason_code": "future_appointment",
                "duplicate_patient": BOOKED_DUPLICATE, "staying_patient": BOOKED_STAYING, "state": "open",
            }, pluck="name")
            assert work == patient_id
            assert frappe.db.count(APPOINTMENT, {
                "registry_practice": practice, "registry_patient": BOOKED_DUPLICATE, "day": "2099-02-09",
            }) == 1
            metadata = frappe.get_all("Registry Audit Event", filters={"practice": practice}, pluck="metadata")
            events = [json.loads(row) if isinstance(row, str) else row for row in metadata]
            holds = [row for row in events if row["action"] == "record_duplicate_work" and work in row["subjects"]]
            assert len(holds) == 2 and all(row["reason_code"] == "future_appointment" for row in holds)
            assert {row["actor_id"] for row in holds} == {
                "synthetic-registered-practice-reader", "synthetic-registered-practice-roster",
            }
            assert not any(row["action"] == "retire_duplicate" and BOOKED_DUPLICATE in row["subjects"]
                           for row in events)
            audit.verify_practice(practice)
        elif action == "inspect-browser-retirement":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            review = frappe.get_doc("Registry Person Link Review", patient_id)
            assert review.state == "approved"
            assert review.proposer_roster == "synthetic-registered-practice-roster"
            assert review.decider_roster == "synthetic-registered-practice-reader"
            audit.verify_practice(practice)
        elif action == "inspect-mistaken-retirement":
            verify_mistaken_retirement(frappe, audit, patient_id)
        elif action == "inspect-visit-charges":
            verify_visit_charges(frappe, audit, patient_id)
        elif action == "inspect-duplicate-retirement":
            from open_practice.frappe_session_desk import APPOINTMENT
            from open_practice.registry.dependencies import EVIDENCE

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            retired = frappe.db.get_value("Registry Patient Role", DUPLICATE_RECORD,
                                          ["active", "deactivated_on", "deactivation_reason", "party"])
            assert (retired[0], str(retired[1]), *retired[2:]) == (
                0, RETIREMENT_MONDAY, "duplicate", DUPLICATE_RECORD + "-party",
            )
            _, surviving_link = surviving_ehr_patient(frappe, practice)
            assert frappe.db.get_value("Registry Patient Role", STAYING_RECORD, ["active", "revision_token"]) == (
                1, "synthetic-retirement-initial",
            )
            source = frappe.db.get_value(EVIDENCE, DUPLICATE_RECORD + "-evidence",
                                         ["claim_in_flight", "open_balance", "ehr_state"])
            assert source == (1, 1, "none")
            assert frappe.db.exists(APPOINTMENT, {"registry_patient": DUPLICATE_RECORD, "day": "2025-05-30"})
            edge = frappe.db.get_value("Registry Same Person Edge", {
                "practice": practice, "party_a": DUPLICATE_RECORD + "-party", "party_b": STAYING_RECORD + "-party",
            }, ["signer", "ended_at"])
            assert edge == (GUARANTOR_READER_BINDING, None)
            review = frappe.get_doc("Registry Person Link Review", patient_id)
            assert review.state == "approved" and review.decider_roster == "synthetic-registered-practice-reader"
            metadata = frappe.get_all("Registry Audit Event", filters={"practice": practice}, pluck="metadata")
            events = [json.loads(raw) if isinstance(raw, str) else raw for raw in metadata]
            signed, = [event for event in events if event["action"] == "retire_duplicate"
                       and patient_id in event["subjects"]]
            assert signed["actor_id"] == review.decider_roster and signed["role"] == "identity_reviewer"
            data = audit._decrypt_value(practice, signed["values"]["after"])
            assert data["source_evidence"][1] == asdict(surviving_link)
            work = data["receipt"]["relationship_work_id"]
            assert review.name in signed["subjects"] and work in signed["subjects"]
            assert frappe.db.get_value("Registry Duplicate Work", work, ["kind", "owner_roster", "state"]) == (
                "relationship_review", "synthetic-registered-practice-roster", "open",
            )
            assert any(row["reason_code"] == "future_appointment" and row["action"] == "record_duplicate_work"
                       for row in events)
            audit.verify_practice(practice)
        elif action == "seed-browser-identity-review":
            from open_practice.registry.patients import parse_identity

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            office = frappe.db.get_value("Registry Practice", practice, "primary_office")
            dependent = BROWSER_REVIEW_GUARANTOR + "-dependent"
            for party, name, birth in (
                (BROWSER_REVIEW_PATIENT + "-party", BROWSER_REVIEW_NAME, SYNTHETIC_DOB),
                (BROWSER_REVIEW_GUARANTOR, BROWSER_REVIEW_NAME, SYNTHETIC_DOB),
                (dependent + "-party", {"single": "Synthetic Identity Review Dependent"}, "2014-04-13"),
            ):
                parsed = parse_identity(name, birth)
                insert_fixture(frappe, "Registry Party", party, practice=practice, kind="person",
                               legal_name_json=json.dumps(parsed["legal_name"]), legal_name_key=parsed["match_key"],
                               birth_date=parsed["birth_date"])
            for patient in (BROWSER_REVIEW_PATIENT, dependent):
                insert_fixture(frappe, "Registry Patient Role", patient, practice=practice, office=office,
                               party=patient + "-party", active=1, administrative_sex="unknown",
                               revision_token="synthetic-browser-review-initial")
            insert_fixture(frappe, "Registry Guarantor Account", BROWSER_REVIEW_GUARANTOR + "-account",
                           practice=practice, party=BROWSER_REVIEW_GUARANTOR)
            insert_fixture(frappe, "Registry Guarantor Assignment", BROWSER_REVIEW_GUARANTOR + "-assignment",
                           practice=practice, patient=dependent, guarantor_party=BROWSER_REVIEW_GUARANTOR,
                           account_ref=BROWSER_REVIEW_GUARANTOR + "-account", relationship="parent",
                           effective_on="2025-01-01")
        elif action == "inspect-browser-identity-review":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            edge = frappe.get_doc("Registry Same Person Edge", patient_id)
            assert edge.practice == practice and edge.ended_at and edge.end_reason == "mistaken"
            assert edge.signer == edge.end_signer == GUARANTOR_READER_BINDING
            link_decision = frappe.get_doc("Registry Person Link Review", edge.review)
            assert link_decision.proposer_roster == "synthetic-registered-practice-roster"
            assert link_decision.decider_roster == GUARANTOR_READER_BINDING and link_decision.state == "approved"
            case = frappe.db.get_value("Registry Split Review", {"edge": edge.name, "practice": practice},
                                       ["name", "state", "owner_roster"], as_dict=True)
            assert case.state == "resolved" and case.owner_roster == "synthetic-registered-practice-reader"
            pair, = frappe.get_all("Registry Pair Protection", filters={"split_review": case.name},
                                   fields=["name", "party_a", "party_b", "state", "charge_state", "signer", "decision_event"])
            assert pair.signer == case.owner_roster and (pair.state, pair.charge_state) == ("released", "held")
            decision = audit.read_event_after(practice, pair.decision_event, action="decide_split_pair",
                                              subjects=[case.name, pair.name, pair.party_a, pair.party_b])
            assert decision["evidence_ref"] == "synthetic-browser-distinct-evidence"
            assert frappe.db.get_value("Registry Patient Role", BROWSER_REVIEW_PATIENT, "party") == (
                BROWSER_REVIEW_PATIENT + "-party"
            )
            assert frappe.db.get_value("Registry Guarantor Assignment", BROWSER_REVIEW_GUARANTOR + "-assignment",
                                       "guarantor_party") == BROWSER_REVIEW_GUARANTOR
            metadata = frappe.get_all("Registry Audit Event", filters={"practice": practice}, pluck="metadata")
            events = [json.loads(raw) if isinstance(raw, str) else raw for raw in metadata]
            assert any(event["action"] == "list_active_identity_links"
                       and event["actor_id"] == link_decision.proposer_roster
                       and {edge.name, BROWSER_REVIEW_PATIENT, BROWSER_REVIEW_GUARANTOR} <= set(event["subjects"])
                       for event in events)
            audit.verify_practice(practice)
        elif action == "seed-link-race-party":
            from open_practice.registry.patients import parse_identity

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            identity = parse_identity(LINK_RACE_NAME, SYNTHETIC_DOB)
            insert_fixture(frappe, "Registry Party", LINK_RACE_PARTY, practice=practice, kind="person",
                           legal_name_json=json.dumps(LINK_RACE_NAME), legal_name_key=identity["match_key"])
            insert_fixture(frappe, "Registry Guarantor Account", LINK_RACE_PARTY + "-account", practice=practice,
                           party=LINK_RACE_PARTY)
            office = frappe.db.get_value("Registry Practice", practice, "primary_office")
            child_party = LINK_RACE_PARTY + "-child-party"
            child_name = parse_identity({"single": "Synthetic Identity Link Race Dependent"}, "2014-04-13")
            insert_fixture(frappe, "Registry Party", child_party, practice=practice, kind="person",
                           legal_name_json=json.dumps(child_name["legal_name"]),
                           legal_name_key=child_name["match_key"], birth_date=child_name["birth_date"])
            child = insert_fixture(frappe, "Registry Patient Role", LINK_RACE_PARTY + "-dependent",
                                   practice=practice, office=office, party=child_party,
                                   active=1, revision_token="synthetic-link-race-dependent", administrative_sex="unknown")
            insert_fixture(frappe, "Registry Guarantor Assignment", LINK_RACE_PARTY + "-assignment",
                           practice=practice, patient=child.name, guarantor_party=LINK_RACE_PARTY,
                           relationship="parent", account_ref=LINK_RACE_PARTY + "-account", effective_on="2025-02-01")
        elif action == "seed-linked-role-parties":
            from open_practice.registry.patients import parse_identity

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            office = frappe.db.get_value("Registry Practice", practice, "primary_office")
            identity = parse_identity(LINKED_NAME, SYNTHETIC_DOB)
            insert_fixture(frappe, "Registry Party", LINKED_GUARANTOR, practice=practice, kind="person",
                           legal_name_json=json.dumps(LINKED_NAME), legal_name_key=identity["match_key"])
            insert_fixture(
                frappe, "Registry Party", LINKED_GUARANTOR + "-middle", practice=practice, kind="person",
                legal_name_json=json.dumps({"single": "Synthetic Linked Role Staff Record"}),
                legal_name_key="fixture-linked-role-middle",
            )
            child_party = insert_fixture(
                frappe, "Registry Party", LINKED_GUARANTOR + "-child", practice=practice, kind="person",
                legal_name_json=json.dumps({"single": "Synthetic Linked Role Child"}),
                legal_name_key="fixture-linked-role-child", birth_date="2014-04-13",
            )
            child = insert_fixture(frappe, "Registry Patient Role", LINKED_GUARANTOR + "-dependent",
                                   practice=practice, office=office, party=child_party.name,
                                   active=1, revision_token="fixture-linked-role-child", administrative_sex="unknown")
            insert_fixture(frappe, "Registry Guarantor Account", LINKED_GUARANTOR + "-account", practice=practice,
                           party=LINKED_GUARANTOR)
            insert_fixture(frappe, "Registry Guarantor Assignment", LINKED_GUARANTOR + "-assignment",
                           practice=practice, patient=child.name, guarantor_party=LINKED_GUARANTOR,
                           relationship="parent", account_ref=LINKED_GUARANTOR + "-account", effective_on="2025-01-01")
            for roster in ("synthetic-registered-practice-roster", "synthetic-registered-practice-reader"):
                insert_fixture(frappe, "Registry Staff Grant", f"{roster}-identity-link", roster_binding=roster,
                               role="identity_reviewer", capability=LINK_REVIEW_GRANT, active=1)
                insert_fixture(frappe, "Registry Staff Grant", f"{roster}-link-review-patient-read",
                               roster_binding=roster, role="identity_reviewer", capability="patient.read", active=1)
            for roster in (GUARANTOR_READER_BINDING, AUTHORITY_ROSTER):
                insert_fixture(frappe, "Registry Staff Grant", f"{roster}-identity-link", roster_binding=roster,
                               role="identity_reviewer", capability=LINK_REVIEW_GRANT, active=1)
            insert_fixture(frappe, "Registry Staff Grant", "synthetic-link-limited-patient-read",
                           roster_binding=GUARANTOR_READER_BINDING, role="identity_reviewer",
                           capability="patient.read", office=office, active=1)
        elif action == "revise-link-comparison-party":
            frappe.db.set_value("Registry Party", LINKED_GUARANTOR + "-middle", "birth_date", "1990-01-15")
        elif action == "seed-linked-role-edges":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name", for_update=True)
            middle = LINKED_GUARANTOR + "-middle"
            first, second = sorted((middle, LINKED_GUARANTOR + "-child"))
            insert_fixture(frappe, "Registry Same Person Edge", "synthetic-linked-role-edge-ended",
                           practice=practice, party_a=first, party_b=second,
                           opened_at=datetime(2025, 1, 1), ended_at=datetime(2025, 1, 2),
                           signer="synthetic-registered-practice-reader", evidence_ref="fixture-ended-link-evidence")
        elif action == "inspect-linked-role-guard":
            from open_practice.registry.same_person import members

            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            assert members(practice, LINKED_GUARANTOR) == {
                LINKED_GUARANTOR, LINKED_GUARANTOR + "-middle", AUTHORITY_PARTY,
            }
            assert not frappe.db.exists("Registry Patient Role", {"practice": practice, "party": LINKED_GUARANTOR})
            assert frappe.db.get_value("Registry Patient Role", AUTHORITY_PATIENT, "party") == AUTHORITY_PARTY
            assert not frappe.db.get_value("Registry Party", LINKED_GUARANTOR, "birth_date")
            assert frappe.db.get_value("Registry Guarantor Assignment", LINKED_GUARANTOR + "-assignment",
                                       "guarantor_party") == LINKED_GUARANTOR
            hold, = frappe.get_all("Registry Patient Role Hold", filters={"practice": practice},
                                   fields=["name", "party", "owner_roster", "linked_patient", "state"])
            assert (hold.name, hold.party, hold.linked_patient, hold.state) == (
                patient_id, LINKED_GUARANTOR, AUTHORITY_PATIENT, "open",
            )
            assert hold.owner_roster == "synthetic-registered-practice-roster"
            metadata = frappe.get_all("Registry Audit Event", filters={"practice": practice}, pluck="metadata")
            events = [json.loads(raw) if isinstance(raw, str) else raw for raw in metadata]
            edges = frappe.db.get_values("Registry Same Person Edge", {"practice": practice, "ended_at": ["is", "not set"]},
                                         ["name", "party_a", "party_b", "signer", "evidence_ref"], as_dict=True)
            signers = {
                frozenset((LINKED_GUARANTOR, LINKED_GUARANTOR + "-middle")): GUARANTOR_READER_BINDING,
                frozenset((AUTHORITY_PARTY, LINKED_GUARANTOR + "-middle")): "synthetic-registered-practice-reader",
            }
            assert {frozenset((edge.party_a, edge.party_b)) for edge in edges} == set(signers)
            for edge in edges:
                assert edge.party_a < edge.party_b and edge.signer == signers[frozenset((edge.party_a, edge.party_b))]
                event, = [event for event in events if event["event_id"] == edge.evidence_ref]
                assert event["actor_id"] == edge.signer and event["action"] == "decide_same_person_link"
                assert {edge.name, edge.party_a, edge.party_b} <= set(event["subjects"])
                confirmed = audit._decrypt_value(practice, event["values"]["after"])
                assert confirmed["source_ref"].startswith("synthetic-link-evidence-")
            holds = [event for event in events if event["action"] == "hold_linked_patient_role_creation"]
            assert len(holds) == 2 and all(
                event["actor_id"] == hold.owner_roster and hold.name in event["subjects"]
                for event in holds
            )
            audit.verify_practice(practice)
        elif action in {"seed-lifecycle-review", "disable-lifecycle-peer", "enable-lifecycle-peer"}:
            peer = "synthetic-lifecycle-authority-peer"
            if action == "seed-lifecycle-review":
                for roster, grant in ((AUTHORITY_ROSTER, "synthetic-lifecycle-authority-proposer"),
                                      ("synthetic-registered-practice-reader", peer)):
                    insert_fixture(frappe, "Registry Staff Grant", grant, roster_binding=roster,
                                   capability="patient.lifecycle", role=ROLE, office=AUTHORITY_OFFICE, active=1)
                insert_fixture(frappe, "Registry Staff Grant", "synthetic-lifecycle-authority-read",
                               roster_binding="synthetic-registered-practice-reader",
                               capability="patient.read", role=ROLE, office=AUTHORITY_OFFICE, active=1)
            else:
                frappe.db.set_value("Registry Staff Grant", peer, "active", int(action == "enable-lifecycle-peer"))
        elif action in {"seed-patient-lifecycle", "inspect-patient-lifecycle"}:
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name", for_update=True)
            if action == "seed-patient-lifecycle":
                insert_fixture(frappe, "Registry Retirement Evidence", "synthetic-lifecycle-evidence",
                               practice=practice, patient=patient_id, source_ref="synthetic-lifecycle-ledger",
                               valid_until=datetime(2099, 1, 1), activity_complete=1, open_balance=1,
                               claim_in_flight=1, ehr_state="active", ehr_target="synthetic-lifecycle-ehr",
                               gateway_evidence_json=json.dumps({
                                   "state": "active", "link_ref": "synthetic-dependent-parent-app",
                                   "account": ["synthetic-healthlinc", "healthlinc", "synthetic-parent-account"],
                               }))
                insert_fixture(frappe, "Registry Retirement Evidence", "synthetic-dependent-balance",
                               practice=practice, patient=GUARANTOR_CHILD, source_ref=GUARANTOR_ACCOUNT,
                               valid_until=datetime(2099, 1, 1), activity_complete=1, open_balance=1,
                               claim_in_flight=1, ehr_state="none")
            else:
                ledger = frappe.get_doc("Registry Retirement Evidence", "synthetic-lifecycle-evidence")
                assert (ledger.patient, ledger.open_balance, ledger.claim_in_flight, ledger.ehr_state,
                        ledger.ehr_target) == (patient_id, 1, 1, "active", "synthetic-lifecycle-ehr")
                assert json.loads(ledger.gateway_evidence_json)["link_ref"] == "synthetic-dependent-parent-app"
                child = frappe.get_doc("Registry Retirement Evidence", "synthetic-dependent-balance")
                assert (child.patient, child.source_ref, child.open_balance, child.claim_in_flight) == (
                    GUARANTOR_CHILD, GUARANTOR_ACCOUNT, 1, 1,
                )
                account = frappe.get_doc("Registry Guarantor Account", GUARANTOR_ACCOUNT)
                assert (account.party, account.contact_kind, account.contact_value) == (
                    GUARANTOR, "email", "synthetic.parent@example.invalid",
                )
                assignment = frappe.get_doc("Registry Guarantor Assignment", GUARANTOR_ASSIGNMENT)
                assert (assignment.patient, assignment.guarantor_party, assignment.account_ref,
                        assignment.relationship, assignment.effective_through) == (
                    GUARANTOR_CHILD, GUARANTOR, GUARANTOR_ACCOUNT, "parent", None,
                )
                work = frappe.get_all(
                    "Registry Role Review Work", filters={"practice": practice, "patient": patient_id},
                    fields=["role_kind", "role_ref", "owner_roster", "state", "due_at"],
                )
                references = {(row.role_kind, row.role_ref) for row in work}
                assert len(references) == len(work)
                assert {("guarantor", GUARANTOR_ASSIGNMENT), ("ehr_link", ledger.name),
                        ("gateway_link", ledger.name)} <= references
                assert any(kind == "subscriber" for kind, _ in references)
                assert all(row.owner_roster == "synthetic-registered-practice-roster"
                           and row.state == "open" and row.due_at for row in work)
                role = frappe.get_doc("Registry Patient Role", patient_id)
                role.update({"active": 0, "deactivation_reason": "duplicate"})
                try:
                    role.save(ignore_permissions=True)
                except frappe.ValidationError as error:
                    assert "require a registry command" in str(error)
                else:
                    raise AssertionError("A direct document save bypassed duplicate retirement.")
                events = [
                    json.loads(raw) if isinstance(raw, str) else raw
                    for (raw,) in frappe.db.get_values("Registry Audit Event", {"practice": practice}, "metadata")
                ]
                for operation in ("deactivate_patient", "reactivate_patient"):
                    lifecycle_events = [e for e in events if e["action"] == operation and patient_id in e["subjects"]]
                    assert len(lifecycle_events) == 2
                    for event in lifecycle_events:
                        assert event["actor_id"] == "synthetic-registered-practice-roster"
                        assert event["values"]["before"] and event["values"]["after"]
                audit.verify_practice(practice)
        elif action.startswith("inspect-alf-registration:"):
            location = action.split(":", 1)[1]
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            records = frappe.get_all("Registry Audit Event", filters={"practice": practice}, fields=["metadata"])
            events = (json.loads(row.metadata) if isinstance(row.metadata, str) else row.metadata for row in records)
            relevant = [event for event in events if location in event["subjects"]]
            created, = [event for event in relevant if event["action"] == "register_alf_location"]
            changed, = [event for event in relevant if event["action"] == "set_alf_agreement"]
            assert created["actor_id"] == changed["actor_id"] == "synthetic-registered-practice-roster"
            original = audit._decrypt_value(practice, created["values"]["after"])
            assert original == audit._decrypt_value(practice, changed["values"]["before"])
            assert original["location_id"] == location and original["contract_status"] == "unknown"
            revised = audit._decrypt_value(practice, changed["values"]["after"])
            assert revised == {**original, "contract_status": "contracted", "revision": 2}
            audit.verify_practice(practice)
        elif action == "inspect-distinct-guarantor":
            verify_distinct_registration_audit(frappe, audit, patient_id)
        elif action.startswith("inspect-inactive-match:"):
            verify_distinct_registration_audit(frappe, audit, patient_id, inactive_id=action.split(":", 1)[1])
        elif action == "inspect-guarantor-reuse":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            assert practice
            assert frappe.db.get_value("Registry Patient Role", patient_id, "party") == GUARANTOR
            assert frappe.db.count("Registry Patient Role", {"party": GUARANTOR}) == 1
            assignment = frappe.get_doc("Registry Guarantor Assignment", GUARANTOR_ASSIGNMENT)
            assert (assignment.patient, assignment.guarantor_party, assignment.relationship,
                    assignment.account_ref, str(assignment.effective_on)) == (
                GUARANTOR_CHILD, GUARANTOR, "parent", GUARANTOR_ACCOUNT, "2025-01-01",
            )
            events = [
                json.loads(row.metadata) if isinstance(row.metadata, str) else row.metadata
                for row in frappe.get_all("Registry Audit Event", filters={"practice": practice},
                                          fields=["metadata"])
            ]
            verified, = [event for event in events if event["action"] == "verify_guarantor_match"]
            promoted, = [event for event in events if event["action"] == "reuse_guarantor_party"]
            assert verified["actor_id"] == "synthetic-registered-practice-reader"
            assert promoted["actor_id"] == "synthetic-registered-practice-roster"
            assert GUARANTOR in verified["subjects"] and GUARANTOR in promoted["subjects"]
            assert patient_id in promoted["subjects"]
            assert verified["reason_code"] == "identity_document_and_prior_record"
            evidence_ref, = set(verified["subjects"]) - {GUARANTOR}
            assert evidence_ref in promoted["subjects"]
            proof = frappe.get_doc("Registry Identity Verification", evidence_ref)
            assert proof.verifier == verified["actor_id"]
            assert frappe.db.get_value("Registry Roster Binding", proof.verifier, "user") == OFFICE_REGISTRAR
            assert audit._decrypt_value(practice, verified["values"]["after"]) == {
                "source_ref": "synthetic-verifier-artifact",
            }
            detail = audit._decrypt_value(practice, promoted["values"]["after"])
            assert detail["verified_by"] == proof.verifier
            assert detail["source_ref"] == proof.source_ref
            audit.verify_practice(practice)
        elif action == "inspect-confidential-communication":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            versions = frappe.get_all("Registry Communication Version", filters={"practice": practice, "party": GUARANTOR},
                                      fields=["fact_id", "effective_on", "values_json"])
            assert len(versions) == 5
            assert sum("Synthetic PO Box 100" in row.values_json for row in versions) == 1
            holds = frappe.get_all("Registry Contact Hold", filters={"practice": practice, "patient": GUARANTOR_CHILD},
                                   fields=["owner_roster", "recipient_party", "state"])
            assert len(holds) == 3
            assert all(row.owner_roster == "synthetic-registered-practice-roster"
                       and row.recipient_party == GUARANTOR and row.state == "Open" for row in holds)
            records = frappe.get_all("Registry Audit Event", filters={"practice": practice}, fields=["metadata"])
            events = [json.loads(row.metadata) if isinstance(row.metadata, str) else row.metadata for row in records]
            assert any(event["action"] == "read_patient" and event.get("reason_code") == "contact_delivery"
                       and {GUARANTOR, GUARANTOR_CHILD, patient_id} <= set(event["subjects"]) for event in events)
            historical = [event for event in events if event.get("reason_code") == "patient_communication"
                          and {GUARANTOR, patient_id} <= set(event["subjects"])]
            assert any(event["actor_id"] == "synthetic-registered-practice-roster"
                       and len(event["subjects"]) >= 3 for event in historical)
            audit.verify_practice(practice)
        elif action == "inspect-guarantor-contact-review":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            party = GUARANTOR + "-browser"
            assert not frappe.db.exists("Registry Patient Role", {"practice": practice, "party": party})
            assert frappe.db.count("Registry Communication Version", {"practice": practice, "party": party}) == 2
            hold = frappe.get_doc("Registry Contact Hold", {"practice": practice, "patient": patient_id})
            assert hold.recipient_party == party and hold.state == "Open"
            records = frappe.get_all("Registry Audit Event", filters={"practice": practice}, fields=["metadata"])
            events = [json.loads(row.metadata) if isinstance(row.metadata, str) else row.metadata for row in records]
            decisions = [event for event in events if event["action"] == "review_contact_hold"]
            reviewed, = decisions
            assert reviewed["actor_id"] == "synthetic-registered-practice-roster"
            assert {hold.name, patient_id, party, GUARANTOR_ASSIGNMENT + "-browser"} <= set(reviewed["subjects"])
            assert audit._decrypt_value(practice, reviewed["values"]["after"]) == {"channel": "email"}
            audit.verify_practice(practice)
        elif action == "inspect-guarantor-role-read":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            events = [
                json.loads(row.metadata) if isinstance(row.metadata, str) else row.metadata
                for row in frappe.get_all("Registry Audit Event", filters={"practice": practice}, fields=["metadata"])
            ]
            direct, = [event for event in events if event["actor_id"] == GUARANTOR_READER_BINDING]
            assert direct["action"] == "read_patient" and direct["reason_code"] == "guarantor_role"
            assert direct["role"] == "guarantor_reader" and direct["source"] == "staff_api"
            assert set(direct["subjects"]) == {GUARANTOR, GUARANTOR_ASSIGNMENT, patient_id}
            assert any(event["action"] == "read_patient"
                       and {GUARANTOR_CHILD, GUARANTOR, patient_id} <= set(event["subjects"])
                       for event in events)
            audit.verify_practice(practice)
        elif action == "inspect-existing-guarantor-assignment":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            assigned = frappe.get_doc("Registry Guarantor Assignment", {"practice": practice, "patient": patient_id})
            account = frappe.get_doc("Registry Guarantor Account", assigned.account_ref)
            assert account.party == assigned.guarantor_party
            assert account.contact_kind == "email" and account.contact_value == "synthetic.parent@registry.test"
            assert frappe.db.count("Registry Guarantor Account", {"practice": practice, "party": account.party}) == 1
            originals = frappe.get_all("Registry Guarantor Assignment", filters={
                "practice": practice, "guarantor_party": account.party, "patient": ["!=", patient_id],
            }, fields=["name", "account_ref", "relationship", "effective_on"])
            original, = originals
            assert original.account_ref == assigned.account_ref
            assert original.relationship == "parent" and str(original.effective_on) == "2025-01-01"
            events = [json.loads(row.metadata) if isinstance(row.metadata, str) else row.metadata
                      for row in frappe.get_all("Registry Audit Event", filters={"practice": practice}, fields=["metadata"])]
            verified, = [event for event in events if event["action"] == "verify_guarantor_assignment"
                         and patient_id in event["subjects"]]
            saved, = [event for event in events if event["action"] == "change_patient_fact"
                      and assigned.name in event["subjects"]]
            proof_id = audit._decrypt_value(practice, saved["values"]["after"])["guarantor_verification"]
            assert proof_id in saved["subjects"] and proof_id in verified["subjects"]
            proof = frappe.get_doc("Registry Guarantor Verification", proof_id)
            assert proof.patient == patient_id and proof.verifier == verified["actor_id"]
            assert proof.verifier == "synthetic-registered-practice-reader"
            assert saved["actor_id"] == "synthetic-registered-practice-roster"
            assert proof.source_ref == "synthetic-existing-guarantor-evidence"
            audit.verify_practice(practice)
        elif action == "inspect-default-guarantor":
            patient = frappe.get_doc("Registry Patient Role", patient_id)
            assert patient.self_account_ref and not frappe.db.exists(
                "Registry Guarantor Assignment", {"practice": patient.practice, "patient": patient_id},
            )
            assert not frappe.db.exists("Registry Guarantor Account", patient.self_account_ref)
            return {"passed": True, "digest": hashlib.sha256(patient.self_account_ref.encode()).hexdigest()}
        elif action == "inspect-guarantor-assignment":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            rows = frappe.get_all(
                "Registry Guarantor Assignment", filters={"practice": practice, "patient": patient_id},
                fields=["name", "guarantor_party", "relationship", "effective_through", "account_ref"],
                order_by="effective_on asc",
            )
            parent, self_signed = rows
            assert parent.relationship == "parent" and self_signed.relationship == "self"
            assert self_signed.account_ref != parent.account_ref
            assert self_signed.account_ref == frappe.db.get_value(
                "Registry Patient Role", patient_id, "self_account_ref",
            )
            assert parent.effective_through is None
            account = frappe.get_doc("Registry Guarantor Account", parent.account_ref)
            assert (account.party, account.contact_kind, account.contact_value) == (
                parent.guarantor_party, "email", "synthetic.parent@registry.test",
            )
            assert frappe.db.get_value("Registry Guarantor Account", self_signed.account_ref, "party") == (
                self_signed.guarantor_party
            )
            audit.verify_practice(practice)
            return {"passed": True, "digest": hashlib.sha256(self_signed.account_ref.encode()).hexdigest()}
        elif action == "inspect-subscriber-reactivation":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            facts = frappe.get_all(
                "Registry Coverage Version", filters={"practice": practice, "patient": patient_id},
                fields=["name", "active", "fact_id", "effective_on", "values_json"], order_by="ordinal asc",
            )
            original, ended, restored = facts
            assert [row.active for row in facts] == [1, 0, 1]
            assert [str(row.effective_on) for row in facts] == ["2025-01-01", "2025-03-01", "2025-04-01"]
            assert len({row.fact_id for row in facts}) == 1
            assert original.values_json == ended.values_json == restored.values_json
            assert json.loads(restored.values_json)["subscriber_party_id"] == GUARANTOR
            assert frappe.db.count("Registry Coverage Event", {"practice": practice, "patient": patient_id}) == 3
            events = [json.loads(row.metadata) if isinstance(row.metadata, str) else row.metadata
                      for row in frappe.get_all("Registry Audit Event", filters={"practice": practice}, fields=["metadata"])]
            saved, = [event for event in events if event["action"] == "change_patient_fact"
                      and restored.name in event["subjects"]]
            proof_id = audit._decrypt_value(practice, saved["values"]["after"])["subscriber_verification"]
            verified, = [event for event in events if event["action"] == "verify_coverage_subscriber"
                         and proof_id in event["subjects"]]
            proof = frappe.get_doc("Registry Subscriber Verification", proof_id)
            assert proof.patient == patient_id and proof.verifier == verified["actor_id"]
            assert proof.verifier == "synthetic-registered-practice-reader"
            assert saved["actor_id"] == "synthetic-registered-practice-roster"
            assert proof.source_ref == "synthetic-current-eligibility-evidence"
            audit.verify_practice(practice)
        elif action == "inspect-subscriber-coverage":
            practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
            events = []
            for row in frappe.get_all("Registry Audit Event", filters={"practice": practice}, fields=["metadata"]):
                event = json.loads(row.metadata) if isinstance(row.metadata, str) else row.metadata
                if patient_id in event["subjects"]:
                    events.append(event)
            verification, = [event for event in events if event["action"] == "verify_coverage_subscriber"]
            assert verification["actor_id"] == "synthetic-registered-practice-reader"
            evidence, = set(verification["subjects"]) - {patient_id}
            proof = frappe.get_doc("Registry Subscriber Verification", evidence)
            assert proof.verifier == verification["actor_id"]
            assert proof.source_ref == "synthetic-subscriber-card-and-identity"
            changes = [event for event in events if event["action"] == "change_patient_fact"]
            release, = [event for event in changes if evidence in event["subjects"]]
            assert release["actor_id"] == "synthetic-registered-practice-roster"
            released = audit._decrypt_value(practice, release["values"]["after"])
            assert released["subscriber_verification"] == evidence
            stored = frappe.get_all(
                "Registry Coverage Version", filters={"practice": practice, "patient": patient_id},
                fields=["name", "values_json", "effective_through"], order_by="ordinal asc",
            )
            original, corrected = stored
            before = json.loads(original.values_json)
            after = json.loads(corrected.values_json)
            assert original.effective_through is None
            assert before["subscriber"] == after["subscriber"]
            assert before["subscriber_party_id"] == after["subscriber_party_id"]
            assert "evidence_ref" not in before["subscriber"]
            assert frappe.db.get_value("Registry Party", before["subscriber_party_id"], "kind") == "person"
            assert not frappe.db.exists("Registry Patient Role", {"party": before["subscriber_party_id"]})
            assert frappe.db.count("Registry Coverage Event", {"practice": practice, "patient": patient_id}) == 2
            audit.verify_practice(practice)
        else:
            raise frappe.PermissionError("Unknown audit fixture check.")
        return {"passed": True}


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def require_tls_origin(base_url):
    target = urlparse(base_url)
    if (
        target.scheme != "https"
        or target.hostname not in {"127.0.0.1", "localhost", "::1"}
        or target.username is not None
        or target.password is not None
        or target.path not in {"", "/"}
        or target.params
        or target.query
        or target.fragment
    ):
        raise ValueError("Registry acceptance tests require an uncredentialed loopback HTTPS origin.")
    return target


def registry_tls_context():
    return ssl.create_default_context(cafile=os.environ["REGISTRY_TLS_CA"])


def check_registry_tls(target):
    def handshake(context, *, server_name=target.hostname):
        address = (target.hostname, target.port or 443)
        with socket.create_connection(address, timeout=8) as connection:
            with context.wrap_socket(connection, server_hostname=server_name) as secured:
                return secured.version()

    for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
        context = registry_tls_context()
        context.minimum_version = context.maximum_version = version
        assert handshake(context) == ("TLSv1.2" if version == ssl.TLSVersion.TLSv1_2 else "TLSv1.3")

    for context, server_name in ((ssl.create_default_context(), target.hostname),
                                 (registry_tls_context(), "wrong-registry-host.invalid")):
        try:
            handshake(context, server_name=server_name)
        except ssl.SSLCertVerificationError:
            continue
        raise AssertionError("The registry transport accepted an untrusted CA or incorrect server name.")

    legacy = registry_tls_context()
    # Allow the probe to offer TLS 1.1 so the rejection must come from the server.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        legacy.minimum_version = legacy.maximum_version = ssl.TLSVersion.TLSv1_1
    legacy.set_ciphers("DEFAULT:@SECLEVEL=0")
    try:
        handshake(legacy)
    except ssl.SSLError as error:
        assert error.reason == "TLSV1_ALERT_PROTOCOL_VERSION", "The server did not reject TLS 1.1 by protocol."
    else:
        raise AssertionError("The registry transport accepted TLS 1.1.")
    print("PASS: Trusted registry TLS 1.2 and 1.3 work and TLS 1.1, wrong names and untrusted roots are refused")


class HttpSession:
    """A real cookie-jar session that reports statuses without logging bodies."""

    def __init__(self, base_url, site, *, wsgi_client=None):
        self.base_url = base_url.rstrip("/")
        self.site = site
        self.wsgi_client = wsgi_client
        self.cookies = http.cookiejar.CookieJar()
        handlers = [ProxyHandler({}), NoRedirects(), HTTPCookieProcessor(self.cookies)]
        if wsgi_client is None:
            require_tls_origin(self.base_url)
            handlers.append(HTTPSHandler(context=registry_tls_context()))
        self.opener = build_opener(*handlers)
        self.csrf = None

    def request(
        self, method, path, payload=None, *, csrf=None, authorization=None, idempotency_key=None
    ):
        headers = {
            "Accept": "application/json",
            "Host": self.site,
            "X-Frappe-Site-Name": self.site,
        }
        if csrf is not None:
            headers["X-Frappe-CSRF-Token"] = csrf
        if authorization is not None:
            headers["Authorization"] = authorization
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode()
        if self.wsgi_client is not None:
            response = self.wsgi_client.open(path, method=method, headers=headers, data=body)
            try:
                self.last_headers = response.headers
                return response.status_code, response.get_json(silent=True) or {}
            finally:
                response.close()
        request = Request(self.base_url + path, data=body, headers=headers, method=method)
        try:
            response = self.opener.open(request, timeout=15)
        except HTTPError as error:
            response = error
        with response:
            self.last_headers = response.headers
            status = response.status
            try:
                response_body = json.load(response)
            except (ValueError, UnicodeError):
                response_body = {}
        return status, response_body

    def login(self, user, password):
        status, _ = self.request("POST", "/api/method/login", {"usr": user, "pwd": password})
        check_status("synthetic named login", status, 200)
        if self.wsgi_client is None:
            session, = [cookie for cookie in self.cookies if cookie.name == "sid"]
            assert session.secure and session.has_nonstandard_attr("HttpOnly"), "Unsafe registry session cookie."
        status, response = self.request("GET", f"/api/method/{PROBE_MODULE}.csrf_token")
        check_status("session CSRF bootstrap", status, 200)
        self.csrf = response.get("message")
        assert isinstance(self.csrf, str) and self.csrf, "No authenticated CSRF token returned."


def check_status(label, status, expected):
    allowed = (expected,) if isinstance(expected, int) else expected
    if status not in allowed:
        raise AssertionError(f"{label}: returned HTTP {status}, expected {allowed}.")


def check_http(base_url, site, sites_path, idle_expiry):
    password = read_password()
    check_registry_tls(require_tls_origin(base_url))

    probe = f"/api/method/{PROBE_MODULE}.authorization_probe"
    own = {"practice_id": PRACTICE_A, "office_id": OFFICE_A}
    other = {"practice_id": PRACTICE_B, "office_id": OFFICE_B}
    guest = HttpSession(base_url, site)
    check_status("guest denied", guest.request("POST", probe, own)[0], (401, 403))
    check_status(
        "guest cannot bootstrap CSRF", guest.request("GET", f"/api/method/{PROBE_MODULE}.csrf_token")[0],
        (401, 403),
    )

    registrar = HttpSession(base_url, site)
    registrar.login(REGISTRAR, password)
    check_status("GET probe denied", registrar.request("GET", probe)[0], (403, 405))
    for label, csrf in (("missing CSRF", None), ("invalid CSRF", "invalid-synthetic-token")):
        status, response = registrar.request("POST", probe, own, csrf=csrf)
        check_status(label, status, 400)
        assert response.get("exc_type") == "CSRFTokenError", f"{label} did not invoke Frappe CSRF check."

    status, response = registrar.request("POST", probe, own, csrf=registrar.csrf)
    check_status("active named registrar", status, 200)
    assert response.get("message") == {"role": ROLE, **own}, "Unexpected authorized scope."
    for label, selection in (
        ("different practice", other),
        ("office from another practice", {"practice_id": PRACTICE_A, "office_id": OFFICE_B}),
        ("revoked grant", {"practice_id": PRACTICE_A, "office_id": OFFICE_REVOKED}),
        ("practice-level use of an office grant", {"practice_id": PRACTICE_A}),
    ):
        check_status(label, registrar.request("POST", probe, selection, csrf=registrar.csrf)[0], 403)

    other_staff = HttpSession(base_url, site)
    other_staff.login(OTHER_REGISTRAR, password)
    check_status(
        "different registrar uses own practice",
        other_staff.request("POST", probe, other, csrf=other_staff.csrf)[0],
        200,
    )
    check_status(
        "different registrar cannot use this practice",
        other_staff.request("POST", probe, own, csrf=other_staff.csrf)[0],
        403,
    )

    manager = setup_only = None
    for user, label in ((SETUP_ONLY, "setup role alone"), (SYSTEM_MANAGER, "System Manager alone")):
        session = HttpSession(base_url, site)
        session.login(user, password)
        check_status(label, session.request("POST", probe, own, csrf=session.csrf)[0], 403)
        if user == SYSTEM_MANAGER:
            manager = session
        else:
            setup_only = session

    api_key, api_secret = credentials(password)
    api_token = f"token {api_key}:{api_secret}"
    api = HttpSession(base_url, site)
    query_session = "/api/method/frappe.auth.get_logged_user"
    status, response = api.request("GET", query_session, authorization=api_token)
    check_status("fixture API key works in Frappe", status, 200)
    assert response.get("message") == REGISTRAR, "Fixture API credential did not identify its user."
    check_status(
        "API key cannot use the browser-session registry transport",
        api.request("POST", probe, own, authorization=api_token)[0],
        403,
    )

    resources = (
        ("Registry Practice", PRACTICE_A),
        ("Registry Office", OFFICE_A),
        ("Registry Roster Binding", BINDING_A),
        ("Registry Staff Grant", GRANT_A),
    )
    for session in (registrar, manager):
        for doctype, name in resources:
            path = f"/api/resource/{quote(doctype, safe='')}/{quote(name, safe='')}"
            check_status("raw resource read", session.request("GET", path)[0], (403, 404))
            check_status(
                "raw resource update",
                session.request("PUT", path, {"active": 0}, csrf=session.csrf)[0],
                (403, 404),
            )
    check_status(
        "registry grant remains active after denied raw writes",
        registrar.request("POST", probe, own, csrf=registrar.csrf)[0],
        200,
    )
    print("PASS: Real Frappe sessions, CSRF, explicit scope, API-key denial, and raw resource denial")
    office_staff = HttpSession(base_url, site)
    office_staff.login(OFFICE_REGISTRAR, password)
    check_registry_api(registrar, other_staff, manager, setup_only, guest, office_staff, site, sites_path)
    registrar = check_audit_publication_retry(registrar, password, sites_path)
    desk_only = HttpSession(base_url, site)
    desk_only.login(DESK_ONLY, password)
    check_bound_patient(registrar, other_staff, setup_only, manager, desk_only, office_staff, sites_path)
    dual_role_patient = check_guarantor_reuse(registrar, office_staff, other_staff, manager)
    family = check_distinct_guarantor(registrar, manager)
    expired_assignment = check_guarantor_assignment(registrar, office_staff, manager, sites_path)
    role_reader = HttpSession(base_url, site)
    role_reader.login(GUARANTOR_READER, password)
    check_guarantor_role_read(registrar, role_reader, office_staff, other_staff, setup_only, manager,
                              dual_role_patient, expired_assignment)
    check_confidential_communication(registrar, office_staff, manager, dual_role_patient)
    check_guarantor_contact_review(registrar, office_staff, manager, expired_assignment)
    own_staff = HttpSession(base_url, site)
    own_staff.login(AUTHORITY_STAFF, password)
    check_own_coverage_review(own_staff, office_staff, other_staff, manager)
    guarantor_reviewer = HttpSession(base_url, site)
    guarantor_reviewer.login(AUTHORITY_GUARANTOR_REVIEWER, password)
    check_own_guarantor_review(own_staff, guarantor_reviewer, other_staff, manager)
    check_owner_link_recording(registrar, office_staff, own_staff, other_staff, manager, password, sites_path)
    check_owner_ending_review(registrar, office_staff, own_staff, other_staff, role_reader, manager)
    check_owner_error_fallback(registrar, other_staff, manager)
    check_owner_link_changes(registrar, office_staff, own_staff, other_staff, manager)
    check_existing_guarantor_assignment(registrar, office_staff, manager)
    check_nonself_coverage(registrar, office_staff, other_staff, manager)
    check_subscriber_reactivation(registrar, office_staff, manager)
    check_registration_race(registrar, other_staff, password, sites_path)
    check_candidate_pages(registrar, office_staff, manager)
    check_guarantor_pages(registrar, sites_path)
    check_linked_role_guard(registrar, office_staff, setup_only, role_reader, own_staff, manager)
    check_linked_safeguards(registrar, office_staff, role_reader, manager, password)
    retirement_id = check_duplicate_retirement(registrar, office_staff, role_reader, setup_only, manager)
    check_mistaken_retirement(registrar, office_staff, role_reader, manager)
    check_unfinished_visit_retirement(registrar, office_staff, role_reader, manager, sites_path)
    check_link_boundary_effects(registrar, role_reader, office_staff, manager)
    check_retired_encounter_charge(registrar, role_reader, manager, retirement_id)
    check_same_person_registration_race(registrar, office_staff, manager, sites_path)
    check_patient_lifecycle(registrar, role_reader, other_staff, manager, dual_role_patient)
    check_own_patient_lifecycle(own_staff, office_staff, other_staff, manager)
    check_hard_delete_eligibility(registrar, office_staff, other_staff, manager, sites_path)
    check_hard_delete_removal(registrar, office_staff, manager)
    check_backup_replay(registrar, office_staff, manager, sites_path)
    check_payer_identity_projection(registrar, office_staff, other_staff, sites_path, password)
    check_colorado_25_claim_batch(registrar.base_url, site, sites_path, password)
    check_claim_coverage_history(registrar.base_url, site, sites_path, password)
    check_survivor_billing(registrar.base_url, site, sites_path, password)
    check_prior_visit_release(registrar.base_url, site, sites_path, password, family)
    run_audit_fixture(manager, "inspect-sanctioned-redaction")
    print("PASS: Patient audit redaction and tombstone commit atomically and detect resurrected data")
    check_idle_expiry(base_url, site, password, sites_path, idle_expiry)


def set_disposable_idle_expiry(frappe, expiry):
    from frappe.sessions import get_expiry_period

    settings = frappe.get_single("System Settings")
    # The standalone bench does not run the setup wizard that fills these fields.
    settings.language = settings.language or "en"
    settings.time_zone = settings.time_zone or "UTC"
    settings.session_expiry = expiry
    settings.save()
    frappe.db.commit()
    assert get_expiry_period() == f"{expiry}:00"


def wait_for_idle_window(start, wall_start, seconds, wall_time=time, *, before=None):
    """Wait for both clocks and record elapsed durations only on the disposable bench."""
    watchdog = seconds + 30
    limit = min(watchdog, before) if before is not None else watchdog
    while True:
        wall_elapsed = wall_time() - wall_start
        elapsed = monotonic() - start
        remaining = seconds - min(elapsed, wall_elapsed)
        budget = limit - max(elapsed, wall_elapsed)
        missed = budget <= 0
        if missed or remaining <= 0:
            break
        sleep(min(remaining, budget))

    print("BENCH_CLOCK", json.dumps({
        "target_ms": int(seconds * 1000),
        "elapsed_ms": int(elapsed * 1000),
        "wall_ms": int(wall_elapsed * 1000),
        "outcome": "missed" if missed else "reached",
    }), flush=True)
    if missed:
        raise AssertionError("The disposable site's clock missed the idle observation window.")


def check_idle_expiry(base_url, site, password, sites_path, expected_expiry):
    import frappe
    from frappe.sessions import get_expiry_in_seconds, get_expiry_period

    from open_practice.registry.audit import verify_practice

    frappe.init(site=site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    frappe.set_user("Administrator")
    try:
        require_disposable_site(frappe)
        actual_expiry = get_expiry_period()
        assert actual_expiry == f"{expected_expiry}:00", (
            f"Expected the pinned registry idle policy {expected_expiry}, found {actual_expiry}."
        )
        registrar = HttpSession(base_url, site)
        registrar.login(REGISTRAR, password)
        identity = {"practice_id": PRACTICE_A, "legal_name": {"single": "Synthetic Idle Session Case"},
                    "birth_date": SYNTHETIC_DOB}
        match = api_ok(registrar, "search_candidates", identity)
        patient = api_ok(registrar, "register_patient", {
            **identity, "office_id": OFFICE_A, "registration_mode": "new_party", "match_check": match["match_check"],
            "administrative_sex": "unknown",
        }, key="synthetic-idle-expiry-registration")
        subject = {"practice_id": PRACTICE_A, "patient_id": patient["patient_id"]}
        change = {**subject, "expected_revision": patient["revision"], "changes": {"preferred_language": "es"}}

        # Use a short real interval only on the disposable site. Keep the active
        # control above the engine's half-window refresh threshold.
        set_disposable_idle_expiry(frappe, "00:01")
        try:
            short_expiry = get_expiry_in_seconds()
            idle_read, idle_write, active = (HttpSession(base_url, site) for _ in range(3))
            for session in (idle_read, idle_write, active):
                session.login(REGISTRAR, password)
                assert api_ok(session, "read_patient", subject)["revision"] == patient["revision"]
            # Use the storage identifier for database checks and keep the HTTP cookies intact.
            from frappe import sessions

            hash_sid = getattr(sessions, "hash_sid", None)
            idle_session_ids = []
            for session in (idle_read, idle_write):
                cookie, = [item for item in session.cookies if item.name == "sid"]
                # Send the original cookie even after the client's expiry so
                # the protected request must be rejected by Frappe itself.
                cookie.expires = None
                idle_session_ids.append(hash_sid(cookie.value) if hash_sid else cookie.value)
            assert len(set(idle_session_ids)) == 2, "Expected two distinct idle sessions."
            idle_at, wall_start = monotonic(), time()
            wait_for_idle_window(idle_at, wall_start, short_expiry * 0.65, before=short_expiry)
            assert api_ok(active, "read_patient", subject)["revision"] == patient["revision"]
            assert all(frappe.db.get_value("Sessions", {"sid": sid}, "sid", order_by=None, for_update=True)
                       for sid in idle_session_ids), "The idle test requires existing server sessions."
            before = verify_practice(PRACTICE_A)
            frappe.db.commit()
            wait_for_idle_window(idle_at, wall_start, short_expiry + 1)

            for session, operation, request in ((idle_read, "read_patient", subject),
                                                (idle_write, "update_patient", change)):
                status, response = session.request(
                    "POST", f"{REGISTRY_API}.{operation}", {"request": request}, csrf=session.csrf,
                    idempotency_key="synthetic-idle-denied-write" if operation == "update_patient" else None,
                )
                check_status(f"idle named session cannot {operation}", status, (401, 403))
                assert "no-store" in session.last_headers.get("Cache-Control", "").lower()
                body = json.dumps(response)
                assert patient["patient_id"] not in body and "Synthetic Idle Session Case" not in body
                assert SYNTHETIC_DOB not in body and '"result"' not in body
            assert all(not frappe.db.get_value("Sessions", {"sid": sid}, "sid", order_by=None, for_update=True)
                       for sid in idle_session_ids), "Frappe did not invalidate both expired server sessions."
            assert verify_practice(PRACTICE_A) == before, "An expired request changed the anchored registry trail."
            frappe.db.commit()
            control = api_ok(active, "read_patient", subject)
            assert control["revision"] == patient["revision"]
            assert control["preferred_language"] == patient["preferred_language"]
        finally:
            set_disposable_idle_expiry(frappe, expected_expiry)
        print("PASS: Idle Frappe sessions cannot read or write the registry while recent activity keeps a session valid")
    finally:
        frappe.destroy()



def _wait_for_practice_locks(frappe, practice, expected=2):
    _wait_for_registry_locks(frappe, "tabregistry practice", practice, expected)


def _wait_for_registry_locks(frappe, table, record, expected):
    deadline = monotonic() + 10
    while monotonic() < deadline:
        waiting = set()
        for connection in frappe.db.sql("SHOW FULL PROCESSLIST", as_dict=True):
            query = (connection.Info or "").lower()
            if table in query and record.casefold() in query and "for update" in query:
                waiting.add(connection.Id)
        if len(waiting) == expected:
            return
        sleep(0.05)
    raise AssertionError(f"{expected} requests did not reach the held MariaDB lock on {table}.")


def check_hard_delete_eligibility(registrar, verifier, ungranted, manager, sites_path):
    import frappe

    from open_practice.registry import audit

    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    practice = scope["practice_id"]
    run_audit_fixture(manager, "seed-hard-delete-grants")

    def register(label):
        identity = {"practice_id": practice, "legal_name": {"single": f"Synthetic Hard Delete {label}"},
                    "birth_date": SYNTHETIC_DOB}
        match = api_ok(registrar, "search_candidates", identity)
        return api_ok(registrar, "register_patient", {
            **identity, **scope, "administrative_sex": "unknown", "registration_mode": "new_party",
            "match_check": match["match_check"],
        }, key="synthetic-delete-registrar-" + label)

    def request_for(patient):
        return {"practice_id": practice, "kind": "hard_delete", "proposed_action": {
            "patient_id": patient["patient_id"], "expected_revision": patient["revision"],
            "reason_code": "recorded_in_error",
        }}

    def confirm(staff, payload):
        return staff.request("POST", f"/api/method/{PROBE_MODULE}.hard_delete_eligibility",
                             {"request": payload}, csrf=staff.csrf)

    patient = register("candidate")
    patient_id = patient["patient_id"]
    proposal = request_for(patient)
    api_error(ungranted, "open_review", proposal, status=403, code="permission_denied",
              key="synthetic-delete-ungranted")
    api_error(registrar, "open_review", {**proposal, "proposed_action": {
        **proposal["proposed_action"], "reason_code": "other",
    }}, status=400, code="invalid_request", key="synthetic-delete-wrong-reason")
    for case, expected in (("missing", "dependency_unavailable"), ("expired-lifetime", "dependency_unavailable"),
                           ("unknown-lifetime", "dependency_unavailable"), ("historical-ehr", "linked_activity"),
                           ("conflicting-ledger", "linked_activity")):
        if case != "missing":
            run_audit_fixture(manager, "seed-" + case, patient_id=patient_id)
        api_error(registrar, "open_review", proposal, status=409, code=expected, key="synthetic-delete-" + case)

    for case in ("historical-edge", "open-identity-review", "prior-appointment"):
        subject = register(case)
        if case == "prior-appointment":
            day = "2025-07-11"
            clinic = next(row for row in api_ok(registrar, "list_sessions", {**scope, "day": day})["locations"]
                          if row["kind"] == "clinic")
            api_ok(registrar, "book_session", {**scope, "provider_id": RENDERER, "patient_id": subject["patient_id"],
                                              "location_id": clinic["location_id"], "day": day,
                                              "time": "17:15", "mode": "in-person"})
        else:
            run_audit_fixture(manager, "seed-" + case, patient_id=subject["patient_id"])
        api_error(registrar, "open_review", request_for(subject), status=409, code="linked_activity",
                  key="synthetic-delete-" + case)
        if case == "open-identity-review":
            run_audit_fixture(manager, "close-fixture-identity-review", patient_id=subject["patient_id"])

    run_audit_fixture(manager, "seed-clear-lifetime", patient_id=patient_id)

    def comparison(key):
        review = api_ok(registrar, "open_review", proposal, key=key)
        assert review["status"] == "pending" and review["route"] == "independent"
        assert api_ok(registrar, "open_review", proposal, key=key) == review
        target = {"practice_id": practice, "kind": "hard_delete", "review_id": review["review_id"]}
        proposed = api_ok(registrar, "read_review", target)
        assert proposed["eligible"] and not proposed["can_confirm_eligibility"] and proposed["comparison"] is None
        inspected = api_ok(verifier, "read_review", target)
        assert inspected["eligible"] and inspected["can_confirm_eligibility"] and inspected["comparison"]
        return {"practice_id": practice, "review_id": review["review_id"], "review_revision": review["review_revision"],
                **proposal["proposed_action"], "confirmed_scope": True, "comparison": inspected["comparison"]}

    command = comparison("synthetic-delete-comparison")
    status, response = confirm(registrar, command)
    assert status == 409 and response["message"]["code"] == "action_held"
    status, response = confirm(verifier, {**command, "confirmed_scope": False})
    assert status == 400 and response["message"]["code"] == "invalid_request"
    status, response = confirm(verifier, command)
    assert status == 200 and response["message"]["result"] == {
        "eligible": True, "route": "independent", "patient_id": patient_id,
    }
    run_audit_fixture(manager, "seed-refreshed-lifetime", patient_id=patient_id)
    status, response = confirm(verifier, command)
    assert status == 409 and response["message"]["code"] == "stale_revision"
    command = comparison("synthetic-delete-race")

    frappe.init(site=registrar.site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        require_disposable_site(frappe)
        assert frappe.db.get_value("Registry Practice", practice, "name", for_update=True) == practice
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                waiting = pool.submit(confirm, verifier, command)
                _wait_for_practice_locks(frappe, practice, expected=1)
                record = patient_id + "-delete-evidence"
                history = json.loads(frappe.db.get_value("Registry Retirement Evidence", record, "lifetime_activity_json"))
                history["legal_hold"] = "present"
                frappe.db.set_value("Registry Retirement Evidence", record, "lifetime_activity_json", json.dumps(history))
                frappe.db.commit()
            finally:
                frappe.db.rollback()
            status, response = waiting.result()
        assert status == 409 and response["message"]["code"] == "linked_activity"
        assert frappe.db.get_value("Registry Patient Role", patient_id, "revision_token") == patient["revision"]
        assert frappe.db.get_value("Registry Own Record Review", command["review_id"], "state") == "pending"
        events = [json.loads(raw) for (raw,) in frappe.db.get_values(
            "Registry Audit Event", {"practice": practice}, "metadata", for_update=True,
        )]
        refusal, = [event for event in events if event["action"] == "hold_hard_delete"
                    and event["reason_code"] == "linked_activity" and command["review_id"] in event["subjects"]]
        assert refusal["actor_id"] == "synthetic-registered-practice-reader"
        audit.verify_practice(practice)
    finally:
        frappe.destroy()
    print("PASS: Named hard-delete eligibility refuses lifetime activity, missing evidence, and a concurrent hold")


def check_hard_delete_removal(registrar, verifier, manager):
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    practice = scope["practice_id"]

    def register(label):
        identity = {"practice_id": practice, "legal_name": {"single": f"Synthetic Removal {label}"},
                    "birth_date": SYNTHETIC_DOB}
        match = api_ok(registrar, "search_candidates", identity)
        return api_ok(registrar, "register_patient", {
            **identity, **scope, "administrative_sex": "unknown", "registration_mode": "new_party",
            "match_check": match["match_check"],
        }, key="synthetic-removal-register-" + label)

    for label in ("Standalone", "Guarantor"):
        patient = register(label)
        patient_id = patient["patient_id"]
        target = {"practice_id": practice, "patient_id": patient_id}
        if label == "Guarantor":
            child = register("Dependent")
        changed = api_ok(registrar, "change_patient_fact", fact_request(
            target, patient["revision"], "email", "2025-02-14",
            values={"address": "synthetic-patient-only@registry.test"},
        ), key="synthetic-removal-patient-contact-" + label)
        changed = api_ok(registrar, "change_patient_fact", fact_request(
            target, changed["revision"], "coverage", "2025-02-15", values={
                "payer_party_id": SCOPE_PAYER, "member_id": "SYNTHETIC-UNUSED-COVERAGE",
                "priority": "primary", "subscriber": "self", "relationship": "self",
            },
        ), key="synthetic-removal-coverage-" + label)
        changed = api_ok(registrar, "change_patient_fact", fact_request(
            target, changed["revision"], "guarantor_assignment", "2025-02-15",
            values={"relationship": "self"},
        ), key="synthetic-removal-self-guarantor-" + label)
        run_audit_fixture(manager, "seed-clear-lifetime", patient_id=patient_id)
        request = {**target, "expected_revision": changed["revision"], "reason_code": "recorded_in_error"}
        opened = api_ok(registrar, "open_review", {
            "practice_id": practice, "kind": "hard_delete",
            "proposed_action": {key: value for key, value in request.items() if key != "practice_id"},
        }, key="synthetic-removal-review-" + label)
        review_scope = {
            "practice_id": practice, "kind": "hard_delete", "review_id": opened["review_id"],
        }
        comparison = api_ok(verifier, "read_review", review_scope)
        assert comparison["can_confirm_eligibility"] and comparison["removal_scope"]
        command = {**request, "review_id": opened["review_id"], "review_revision": opened["review_revision"],
                   "confirmed_scope": True, "comparison": comparison["comparison"]}
        key = "synthetic-removal-command-" + label
        if label == "Guarantor":
            run_audit_fixture(manager, "seed-independent-guarantor:" + child["patient_id"], patient_id=patient_id)
            api_error(verifier, "hard_delete_patient", command, status=409, code="stale_revision", key=key + "-stale")
            comparison = api_ok(verifier, "read_review", review_scope)
            assert comparison["can_confirm_eligibility"] and comparison["removal_scope"]["retained"]
            command["comparison"] = comparison["comparison"]
        receipt = api_ok(verifier, "hard_delete_patient", command, key=key)
        assert receipt["patient_id"] == patient_id and receipt["tombstone_id"]
        assert receipt["backup_copies"] == "age_out_on_backup_schedule"
        assert receipt["removal_scope"] == comparison["removal_scope"]
        assert {"patient_contacts", "patient_coverage", "patient_guarantor_assignment"} <= set(
            receipt["removal_scope"]["removed"]
        )
        assert bool(receipt["removal_scope"]["retained"]) == (label == "Guarantor")
        assert api_ok(verifier, "hard_delete_patient", command, key=key) == receipt
        api_error(verifier, "hard_delete_patient", {**command, "confirmed_scope": False},
                  status=409, code="idempotency_conflict", key=key)
        api_error(registrar, "read_patient", target, status=404, code="not_found")
        assert "synthetic-patient-only@registry.test" not in json.dumps(receipt)
        if label == "Guarantor":
            remaining = api_ok(registrar, "read_patient", {"practice_id": practice, "patient_id": child["patient_id"]})
            assert remaining["guarantor"] == {"party_id": patient["party_id"], "relationship": "parent"}
        run_audit_fixture(manager, "inspect-guarded-removal:" + patient["party_id"], patient_id=patient_id)
    print("PASS: Guarded hard deletion removes an eligible role and preserves an independent guarantor")


def check_backup_replay(registrar, reviewer, manager, sites_path):
    """Restore a real encrypted snapshot and reapply later protective decisions."""
    from subprocess import run
    from tempfile import TemporaryDirectory
    from unittest import TestCase

    import frappe
    from frappe import app
    from frappe.installer import update_site_config
    from frappe.utils.background_jobs import execute_job
    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    from open_practice.registry import audit, charge_reconciliation, patients, privacy, protective_effects, recovery
    from open_practice.registry.api.v1 import _handle_key, _practice_day
    from open_practice.registry.context import RegistryAccessDenied
    from open_practice.registry.frappe_context import resolve_staff_actor

    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    practice = scope["practice_id"]
    checks = TestCase()
    sites_path = Path(sites_path).resolve()
    bench_dir = sites_path.parent

    def assert_encrypted_backup(path):
        assert recovery.verify_database_backup_encryption(str(path)) == {"encryption": "verified"}

    def register(label):
        identity = {"practice_id": practice, "legal_name": {"single": "Synthetic Recovery " + label},
                    "birth_date": SYNTHETIC_DOB}
        match = api_ok(registrar, "search_candidates", identity)
        return api_ok(registrar, "register_patient", {
            **identity, **scope, "administrative_sex": "unknown", "registration_mode": "new_party",
            "match_check": match["match_check"],
        }, key="synthetic-recovery-register-" + label)

    patient, dependent = register("Guarantor"), register("Dependent")
    subject = {"practice_id": practice, "patient_id": patient["patient_id"]}
    contact = api_ok(registrar, "change_patient_fact", fact_request(
        subject, patient["revision"], "email", "2025-02-13",
        values={"address": "synthetic-removed-recovery@registry.test"},
    ), key="synthetic-recovery-patient-contact")
    updated = api_ok(registrar, "change_patient_fact", fact_request(
        subject, contact["revision"], "guarantor_assignment", "2025-02-14", values={"relationship": "self"},
    ), key="synthetic-recovery-self-assignment")
    run_audit_fixture(manager, "seed-independent-guarantor:" + dependent["patient_id"], patient_id=patient["patient_id"])
    run_audit_fixture(manager, "seed-clear-lifetime", patient_id=patient["patient_id"])
    proposal = {**subject, "expected_revision": updated["revision"], "reason_code": "recorded_in_error"}
    review = api_ok(registrar, "open_review", {
        "practice_id": practice, "kind": "hard_delete",
        "proposed_action": {key: value for key, value in proposal.items() if key != "practice_id"},
    }, key="synthetic-recovery-review")
    comparison = api_ok(reviewer, "read_review", {
        "practice_id": practice, "kind": "hard_delete", "review_id": review["review_id"],
    })
    assert comparison["can_confirm_eligibility"] and comparison["removal_scope"]["retained"]
    revoked_grant = "synthetic-recovery-other-office-read"
    revoked_user = "synthetic.recovery-reader@registry.test"
    revoked_binding = "synthetic-recovery-reader-roster"
    legacy_work = "synthetic-legacy-recovery-charge"
    operator_roster = "synthetic-registered-practice-reader"
    revoked_scope = {"practice_id": practice, "office_id": OTHER_GUARANTOR_OFFICE, "capability": "patient.read"}
    delivery = {"practice_id": practice, "patient_id": dependent["patient_id"], "role": "patient",
                "channel": "email", "contact_ref": "synthetic-recovery-undeliverable"}

    def assert_access_revoked():
        assert frappe.db.get_value("Registry Staff Grant", revoked_grant, "active") == 0
        try:
            resolve_staff_actor(revoked_user, **revoked_scope)
        except RegistryAccessDenied:
            return
        raise AssertionError("The revoked grant still authorizes its original scope.")

    def capture_source_checkpoints(anchor_dir):
        checkpoints = {}
        for scope_row in frappe.get_all("Registry Practice", fields=["name"], order_by="name asc"):
            ref = scope_row.name
            sequence, digest = audit.verified_checkpoint(ref)
            checkpoints[ref] = {"expected_sequence": sequence, "expected_digest": digest}
            source_anchor = audit._anchor_path(ref)
            target_anchor = anchor_dir / source_anchor.name
            target_anchor.write_bytes(source_anchor.read_bytes())
            target_anchor.chmod(0o600)
        return checkpoints

    def bench(site_name, *args):
        run(["bench", "--site", site_name, *args], check=True, cwd=bench_dir)

    restored_site = RECOVERY_SITE
    acceptance = [sys.executable, str(Path(__file__).resolve())]

    def restore_backup(path):
        run([*acceptance, "restore-site", "--site", restored_site, "--backup", str(path)],
            check=True, cwd=sites_path)

    with TemporaryDirectory(prefix="openpractice-recovery-") as temporary:
        work = Path(temporary)
        backup = work / "database-enc.sql.gz"
        anchor_dir = work / "independent-anchor"
        anchor_dir.mkdir(mode=0o700)

        frappe.init(site=registrar.site, sites_path=str(sites_path))
        frappe.connect()
        try:
            require_disposable_site(frappe)
            seed_user(frappe, revoked_user, read_password())
            seed_staff_party(frappe, practice, "synthetic-recovery-reader-party", "Synthetic Recovery Reader")
            insert_fixture(
                frappe, "Registry Roster Binding", revoked_binding, user=revoked_user, practice=practice,
                party_id="synthetic-recovery-reader-party", actor_kind="human", active=1,
            )
            insert_fixture(
                frappe, "Registry Staff Grant", revoked_grant, roster_binding=revoked_binding,
                capability="patient.read", role=ROLE, office=OTHER_GUARANTOR_OFFICE, active=1,
            )
            legacy_actor = resolve_staff_actor(REGISTRAR, practice_id=practice, office_id=scope["office_id"],
                                               capability=privacy.RESOLVE_CAPABILITY, for_update=True)
            first, second = sorted((dependent["patient_id"], GUARANTOR_CHILD))
            event = audit.record_event(
                legacy_actor, action="hold_charge_for_reconciliation", request_id="synthetic-legacy-charge",
                subjects=[legacy_work, first, second], reason_code="same_date",
                after={"service_on": "2024-01-14", "filing_on": "2027-01-13", "work_state": "held"},
            )
            insert_fixture(
                frappe, charge_reconciliation.WORK, legacy_work, practice=practice, patient_a=first, patient_b=second,
                service_on="2024-01-14", filing_on="2027-01-13", kind="same_date",
                owner_roster=legacy_actor.roster_id, state="held", audit_event=event,
            )
            frappe.db.set_single_value("System Settings", "encrypt_backup", 1)
            update_site_config("backup_encryption_key", secrets.token_hex(32))
            audit.commit_and_anchor(practice)
            assert resolve_staff_actor(revoked_user, **revoked_scope).roster_id == revoked_binding
        finally:
            frappe.destroy()
        bench(registrar.site, "execute", "open_practice.registry.recovery.check_database_backup_settings")
        bench(registrar.site, "backup", "--backup-path", str(work), "--backup-path-db", str(backup),
              "--ignore-backup-conf")
        frappe.init(site=registrar.site, sites_path=str(sites_path))
        try:
            assert_encrypted_backup(backup)
            plain = work / "synthetic-unencrypted.sql"
            plain.write_text("SELECT 1;", encoding="ascii")
            with checks.assertRaises(recovery.RecoveryUnavailable):
                recovery.verify_database_backup_encryption(str(plain))
            print("PASS: Offline backup verification authenticates native AES encryption and rejects plaintext.")
        finally:
            frappe.destroy()
        with backup.open("rb") as source:
            sealed_digest = hashlib.file_digest(source, "sha256").hexdigest()

        held = api_ok(registrar, "resolve_contact_delivery", delivery)
        assert held == {"status": "held", "work_id": held["work_id"]}
        receipt = api_ok(reviewer, "hard_delete_patient", {
            **proposal, "review_id": review["review_id"], "review_revision": review["review_revision"],
            "confirmed_scope": True, "comparison": comparison["comparison"],
        }, key="synthetic-recovery-removal")
        frappe.init(site=registrar.site, sites_path=str(sites_path))
        frappe.connect()
        try:
            require_disposable_site(frappe)
            revocation = protective_effects.revoke_grant(
                practice, revoked_grant, operator_roster=operator_roster,
            )
            assert_access_revoked()
            checkpoints = capture_source_checkpoints(anchor_dir)
            request = checkpoints[practice]
            source_anchor = audit._anchor_path(practice)
            anchor_bytes = source_anchor.read_bytes()
            assert b"synthetic-recovery-undeliverable" not in anchor_bytes
            assert revoked_user.encode() not in anchor_bytes
            target_anchor = anchor_dir / source_anchor.name
            key_file = frappe.conf.get("registry_audit_key_file")
            assert key_file and not frappe.conf.get("registry_audit_key")
            recovery_configuration = {
                "registry_audit_key_file": key_file,
                "backup_encryption_key": frappe.conf.backup_encryption_key,
                "registry_audit_anchor_dir": str(anchor_dir),
                "registry_bench_acceptance": 1,
                "registry_recovery_quarantine": 1,
            }
            assert recovery_configuration["backup_encryption_key"]
        finally:
            frappe.destroy()

        run([*acceptance, "create-site", "--site", restored_site], check=True, cwd=sites_path)
        config_path = sites_path / restored_site / "site_config.json"
        target_config = json.loads(config_path.read_text(encoding="utf-8"))
        config_path.write_text(json.dumps({**target_config, **recovery_configuration}), encoding="utf-8")
        config_path.chmod(0o600)
        restore_backup(backup)
        with backup.open("rb") as sealed:
            assert hashlib.file_digest(sealed, "sha256").hexdigest() == sealed_digest, "Encrypted backup changed after import."

        def refresh_worker_config():
            # One process plays successive workers during this offline rehearsal.
            if frappe.__version__.startswith("16."):
                from frappe.config import clear_site_config_cache

                clear_site_config_cache()

        def assert_quarantine():
            refresh_worker_config()
            assert json.loads(config_path.read_bytes())["registry_recovery_quarantine"] == 1
            with patch.object(app, "_sites_path", str(sites_path)):
                response = Client(app.application, Response).get(
                    "/api/method/ping", headers={"X-Frappe-Site-Name": restored_site},
                )
                try:
                    assert response.status_code == 503, f"Expected recovery quarantine, got HTTP {response.status_code}."
                finally:
                    response.close()

        assert_quarantine()
        from frappe.migrate import SiteMigration

        migration = SiteMigration(skip_search_index=True)
        failure = RuntimeError("Synthetic post-schema migration failure.")
        with patch.object(migration, "post_schema_updates", side_effect=failure):
            try:
                migration.run(restored_site)
            except RuntimeError as error:
                if error is not failure:
                    raise
            else:
                raise AssertionError("The synthetic migration was expected to fail.")
        assert_quarantine()
        bench(restored_site, "migrate", "--skip-search-index")
        assert_quarantine()

        frappe.init(site=restored_site, sites_path=str(sites_path))
        frappe.connect()
        try:
            assert frappe.local.site == restored_site
            assert getattr(frappe.local, "request", None) is None
            assert frappe.db.exists("Registry Patient Role", patient["patient_id"])
            assert resolve_staff_actor(revoked_user, **revoked_scope).roster_id == revoked_binding
            assert not frappe.db.exists(privacy.HOLD, held["work_id"])
            removal_evidence = audit.removal_record(practice, receipt["tombstone_id"])
            refs = removal_evidence["events"][0]["redactions"]
            assert refs and all(frappe.db.exists("Registry Audit Value", ref["value_id"]) for ref in refs)
            try:
                audit.verify_practice(practice)
            except audit.AuditUnavailable:
                frappe.db.rollback()
            else:
                raise AssertionError("The old backup matched the newer independent audit checkpoint.")

            replayed = recovery.replay_registry(practice, **request)
            assert replayed["replayed_tombstones"] == [receipt["tombstone_id"]]
            assert len(replayed["replayed_protections"]) == 2
            assert replayed["replayed_protections"][-1] == revocation["event_id"]
            assert_access_revoked()
            event = json.loads(frappe.db.get_value("Registry Audit Event", revocation["event_id"], "metadata"))
            assert event["actor_id"] == operator_roster
            assert resolve_staff_actor(REGISTRAR, practice_id=practice, office_id=scope["office_id"],
                                       capability="patient.read")
            assert audit.verified_checkpoint(practice) == (request["expected_sequence"], request["expected_digest"])
            repeated = recovery.replay_registry(practice, **request)
            assert repeated["replayed_tombstones"] == repeated["replayed_protections"] == []
            assert frappe.db.get_value(charge_reconciliation.WORK, legacy_work, "state") == "held"
            with checks.assertRaisesRegex(recovery.RecoveryUnavailable, "work inventory"):
                recovery.verify_recovery_ready(checkpoints)
            with checks.assertRaisesRegex(recovery.RecoveryUnavailable, "do not cover every restored practice"):
                recovery.verify_recovery_ready({key: head for key, head in checkpoints.items() if key != practice})
            assert not frappe.db.exists("Registry Patient Role", patient["patient_id"])
            assert not frappe.db.exists("Registry Contact Version", {"patient": patient["patient_id"]})
            for ref in refs:
                assert not frappe.db.exists("Registry Audit Value", ref["value_id"])
                assert not frappe.db.exists("Registry Audit Key", ref["value_id"])
            assert frappe.db.exists("Registry Party", patient["party_id"])
            assert frappe.db.exists("Registry Guarantor Assignment", {
                "practice": practice, "patient": dependent["patient_id"], "guarantor_party": patient["party_id"],
                "relationship": "parent",
            })
            account = frappe.db.get_value("Registry Guarantor Account", {
                "practice": practice, "party": patient["party_id"],
            }, "contact_value")
            assert account == "synthetic-independent@registry.test"
            target = patients.get_patient(practice, dependent["patient_id"])
            actor = resolve_staff_actor(REGISTRAR, practice_id=practice, office_id=target["office_id"],
                                        capability=privacy.RESOLVE_CAPABILITY)
            assert privacy.resolve(
                target, actor, role=delivery["role"], channel=delivery["channel"],
                contact_ref=delivery["contact_ref"], day=_practice_day(practice),
                request_id="synthetic-restored-hold-probe", tokens=_handle_key(),
            ) == held
            # The probe is readback only. Keep the independently reproduced head.
            frappe.db.rollback()

            outbound_attempts = []
            try:
                execute_job(restored_site, lambda: outbound_attempts.append("synthetic delivery"),
                            event=None, job_name="synthetic-recovery-outbound", kwargs={}, is_async=False)
            except recovery.RecoveryUnavailable:
                pass
            else:
                raise AssertionError("The quarantined site allowed a background job.")
            assert outbound_attempts == []
        finally:
            frappe.destroy()
        assert_quarantine()
        assert target_anchor.read_bytes() == anchor_bytes

        frappe.init(site=registrar.site, sites_path=str(sites_path))
        frappe.connect()
        try:
            require_disposable_site(frappe)
            inventory_head = recovery.capture_legacy_inventory(practice, operator_roster=operator_roster, **request)
            assert inventory_head["expected_sequence"] == request["expected_sequence"] + 1
            assert recovery.capture_legacy_inventory(practice, operator_roster=operator_roster, **request) == inventory_head
            inventoried = capture_source_checkpoints(anchor_dir)
            assert inventoried[practice] == inventory_head
            journal = target_anchor.read_bytes()
            assert b"2024-01-14" not in journal and b"2027-01-13" not in journal
        finally:
            frappe.destroy()

        frappe.init(site=restored_site, sites_path=str(sites_path))
        frappe.connect()
        try:
            with checks.assertRaises(recovery.RecoveryUnavailable):
                recovery.capture_legacy_inventory(practice, operator_roster=operator_roster, **request)
            assert len(recovery.replay_registry(practice, **inventory_head)["replayed_protections"]) == 1
            assert recovery.verify_recovery_ready(inventoried) == {"verified_practices": len(inventoried)}
            frappe.db.set_value(charge_reconciliation.WORK, legacy_work, "state", "return_for_finalization")
            with checks.assertRaisesRegex(recovery.RecoveryUnavailable, "evidence failed verification"):
                recovery.verify_recovery_ready(inventoried)
            assert frappe.db.get_value(charge_reconciliation.WORK, legacy_work, "state") == "held"
        finally:
            frappe.destroy()
        assert_quarantine()

        # Additional post-snapshot work contains protected source data. Apply its
        # newer encrypted recovery point before interpreting the signed work state.
        frappe.init(site=registrar.site, sites_path=str(sites_path))
        frappe.connect()
        try:
            require_disposable_site(frappe)
            audit._lock_practice(practice)
            target = patients.get_patient(practice, dependent["patient_id"])
            actor = resolve_staff_actor(REGISTRAR, practice_id=practice, office_id=target["office_id"],
                                        capability=privacy.RESOLVE_CAPABILITY, for_update=True)
            work_id = charge_reconciliation._record(
                actor, (dependent["patient_id"], GUARANTOR_CHILD), "2024-03-19", "same_date", "2027-03-18",
                tokens=_handle_key(), request_id="synthetic-post-snapshot-charge",
                fact_ref="synthetic-private-charge-fact",
            )
            audit.commit_and_anchor(practice)
            latest_checkpoints = capture_source_checkpoints(anchor_dir)
            latest_anchor = target_anchor.read_bytes()
            assert b"2024-03-19" not in latest_anchor and b"synthetic-private-charge-fact" not in latest_anchor
        finally:
            frappe.destroy()

        frappe.init(site=restored_site, sites_path=str(sites_path))
        frappe.connect()
        try:
            with checks.assertRaises(recovery.RecoveryUnavailable):
                recovery.verify_recovery_ready(latest_checkpoints)
            with checks.assertRaisesRegex(recovery.RecoveryUnavailable, "do not cover the restored audit sequence"):
                recovery.replay_registry(practice, **latest_checkpoints[practice])
            assert not frappe.db.exists(charge_reconciliation.WORK, work_id)
        finally:
            frappe.destroy()
        assert_quarantine()
        current_backup = work / "current-enc.sql.gz"
        bench(registrar.site, "backup", "--backup-path", str(work), "--backup-path-db", str(current_backup),
              "--ignore-backup-conf")
        frappe.init(site=registrar.site, sites_path=str(sites_path))
        try:
            assert_encrypted_backup(current_backup)
        finally:
            frappe.destroy()
        restore_backup(current_backup)
        assert_quarantine()
        frappe.init(site=restored_site, sites_path=str(sites_path))
        frappe.connect()
        try:
            assert recovery.verify_recovery_ready(latest_checkpoints) == {"verified_practices": len(latest_checkpoints)}
            assert frappe.db.get_value(charge_reconciliation.WORK, work_id, "state") == "held"
            approval = "synthetic-registry-release-rehearsal"
            with checks.assertRaisesRegex(recovery.RecoveryUnavailable, "do not cover every restored practice"):
                recovery.release_recovery(
                    {key: head for key, head in latest_checkpoints.items() if key != practice}, approval_ref=approval,
                )
            frappe.db.set_value(charge_reconciliation.WORK, work_id, "state", "return_for_finalization")
            with checks.assertRaisesRegex(recovery.RecoveryUnavailable, "evidence failed verification"):
                recovery.release_recovery(latest_checkpoints, approval_ref=approval)
            assert frappe.db.get_value(charge_reconciliation.WORK, work_id, "state") == "held"
            assert json.loads(config_path.read_text(encoding="utf-8"))["registry_recovery_quarantine"] == 1
        finally:
            frappe.destroy()
        assert_quarantine()

        frappe.init(site=restored_site, sites_path=str(sites_path))
        frappe.connect()
        try:
            assert recovery.release_recovery(
                latest_checkpoints, approval_ref=approval,
            ) == {"verified_practices": len(latest_checkpoints), "approval_ref": approval}
            record = json.loads(config_path.read_text(encoding="utf-8"))["registry_recovery_quarantine"]
            assert record["approval_ref"] == approval and record["site"] == restored_site
        finally:
            frappe.destroy()
        assert target_anchor.read_bytes() == latest_anchor

        refresh_worker_config()
        # Bench serve is pinned to the source site. Use the multi-site Frappe
        # WSGI app directly so cookie-based requests resolve the restored site.
        with patch.object(app, "_sites_path", str(sites_path)), patch.object(app, "_site", None):
            restored_registrar = HttpSession(registrar.base_url, restored_site,
                                             wsgi_client=Client(app.application, Response))
            restored_registrar.login(REGISTRAR, read_password())
            restored_reader = HttpSession(registrar.base_url, restored_site,
                                          wsgi_client=Client(app.application, Response))
            restored_reader.login(revoked_user, read_password())
            dependent_subject = {"practice_id": practice, "patient_id": dependent["patient_id"]}
            projected = api_ok(restored_registrar, "read_patient", dependent_subject)
            assert projected["patient_id"] == dependent["patient_id"]
            assert projected["guarantor"] == {"party_id": patient["party_id"], "relationship": "parent"}
            api_error(restored_registrar, "read_patient", subject, status=404, code="not_found")
            api_error(restored_reader, "read_patient",
                      {"practice_id": practice, "patient_id": GUARANTOR_CHILD + "-other-office"},
                      status=403, code="permission_denied")
            assert api_ok(restored_registrar, "resolve_contact_delivery", delivery) == held

        worker_runs = []
        frappe.init(site=restored_site, sites_path=str(sites_path))
        frappe.connect()
        try:
            execute_job(restored_site, lambda: worker_runs.append("synthetic worker probe"),
                        event=None, job_name="synthetic-recovery-worker", kwargs={}, is_async=False)
            assert worker_runs == ["synthetic worker probe"]
            for charge in (legacy_work, work_id):
                assert frappe.db.get_value(charge_reconciliation.WORK, charge, "state") == "held"
            assert audit.verified_checkpoint(practice)[0] > latest_checkpoints[practice]["expected_sequence"]
        finally:
            frappe.destroy()
    print("PASS: Encrypted pre-delete backup replays the signed removal under HTTP and job quarantine.")
    print("PASS: Encrypted pre-revocation backup denies the revoked scope and preserves the held delivery.")
    print("PASS: Recovery remains quarantined across the injected migration failure and successful retry.")
    print("PASS: Recovery verifies all practice heads and refuses stale or altered post-snapshot charge work.")
    print("PASS: Legacy charge work blocks readiness until signed on the source and verified in quarantine.")
    print("PASS: Authorized isolated release restores permitted access and preserves revocation, deletion and held delivery.")


def check_registration_race(registrar, other_staff, password, sites_path):
    import frappe

    from open_practice.registry import audit, patients

    second = HttpSession(registrar.base_url, registrar.site)
    second.login(RACE_REGISTRAR, password)
    sessions = [registrar, second]
    subject = {"practice_id": PRACTICE_A, "legal_name": {"single": "Synthetic Concurrent Patient"},
               "birth_date": "1992-06-07"}
    keys = ["synthetic-concurrent-create-a", "synthetic-concurrent-create-b"]
    proposals = []
    for session in sessions:
        match = api_ok(session, "search_candidates", subject)
        assert match["items"] == [] and match["match_check"]
        proposals.append({**subject, "office_id": OFFICE_A, "match_check": match["match_check"],
                          "registration_mode": "new_party", "administrative_sex": "unknown"})
    assert proposals[0]["match_check"] != proposals[1]["match_check"]

    other_subject = {**subject, "practice_id": PRACTICE_B}
    other_match = api_ok(other_staff, "search_candidates", other_subject)
    assert other_match["items"] == []
    other_proposal = {**proposals[0], **other_subject, "office_id": OFFICE_B,
                      "match_check": other_match["match_check"]}

    frappe.init(site=registrar.site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        require_disposable_site(frappe)
        assert frappe.db.get_value("Registry Practice", PRACTICE_A, "name", for_update=True) == PRACTICE_A
        with ThreadPoolExecutor(max_workers=2) as pool:
            def submit_registration(index):
                session = sessions[index]
                return pool.submit(session.request, "POST", f"{REGISTRY_API}.register_patient",
                                   {"request": proposals[index]}, csrf=session.csrf, idempotency_key=keys[index])

            try:
                first_request = submit_registration(0)
                _wait_for_practice_locks(frappe, PRACTICE_A, expected=1)
                other_patient = api_ok(other_staff, "register_patient", other_proposal,
                                       key="synthetic-concurrent-create-other-practice")
                assert not first_request.done(), "The first practice's request stopped waiting on its lock."
                second_request = submit_registration(1)
                _wait_for_practice_locks(frappe, PRACTICE_A)
            finally:
                frappe.db.rollback()
            responses = [first_request.result(), second_request.result()]

        assert sorted(status for status, _ in responses) == [200, 409], "Expected one winner and one stale match."
        winner = next(index for index, (status, _) in enumerate(responses) if status == 200)
        loser = 1 - winner
        result = responses[winner][1]["message"]["result"]
        refused = responses[loser][1]["message"]
        assert refused["code"] == "refresh_search" and "result" not in refused
        refreshed = api_ok(sessions[loser], "search_candidates", subject)
        assert [row["patient_id"] for row in refreshed["items"]] == [result["patient_id"]]
        replay = api_ok(sessions[winner], "register_patient", proposals[winner], key=keys[winner])
        assert replay == {"patient_id": result["patient_id"], "revision": result["revision"]}

        identity = patients.parse_identity(subject["legal_name"], subject["birth_date"])
        assert frappe.db.count("Registry Party", {"practice": PRACTICE_A, "legal_name_key": identity["match_key"],
                                                  "birth_date": subject["birth_date"]}) == 1
        assert frappe.db.count("Registry Patient Role", {"practice": PRACTICE_A, "party": result["party_id"]}) == 1
        _, events = audit_fixture_events(frappe)
        creation, = [row for row in events if row["action"] == "register_patient"
                     and result["patient_id"] in row["subjects"]]
        assert creation["actor_id"] == [BINDING_A, RACE_BINDING][winner]
        audit.verify_practice(PRACTICE_A)
        assert other_patient["party_id"] != result["party_id"]
        assert frappe.db.get_value("Registry Patient Role", other_patient["patient_id"], "practice") == PRACTICE_B
        audit.verify_practice(PRACTICE_B)
    finally:
        frappe.destroy()
    print("PASS: Two registrars contended on MariaDB, created one patient, and refreshed the losing match check")
    print("PASS: A second practice committed its own registration while the first practice's MariaDB row was locked")


def check_owner_ending_review(manager, reviewer, recorded_owner, accountant, oversight, audit_tester):
    scopes = json.loads(OWNER_SCOPE_FILE.read_text(encoding="utf-8"))
    fresh = {"practice_id": scopes["fresh_practice_id"]}

    def record(party, day, key):
        return api_ok(manager, "change_owner_link", {
            **fresh, "action": "record", "owner_party_id": party, "effective_on": day,
            "source_ref": "synthetic-reviewed-owner-record",
        }, key=key)

    def ending(scope, row, day, reason="ownership_ended"):
        return {
            **scope, "action": "end", "owner_link_id": row["owner_link_id"],
            "expected_revision": row["revision"], "effective_on": day, "reason_code": reason,
            "source_ref": "synthetic-reviewed-owner-end",
        }

    def read_ending(scope, link):
        return next(row for row in api_ok(manager, "list_owner_links", scope)["items"]
                    if row["owner_link_id"] == link["owner_link_id"])

    def decision(scope, item, value):
        return {**scope, "review_id": item["review_id"], "review_revision": item["review_revision"],
                "decision": value}

    def escalations(session, scope):
        return api_ok(session, "list_owner_escalations", scope)["items"]

    def verify_escalation(item, *, kind, work_id, owner_roster, status):
        assert item == {
            "kind": kind, "work_id": work_id, "owner_roster": owner_roster,
            "status": status, "due_at": "2025-01-01T12:00:00Z",
        }

    owner = record(OWNER_SOLE_PARTY, "2025-04-01", "synthetic-reviewed-owner-a")
    proposed = ending(fresh, owner, "2025-05-01")
    pending = api_ok(manager, "open_owner_link_review", proposed, key="synthetic-open-own-owner-ending")
    assert pending["status"] == "pending" and pending["route"] == "independent"
    assert pending["owner_roster"] == OWNER_OTHER_ROSTER
    assert pending == api_ok(manager, "open_owner_link_review", proposed, key="synthetic-open-own-owner-ending")
    api_error(manager, "open_owner_link_review", {**proposed, "effective_on": "2025-05-02"},
              status=409, code="idempotency_conflict", key="synthetic-open-own-owner-ending")
    command = decision(fresh, pending, "approve")
    api_error(manager, "decide_owner_link_review", command, status=409, code="action_held")
    detail = api_ok(reviewer, "read_owner_link_review", {**fresh, "review_id": pending["review_id"]})
    assert detail["can_decide"] and detail["proposal"]["effective_on"] == "2025-05-01"
    assert read_ending(fresh, owner)["effective_through"] is None
    approved = api_ok(reviewer, "decide_owner_link_review", command)
    assert approved["status"] == "approved" and approved == api_ok(reviewer, "decide_owner_link_review", command)
    assert read_ending(fresh, owner)["effective_through"] == "2025-04-30"

    second = record(OWNER_SOLE_PARTY, "2025-06-01", "synthetic-reviewed-owner-b")
    run_audit_fixture(audit_tester, "disable-other-owner-manager")
    held = api_ok(manager, "open_owner_link_review", ending(fresh, second, "2025-07-01"),
                  key="synthetic-open-sole-owner-ending")
    assert held["route"] == "awaiting_accountant"
    command = decision(fresh, held, "approve")
    api_error(manager, "decide_owner_link_review", command, status=409, code="action_held")
    assert read_ending(fresh, second)["effective_through"] is None
    run_audit_fixture(audit_tester, "enable-owner-accountant")
    accepted = api_ok(manager, "decide_owner_link_review", command)
    assert accepted["route"] == "one_person" and accepted["status"] == "approved"
    assert read_ending(fresh, second)["effective_through"] == "2025-06-30"
    notice, = api_ok(accountant, "list_review_notices", fresh)["items"]
    assert notice["status"] == "open" and OWNER_OTHER_ROSTER in {row["roster_id"] for row in notice["roster"]}
    assert escalations(manager, fresh) == []
    run_audit_fixture(audit_tester, "age-owner-acknowledgement", patient_id=notice["notice_id"])
    overdue_ack, = escalations(manager, fresh)
    verify_escalation(overdue_ack, kind="owner_acknowledgement", work_id=notice["notice_id"],
                      owner_roster=OWNER_ACCOUNTANT, status="open")
    assert api_ok(accountant, "acknowledge_review_notice", {
        **fresh, "notice_id": notice["notice_id"],
    })["status"] == "acknowledged"
    assert api_ok(accountant, "list_review_notices", fresh)["items"] == []
    assert escalations(manager, fresh) == []

    scope = {"practice_id": scopes["practice_id"]}
    coowner = next(row for row in api_ok(manager, "list_owner_links", scope)["items"]
                   if row["owner_party_id"] == AUTHORITY_PARTY)
    mistake = {**ending(scope, coowner, "2025-08-01", "recorded_in_error"),
               "mistake_description": "Synthetic ownership record entered for the wrong party"}
    pending = api_ok(manager, "open_owner_link_review", mistake, key="synthetic-open-owner-error-ending")
    assert pending["status"] == "pending" and pending["route"] == "independent"
    assert escalations(manager, scope) == []
    run_audit_fixture(audit_tester, "age-owner-review", patient_id=pending["review_id"])
    overdue_review, = escalations(manager, scope)
    verify_escalation(overdue_review, kind="owner_review", work_id=pending["review_id"],
                      owner_roster=pending["owner_roster"], status="pending")
    assert escalations(oversight, scope) == [overdue_review]
    assert escalations(manager, fresh) == []
    api_error(accountant, "list_owner_escalations", scope, status=403, code="permission_denied")
    api_error(oversight, "list_owner_escalations", fresh, status=403, code="permission_denied")
    api_error(oversight, "decide_owner_link_review", decision(scope, pending, "approve"),
              status=403, code="permission_denied")
    assert read_ending(scope, coowner)["effective_through"] is None
    api_error(manager, "decide_owner_link_review", decision(scope, pending, "approve"),
              status=409, code="action_held")
    api_error(recorded_owner, "read_owner_link_review", {**scope, "review_id": pending["review_id"]},
              status=403, code="permission_denied")
    rejected = api_ok(reviewer, "decide_owner_link_review", decision(scope, pending, "reject"))
    assert rejected["status"] == "rejected"
    assert read_ending(scope, coowner)["effective_through"] is None
    assert escalations(manager, scope) == []
    run_audit_fixture(audit_tester, "seed-owner-notice-contact")
    next_review = api_ok(manager, "open_owner_link_review", mistake, key="synthetic-reopened-owner-error-ending")
    decision_command = decision(scope, next_review, "approve")
    committed = api_ok(reviewer, "decide_owner_link_review", decision_command)
    assert committed["status"] == "approved" and committed == api_ok(reviewer, "decide_owner_link_review", decision_command)
    assert read_ending(scope, coowner)["end_reason"] == "recorded_in_error"
    work, = api_ok(reviewer, "list_owner_notice_work", scope)["items"]
    assert work["status"] == "open" and work["review_id"] == next_review["review_id"]
    assert set(work) == {"work_id", "review_id", "owner_roster", "status"}
    assert work["owner_roster"] == next_review["owner_roster"] == "synthetic-registered-practice-reader"
    assert api_ok(accountant, "list_owner_notice_work", scope)["items"] == [work]
    assert api_ok(manager, "list_owner_notice_work", scope)["items"] == []
    assert escalations(manager, scope) == []
    run_audit_fixture(audit_tester, "age-owner-delivery", patient_id=work["work_id"])
    overdue_delivery, = escalations(manager, scope)
    verify_escalation(overdue_delivery, kind="owner_delivery", work_id=work["work_id"],
                      owner_roster=work["owner_roster"], status="open")
    assert escalations(oversight, scope) == [overdue_delivery]
    assert api_ok(manager, "list_owner_notice_work", scope)["items"] == []
    run_audit_fixture(audit_tester, "inspect-owner-error-notice", patient_id=next_review["review_id"])
    run_audit_fixture(audit_tester, "exercise-owner-notice-delivery", patient_id=next_review["review_id"])
    follow_up, = api_ok(reviewer, "list_owner_notice_work", scope)["items"]
    assert follow_up["work_id"] == work["work_id"] and follow_up["status"] == "delivery_indeterminate"
    assert api_ok(accountant, "list_owner_notice_work", scope)["items"] == [follow_up]
    run_audit_fixture(audit_tester, "reconcile-owner-notice-delivery", patient_id=next_review["review_id"])
    assert api_ok(accountant, "list_owner_notice_work", scope)["items"] == []
    assert escalations(manager, scope) == []
    print("PASS: Scoped owner escalations preserve signer authority, omit confidential values, and clear on disposition")
    print("PASS: Owner notice delivery rechecks contact restrictions, anchors receipts and reconciles without retransmission")
    run_audit_fixture(audit_tester, "inspect-reviewed-owner-endings")
    print("PASS: Named owner-ending review, accountant acknowledgement, and confidential error notice disposition")


def check_owner_error_fallback(manager, accountant, audit_tester):
    """PR-15-L308: repeat the co-owner correction without another eligible signer."""
    scopes = json.loads(OWNER_SCOPE_FILE.read_text(encoding="utf-8"))
    scope = {"practice_id": scopes["fresh_practice_id"]}
    run_audit_fixture(audit_tester, "seed-owner-error-fallback")
    link = api_ok(manager, "change_owner_link", {
        **scope, "action": "record", "owner_party_id": OWNER_CORRECTION_PARTY,
        "effective_on": "2025-07-01", "source_ref": "synthetic-coowner-source",
    }, key="synthetic-fallback-coowner")
    description = "Synthetic shareholder entry used the wrong party"
    proposal = {
        **scope, "action": "end", "owner_link_id": link["owner_link_id"], "expected_revision": link["revision"],
        "reason_code": "recorded_in_error", "effective_on": "2025-08-01",
        "source_ref": "synthetic-coowner-correction", "mistake_description": description,
    }
    held = api_ok(manager, "open_owner_link_review", proposal, key="synthetic-fallback-correction")
    assert held["status"] == "pending" and held["route"] == "awaiting_accountant"
    selection = {**scope, "review_id": held["review_id"]}
    command = {**selection, "review_revision": held["review_revision"], "decision": "approve"}
    api_error(manager, "decide_owner_link_review", command, status=409, code="action_held")
    pending = api_ok(manager, "read_owner_link_review", selection)
    assert not pending["can_decide"] and pending["proposal"]["mistake_description"] == description
    run_audit_fixture(audit_tester, "inspect-held-owner-error", patient_id=held["review_id"])

    run_audit_fixture(audit_tester, "enable-owner-accountant")
    assert api_ok(accountant, "list_review_notices", scope)["items"] == []
    api_error(accountant, "read_owner_link_review", selection, status=403, code="permission_denied")
    api_error(accountant, "decide_owner_link_review", command, status=403, code="permission_denied")
    approved = api_ok(manager, "decide_owner_link_review", command)
    assert approved["status"] == "approved" and approved["route"] == "one_person"
    assert approved == api_ok(manager, "decide_owner_link_review", command)
    api_error(accountant, "read_owner_link_review", selection, status=403, code="permission_denied")
    detail = api_ok(manager, "read_owner_link_review", selection)
    assert detail["proposal"]["mistake_description"] == description
    for reader in (manager, accountant):
        notices = api_ok(reader, "list_owner_link_notices", scope)["items"]
        event, = [row for row in notices if row["owner_link_id"] == link["owner_link_id"]
                  and row["event"] == "owner_link_ended"]
        assert set(event) == {"notice_id", "owner_link_id", "event", "effective_on"}
        assert event["effective_on"] == proposal["effective_on"]
    notice, = api_ok(accountant, "list_review_notices", scope)["items"]
    assert set(notice) == {"notice_id", "status", "due_at", "past_due", "roster"}
    assert notice["status"] == "open"
    assert all(set(member) == {"roster_id", "roles"} for member in notice["roster"])
    roles = {member["roster_id"]: member["roles"] for member in notice["roster"]}
    assert roles[OWNER_ACCOUNTANT] == ["outside_accountant"] and roles[OWNER_OTHER_ROSTER] == []
    run_audit_fixture(audit_tester, "dispatch-fallback-owner-error", patient_id=held["review_id"])
    assert api_ok(accountant, "list_review_notices", scope)["items"] == [notice]
    assert api_ok(accountant, "acknowledge_review_notice", {
        **scope, "notice_id": notice["notice_id"],
    })["status"] == "acknowledged"
    assert api_ok(accountant, "list_review_notices", scope)["items"] == []
    print("PASS: Co-owner correction waits for an accountant, delivers once per owner and retains acknowledgement work")


def check_owner_link_changes(manager, peer, recorded_owner, accountant, audit_tester):
    scopes = json.loads(OWNER_SCOPE_FILE.read_text(encoding="utf-8"))
    fresh = {"practice_id": scopes["fresh_practice_id"]}

    def record(party, day, key):
        return api_ok(manager, "change_owner_link", {
            **fresh, "action": "record", "owner_party_id": party, "effective_on": day,
            "source_ref": "synthetic-original-owner-document",
        }, key=key)

    def correction(link, day, ref):
        return {
            **fresh, "action": "change", "owner_link_id": link["owner_link_id"],
            "expected_revision": link["revision"], "effective_on": day, "source_ref": ref,
        }

    def history(session, link):
        return api_ok(session, "list_owner_link_changes", {**fresh, "owner_link_id": link["owner_link_id"]})

    other = next(row for row in api_ok(manager, "list_owner_links", fresh)["items"]
                 if row["owner_party_id"] == OWNER_OTHER_PARTY)
    command = correction(other, "2025-02-12", "synthetic-corrected-owner-document")
    api_error(recorded_owner, "change_owner_link", command, status=403, code="permission_denied",
              key="synthetic-denied-owner-date-change")
    revised = api_ok(manager, "change_owner_link", command, key="synthetic-owner-date-change")
    assert revised["owner_link_id"] == other["owner_link_id"] and revised["revision"] != other["revision"]
    assert revised["effective_on"] == "2025-02-12" and revised["owner_party_id"] == OWNER_OTHER_PARTY
    assert revised == api_ok(manager, "change_owner_link", command, key="synthetic-owner-date-change")
    api_error(manager, "change_owner_link", command, status=409, code="stale_revision",
              key="synthetic-stale-owner-date-change")
    assert history(manager, other)["original"]["effective_on"] == other["effective_on"]
    assert history(manager, other)["items"][0]["effective_on"] == "2025-02-12"

    first = next(row for row in api_ok(manager, "list_owner_links", fresh)["items"] if row["first_record"])
    invalid = correction(first, "2025-02-01", "synthetic-impossible-owner-date")
    run_audit_fixture(audit_tester, "enable-other-owner-manager")
    api_error(peer, "change_owner_link", invalid, status=400, code="invalid_request",
              key="synthetic-owner-date-after-ending")
    ended = api_ok(peer, "change_owner_link", correction(first, "2025-01-04", "synthetic-corrected-first-owner"),
                   key="synthetic-corrected-first-owner")
    assert ended["first_record"] is True and ended["effective_on"] == "2025-01-04"
    assert ended["end_reason"] == first["end_reason"] and ended["effective_through"] == "2025-01-31"

    own = record(OWNER_SOLE_PARTY, "2025-09-01", "synthetic-own-owner-date")
    overlaps = correction(own, "2025-06-15", "synthetic-overlapping-owner-date")
    api_error(manager, "open_owner_link_review", overlaps, status=409, code="owner_link_exists",
              key="synthetic-overlap-own-owner-date")
    own_command = correction(own, "2025-08-15", "synthetic-corrected-own-owner-date")
    api_error(manager, "change_owner_link", own_command, status=409, code="action_held",
              key="synthetic-direct-own-owner-date")
    review = api_ok(manager, "open_owner_link_review", own_command, key="synthetic-review-own-owner-date")
    assert review["status"] == "pending" and review["route"] == "independent"
    assert history(manager, own)["items"] == []
    decision = {**fresh, "review_id": review["review_id"], "review_revision": review["review_revision"],
                "decision": "approve"}
    api_error(manager, "decide_owner_link_review", decision, status=409, code="action_held")
    detail = api_ok(peer, "read_owner_link_review", {**fresh, "review_id": review["review_id"]})
    assert detail["can_decide"] and detail["proposal"]["action"] == "change"
    accepted = api_ok(peer, "decide_owner_link_review", decision)
    assert accepted["status"] == "approved" and accepted == api_ok(peer, "decide_owner_link_review", decision)
    item, = history(manager, own)["items"]
    assert item["recorded_actor"] == OWNER_OTHER_ROSTER and item["review_id"] == review["review_id"]
    assert item["source_ref"] == own_command["source_ref"]
    end_cmd = {**fresh, "action": "end", "owner_link_id": own["owner_link_id"],
               "expected_revision": own["revision"], "effective_on": "2025-10-01",
               "reason_code": "ownership_ended", "source_ref": "synthetic-owner-date-ending"}
    api_error(peer, "change_owner_link", end_cmd, status=409, code="stale_revision",
              key="synthetic-stale-owner-ending-revision")
    final = api_ok(peer, "change_owner_link", {**end_cmd, "expected_revision": item["revision"]},
                   key="synthetic-change-then-end")
    assert final["effective_on"] == "2025-08-15" and final["effective_through"] == "2025-09-30"

    again = api_ok(manager, "change_owner_link", correction(revised, "2025-02-15", "synthetic-later-owner-document"),
                   key="synthetic-second-owner-date-change")
    assert again["revision"] != revised["revision"]
    dates = [row for row in api_ok(accountant, "list_owner_link_notices", fresh)["items"]
             if row["event"] == "owner_link_changed" and row["owner_link_id"] == other["owner_link_id"]]
    assert {row["effective_on"] for row in dates} == {"2025-02-12", "2025-02-15"}
    run_audit_fixture(audit_tester, "inspect-dated-owner-link-changes")
    print("PASS: Dated owner-link changes preserve lineage, gated own review, interval guards and distinct notices")


def check_owner_link_recording(manager, controller, recorded_owner, accountant, audit_tester, password, sites_path):
    import frappe
    from open_practice.registry import audit

    scopes = json.loads(OWNER_SCOPE_FILE.read_text(encoding="utf-8"))
    practice, fresh = scopes["practice_id"], scopes["fresh_practice_id"]
    command = {
        "practice_id": fresh, "action": "record", "owner_party_id": OWNER_SOLE_PARTY,
        "effective_on": "2025-01-01", "source_ref": "synthetic-sole-owner-record",
    }
    api_error(recorded_owner, "change_owner_link", command, status=403, code="permission_denied",
              key="synthetic-unauthorized-owner")
    frappe.init(site=manager.site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        require_disposable_site(frappe)
        checkpoint = audit._anchor_path(fresh)
        held = checkpoint.with_name(checkpoint.name + ".owner-fixture-held")
        assert checkpoint.is_file() and not held.exists()
        checkpoint.rename(held)
        try:
            api_error(manager, "change_owner_link", command, status=503, code="temporarily_unavailable",
                      key="synthetic-first-sole-owner")
        finally:
            held.rename(checkpoint)
        assert not frappe.db.get_value("Registry Practice", fresh, "first_owner_link")
        assert not frappe.db.exists("Registry Owner Link", {"practice": fresh})
    finally:
        frappe.destroy()

    first = api_ok(manager, "change_owner_link", command, key="synthetic-first-sole-owner")
    assert first["first_record"] is True and first["recorded_role"] == "practice_manager"
    assert first == api_ok(manager, "change_owner_link", command, key="synthetic-first-sole-owner")
    api_error(manager, "change_owner_link", {**command, "effective_on": "2025-01-02"},
              status=409, code="idempotency_conflict", key="synthetic-first-sole-owner")
    api_error(manager, "change_owner_link", command, status=409, code="owner_link_exists",
              key="synthetic-duplicate-sole-owner")
    alone, = api_ok(manager, "list_owner_link_notices", {"practice_id": fresh})["items"]
    assert alone["owner_link_id"] == first["owner_link_id"] and alone["event"] == "owner_link_recorded"

    ending = {
        "practice_id": fresh, "action": "end", "owner_link_id": first["owner_link_id"],
        "expected_revision": first["revision"], "effective_on": "2025-02-01",
        "reason_code": "ownership_ended", "source_ref": "synthetic-business-transfer",
    }
    api_error(manager, "change_owner_link", ending, status=409, code="action_held", key="synthetic-unreviewed-own-end")
    run_audit_fixture(audit_tester, "enable-other-owner-manager")
    api_error(controller, "change_owner_link", {**ending, "reason_code": "recorded_in_error"},
              status=409, code="action_held", key="synthetic-unreviewed-error-ending")
    ended = api_ok(controller, "change_owner_link", ending, key="synthetic-ordinary-owner-end")
    assert ended["owner_link_id"] == first["owner_link_id"]
    assert ended["revision"] != first["revision"] and ended["effective_through"] == "2025-01-31"
    assert ended["end_reason"] == "ownership_ended" and ended["first_record"] is True
    assert ended == api_ok(controller, "change_owner_link", ending, key="synthetic-ordinary-owner-end")
    successor = api_ok(manager, "change_owner_link", {
        **command, "owner_party_id": OWNER_OTHER_PARTY, "effective_on": "2025-02-01",
        "source_ref": "synthetic-later-ownership-record",
    }, key="synthetic-subsequent-owner")
    assert successor["first_record"] is False
    prior_record, = [row for row in api_ok(manager, "list_owner_links", {"practice_id": fresh})["items"]
                     if row["owner_link_id"] == first["owner_link_id"]]
    assert prior_record["first_record"] is True and prior_record["effective_through"] == "2025-01-31"
    ending_notices = api_ok(controller, "list_owner_link_notices", {"practice_id": fresh})["items"]
    assert any(row["event"] == "owner_link_ended" and row["owner_link_id"] == first["owner_link_id"]
               for row in ending_notices)

    second = HttpSession(manager.base_url, manager.site)
    second.login(REGISTRAR, password)
    sessions = [manager, second]
    targets = [OWNER_MANAGER_PARTY, AUTHORITY_PARTY]
    proposals = [{**command, "practice_id": practice, "owner_party_id": target,
                  "source_ref": "synthetic-ownership-record-" + str(index)}
                 for index, target in enumerate(targets)]
    keys = ["synthetic-owner-race-a", "synthetic-owner-race-b"]

    frappe.init(site=manager.site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        require_disposable_site(frappe)
        assert frappe.db.get_value("Registry Practice", practice, "name", for_update=True) == practice
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                requests = [
                    pool.submit(session.request, "POST", f"{REGISTRY_API}.change_owner_link",
                                {"request": proposal}, csrf=session.csrf, idempotency_key=key)
                    for session, proposal, key in zip(sessions, proposals, keys, strict=True)
                ]
                _wait_for_practice_locks(frappe, practice)
            finally:
                frappe.db.rollback()
            results = [future.result() for future in requests]
        assert [status for status, _ in results] == [200, 200]
        links = [message["message"]["result"] for _, message in results]
        assert sorted(link["first_record"] for link in links) == [False, True]
        bootstrap, = [link for link in links if link["first_record"]]
        assert frappe.db.get_value("Registry Practice", practice, "first_owner_link") == bootstrap["owner_link_id"]
        assert frappe.db.count("Registry Owner Link", {"practice": practice}) == 2
        anchor, = frappe.db.get_values("Registry Audit Event", {
            "practice": practice, "name": bootstrap["audit_event_id"],
        }, "metadata", for_update=True)
        bootstrap_event = json.loads(anchor[0])
        assert bootstrap_event["reason_code"] == "first_owner_record"
        assert bootstrap_event["actor_id"] == "synthetic-registered-practice-roster"
        assert bootstrap_event["role"] == "practice_manager"
        evidence = audit._decrypt_value(practice, bootstrap_event["values"]["after"])
        assert evidence["source_ref"].startswith("synthetic-ownership-record-")
        audit.verify_practice(practice)
        assert frappe.db.get_value("Registry Practice", fresh, "first_owner_link") == first["owner_link_id"]
        audit.verify_practice(fresh)
        frappe.db.commit()
    finally:
        frappe.destroy()

    scoped = {"practice_id": practice}
    known = {link["owner_link_id"] for link in links}
    assert {row["owner_link_id"] for row in api_ok(manager, "list_owner_links", scoped)["items"]} == known
    for recipient in (manager, controller, accountant):
        notices = api_ok(recipient, "list_owner_link_notices", scoped)["items"]
        assert {row["owner_link_id"] for row in notices} == known
        assert all(set(row) == {"owner_link_id", "notice_id", "event", "effective_on"} for row in notices)

    api_error(recorded_owner, "list_owner_links", scoped, status=403, code="permission_denied")
    api_error(recorded_owner, "list_owner_link_notices", scoped, status=403, code="permission_denied")
    api_error(recorded_owner, "change_owner_link", proposals[1], status=403, code="permission_denied",
              key="synthetic-owner-link-does-not-grant-access")
    api_error(manager, "change_owner_link", {**proposals[0], "owner_party_id": OWNER_SOLE_PARTY},
              status=404, code="not_found", key="synthetic-foreign-owner")
    print("PASS: Sole owner recorded without a second approver, concurrent records and an ending preserved one latch, and ownership granted no access")


def check_candidate_pages(registrar, office_staff, manager):
    subject = {"practice_id": PRACTICE_A, "legal_name": PAGED_NAME, "birth_date": PAGED_BIRTH}
    first = api_ok(office_staff, "search_candidates", subject)
    assert "match_check" not in first
    assert [row["patient_id"] for row in first["items"]] == [f"{PAGED_PATIENT}{index:02d}" for index in range(25)]
    assert all(row["active"] is True for row in first["items"])
    cursor = {"practice_id": PRACTICE_A, "cursor": first["next_cursor"]}
    api_error(registrar, "search_candidates", cursor, status=409, code="refresh_search")
    last = api_ok(office_staff, "search_candidates", cursor)
    assert "next_cursor" not in last and last["match_check"]
    assert last["items"] == [{"patient_id": f"{PAGED_PATIENT}25", "legal_name": PAGED_NAME,
                              "birth_date": PAGED_BIRTH, "active": False}]
    assert all(set(row) == {"patient_id", "legal_name", "birth_date", "active"} for row in first["items"])
    run_audit_fixture(manager, "inspect-candidate-pages")
    print("PASS: Exact candidate pages include inactive matches and audit only the permitted subjects")


def check_guarantor_pages(registrar, sites_path):
    """The hidden 26th party must block a write even after a full page of visible matches."""
    import frappe
    from open_practice.registry.patients import parse_identity

    subject = {"practice_id": PRACTICE_A, "legal_name": {"single": "Synthetic Paged Parent"},
               "birth_date": "1970-01-12"}
    identity = parse_identity(subject["legal_name"], subject["birth_date"])
    command = {**subject, "office_id": OFFICE_A, "registration_mode": "new_party",
               "distinct_reason_code": "identity_unconfirmed", "administrative_sex": "unknown"}

    def assign(index):
        suffix = f"{index:02d}"
        insert_fixture(frappe, "Registry Guarantor Assignment", "synthetic-paged-assignment-" + suffix,
                       practice=PRACTICE_A, patient=PAGED_PATIENT + suffix, relationship="parent",
                       guarantor_party="synthetic-paged-parent-" + suffix,
                       account_ref="synthetic-paged-account-" + suffix, effective_on="2025-01-01")

    frappe.init(site=registrar.site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        require_disposable_site(frappe)
        for index in range(26):
            insert_fixture(frappe, "Registry Party", f"synthetic-paged-parent-{index:02d}",
                           practice=PRACTICE_A, kind="person", legal_name_json=json.dumps(subject["legal_name"]),
                           legal_name_key=identity["match_key"], birth_date=subject["birth_date"])
            if index < 25:
                assign(index)
        frappe.db.commit()
        visible = api_ok(registrar, "search_candidates", subject)
        assert len(visible["guarantors"]) == 25 and "next_cursor" not in visible
        api_error(registrar, "register_patient", {**command, "match_check": visible["match_check"]},
                  status=409, code="action_held", key="synthetic-paged-hidden")
        assign(25)
        frappe.db.commit()
    finally:
        frappe.destroy()
    first = api_ok(registrar, "search_candidates", subject)
    assert not first["items"] and len(first["guarantors"]) == 25 and "match_check" not in first
    last = api_ok(registrar, "search_candidates", {"practice_id": PRACTICE_A, "cursor": first["next_cursor"]})
    assert len(last["guarantors"]) == 1 and "next_cursor" not in last
    created = api_ok(registrar, "register_patient", {**command, "match_check": last["match_check"]},
                     key="synthetic-paged-distinct")
    assert created["party_id"] not in {f"synthetic-paged-parent-{index:02d}" for index in range(26)}
    print("PASS: A hidden 26th party blocked registration until both visible guarantor pages were reviewed")


def wait_for_billing_config():
    # Frappe 16.65 caches site settings for 60 seconds in each HTTP worker.
    # Clearing the fixture process cache cannot refresh a different worker.
    # Wait only after switching synthetic billing inputs, before the first
    # dependent HTTP request. Never retry writes or accept a transient hold.
    if os.environ.get("REGISTRY_BENCH_FRAPPE_VERSION") == "16.65.0":
        print("Wait for the Frappe 16 billing fixture settings to reach all HTTP workers.", flush=True)
        sleep(61)


def write_bench_site_config(path, content):
    from tempfile import NamedTemporaryFile

    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        temporary.write(content)
    Path(temporary.name).replace(path)


def synthetic_renderer_rule(practice, office, provider=RENDERER, **changes):
    """An independently supplied test decision. Do not derive it from EDI settings."""
    return {
        "practice_id": practice, "office_id": office, "provider_id": provider,
        "location_id": "alf-bound-fixture", "first_day": "2020-01-01", "last_day": "2099-12-31",
        "payer_id": "04112", "payer_filing": "MB", "payer_product": "MEDICARE PART B",
        "billing_npi": "9000000015", "billing_tax_qualifier": "EI", "billing_tax_id": "123456789",
        "rendering_npi": "9000000023", "rendering_first_name": "TEST",
        "rendering_last_name": "CLINICIAN", "rendering_taxonomy": "", **changes,
    }


def synthetic_renderer_file(rules):
    return json.dumps({"schema": "openpractice.synthetic-renderers.v2",
                       "synthetic": True, "rules": rules}, sort_keys=True).encode("utf-8")


def fixture_renderers_path(roster_path):
    return roster_path.with_name("openpractice-novitas-synthetic-renderers.json")


def remove_novitas_fixture(roster_path):
    fixture_renderers_path(roster_path).unlink()
    roster_path.unlink()


def configure_novitas_fixture(frappe, practice_id, subscribers, *, renderer_rules, roster_csv=None):
    from open_practice.tests.test_billing import SYNTHETIC_ROSTER_CSV

    require_disposable_site(frappe)
    roster_path = Path(frappe.get_site_path("private", "openpractice-novitas-synthetic-roster.csv"))
    config_path = Path(frappe.get_site_path("site_config.json"))
    original = config_path.read_bytes()
    config = {
        "open_practice_novitas_test": 1,
        "open_practice_novitas_roster_mode": "approved-synthetic",
        "open_practice_novitas_registry": {
            "practice_id": practice_id, "subscribers": subscribers,
        },
    }
    with roster_path.open("x", encoding="utf-8") as fixture:
        fixture.write(SYNTHETIC_ROSTER_CSV if roster_csv is None else roster_csv)
    config["open_practice_novitas_roster_approval"] = {
        "reference": "LOCAL-IDENTITY-ACCEPTANCE", "sha256": hashlib.sha256(roster_path.read_bytes()).hexdigest(),
    }
    renderer_path = fixture_renderers_path(roster_path)
    try:
        with renderer_path.open("xb") as fixture:
            fixture.write(synthetic_renderer_file(renderer_rules))
    except Exception:
        roster_path.unlink()
        raise
    try:
        config["open_practice_novitas_renderers_sha256"] = hashlib.sha256(renderer_path.read_bytes()).hexdigest()
        write_bench_site_config(config_path, json.dumps({**json.loads(original), **config}).encode("utf-8"))
    except Exception:
        remove_novitas_fixture(roster_path)
        raise
    return config, config_path, original, roster_path


def check_unsigned_documentation(frappe, registrar, scheduler, config_path, encounter, selected, request):
    """A signed result seen earlier must not authorize a later unsigned handoff."""
    require_disposable_site(frappe)
    source = selected["appointment_id"]
    original = config_path.read_bytes()
    deadline = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(timespec="seconds")
    config = {
        **json.loads(original),
        "open_practice_mock_unsigned_encounters": [encounter],
        "open_practice_test_filing_deadlines": {source: deadline},
    }
    try:
        write_bench_site_config(config_path, json.dumps(config).encode("utf-8"))
        wait_for_billing_config()
        api_error(registrar, "prepare_mock_billing", selected, status=409, code="action_held")
        assert not frappe.db.exists("OpenPractice Billing Case", {"source_appointment": source})
        # End this read-only snapshot before the HTTP worker commits the signed case.
        frappe.db.rollback()
        held, = api_ok(registrar, "list_sessions", request)["sessions"]
        assert held["stage"] == "wrapped" and not held["ready_for_billing"]
        assert not held.get("can_prepare_mock_billing") and not held.get("billing_case_id")
        hold = held["documentation_hold"]
        assert hold["status"] == "unsigned" and hold["deadline_at"] == deadline.replace("+00:00", "Z")
        assert 0 < hold["remaining_seconds"] <= 7200
        limited, = api_ok(scheduler, "list_sessions", request)["sessions"]
        assert "documentation_hold" not in limited and not limited["ready_for_billing"]
    finally:
        write_bench_site_config(config_path, original)
    wait_for_billing_config()
    restored, = api_ok(registrar, "list_sessions", request)["sessions"]
    assert "documentation_hold" not in restored and restored["can_prepare_mock_billing"]


def check_frozen_claim_pages(frappe, scope, active_grants):
    """Interleave old and new submissions without creating or transmitting claim files."""
    kind = "OpenPractice Claim Batch"
    snapshot = "OpenPractice Claim PHI Snapshot"
    first = [[scope["practice_id"], scope["office_id"]]]
    second = [[PRACTICE_B, OFFICE_B]]
    names = []

    def seed(offices, mode):
        name = f"synthetic-page-batch-{len(names):02d}"
        names.append(name)
        pointer = f"snapshot-{name}"
        if mode != "missing":
            digest = hashlib.sha256(json.dumps(offices, separators=(",", ":")).encode()).hexdigest()
            frappe.get_doc(
                doctype=snapshot, name=pointer, frozen_phi="{}",
                submission=name if mode != "mislinked" else "another-submission",
                registry_scope_sha256=digest if mode == "sealed" else None,
            ).db_insert()
        frappe.get_doc(
            doctype=kind, name=name, docstatus=1, claim_count=1, phi_snapshot_ref=pointer,
            frozen_billing=json.dumps({"registry_scope": offices}),
        ).db_insert()
        return name

    def verify(user, expected):
        frappe.set_user(user)
        filters = {"name": ["in", names]}
        for start in range(0, 8, 2):
            page = frappe.get_list(kind, filters=filters, pluck="name", order_by="name asc",
                                   limit_start=start, limit_page_length=2)
            assert page == expected[start:start + 2], (user, start, page)
        count_field = {"COUNT": "name", "as": "total"} if frappe.__version__.startswith("16.") else "count(name) as total"
        total, = frappe.get_list(kind, filters=filters, fields=[count_field], order_by="")
        assert total.total == len(expected)
        for name in names:
            assert bool(frappe.get_doc(kind, name).has_permission("read")) == (name in expected), name

    frappe.db.savepoint("frozen_pages")
    try:
        own, other = [], []
        for mode in ("legacy", "sealed", "legacy", "sealed", "legacy"):
            own.append(seed(first, mode))
            other.append(seed(second, mode))
        seed(first + second, "legacy")
        seed(first + second, "sealed")
        seed(first, "missing")
        seed(first, "mislinked")
        seed({}, "legacy")
        seed([first[0] + ["extra"]], "legacy")
        verify(REGISTRAR, own)
        verify(OTHER_REGISTRAR, other)
        for grant in active_grants:
            frappe.db.set_value("Registry Staff Grant", grant, "active", 0)
        verify(REGISTRAR, [])
        verify(OTHER_REGISTRAR, other)
    finally:
        frappe.set_user(REGISTRAR)
        frappe.db.rollback(save_point="frozen_pages")
    print("PASS: Frozen claim pages, counts and reads agree across practices, broken links and revocation")


def check_frozen_claim_office_scope(frappe, checks, batch, payload, scope, case):
    from open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import download_837p

    def verify_access(allowed):
        doc = frappe.get_doc(batch.doctype, batch.name)
        assert bool(doc.has_permission("read")) == allowed
        listed = frappe.get_list(batch.doctype, filters={"name": batch.name}, pluck="name")
        assert listed == ([batch.name] if allowed else [])

    def verify_case_access(allowed, listed=None):
        doc = frappe.get_doc(case.doctype, case.name)
        assert bool(doc.has_permission("read")) == allowed
        names = frappe.get_list(case.doctype, filters={"name": case.name}, pluck="name")
        expected = allowed if listed is None else listed
        assert names == ([case.name] if expected else [])

    frozen = json.loads(batch.frozen_billing)
    assert frozen.pop("registry_scope") == [[scope["practice_id"], scope["office_id"]]]
    with patch.dict(frappe.flags, in_test=False):
        verify_access(True)
        assert case.registry_binding_sha256 and case.source_appointment
        verify_case_access(True)
        config = frappe.conf["open_practice_novitas_registry"]
        partial = {**config, "subscribers": {"BILLING-TEST-000002": "other-patient"}}
        with patch.dict(frappe.conf, open_practice_novitas_registry=partial):
            verify_case_access(True, listed=False)
            assert not frappe.get_doc(case.doctype, case.name).has_permission("write")
        frappe.db.set_value(case.doctype, case.name, "source_appointment", None)
        try:
            verify_case_access(True)
            with patch.dict(frappe.conf, open_practice_novitas_registry=partial):
                verify_case_access(False)
            frappe.set_user(OTHER_REGISTRAR)
            verify_case_access(False)
        finally:
            frappe.set_user(REGISTRAR)
            frappe.db.set_value(case.doctype, case.name, "source_appointment", case.source_appointment)
        frappe.set_user(OTHER_REGISTRAR)
        try:
            verify_case_access(False)
            verify_access(False)
            assert "OpenPractice Billing Evidence" in frappe.get_roles()
            frappe.local.response = frappe._dict()
            with checks.assertRaises(frappe.PermissionError):
                download_837p(batch.name)
            assert "filecontent" not in frappe.local.response
            outside = frappe.get_doc(batch.doctype, batch.name)
            outside.portal_reference = "SYNTHETIC-OUTSIDE-SCOPE"
            with checks.assertRaises(frappe.PermissionError):
                outside.save()
            assert not frappe.db.get_value(batch.doctype, batch.name, "portal_reference")
            assert not frappe.db.exists(
                "OpenPractice Reconstruction Event", {"submission": batch.name, "performed_by": OTHER_REGISTRAR},
            )
        finally:
            frappe.set_user(REGISTRAR)

        active_grants = frappe.get_all("Registry Staff Grant", filters={
            "roster_binding": "synthetic-registered-practice-roster", "capability": "patient.read", "active": 1,
        }, pluck="name")
        assert active_grants
        for grant in active_grants:
            frappe.db.set_value("Registry Staff Grant", grant, "active", 0)
        try:
            verify_access(False)
            verify_case_access(False)
            with checks.assertRaises(frappe.PermissionError):
                download_837p(batch.name)
        finally:
            for grant in active_grants:
                frappe.db.set_value("Registry Staff Grant", grant, "active", 1)

        check_frozen_claim_pages(frappe, scope, active_grants)

        # Re-seal an isolated multi-office fixture. No user here holds both offices.
        original = [[scope["practice_id"], scope["office_id"]]]
        extra = original + [[PRACTICE_B, OFFICE_B]]
        snapshot = "OpenPractice Claim PHI Snapshot"

        def seal(offices):
            digest = hashlib.sha256(json.dumps(offices, separators=(",", ":")).encode()).hexdigest()
            frappe.db.set_value(snapshot, batch.phi_snapshot_ref, "registry_scope_sha256", digest)

        try:
            seal(extra)
            verify_access(False)  # The frozen record and seal disagree.
            changed = {**frozen, "registry_scope": extra}
            frappe.db.set_value(batch.doctype, batch.name, "frozen_billing", json.dumps(changed))
            verify_access(False)
            frappe.set_user(OTHER_REGISTRAR)
            verify_access(False)
        finally:
            frappe.set_user(REGISTRAR)
            seal(original)
            frappe.db.set_value(batch.doctype, batch.name, "frozen_billing", batch.frozen_billing)
        verify_access(True)

        # Exercise records released before the frozen record stored explicit office scope.
        frappe.db.set_value(batch.doctype, batch.name, "frozen_billing", json.dumps(frozen))
        try:
            with patch.dict(frappe.conf, {"open_practice_novitas_registry": None}):
                verify_access(True)
                verify_case_access(True, listed=False)
                download_837p(batch.name)
                assert frappe.local.response["filecontent"] == payload
                # A legacy manual case can retain an approved registry binding without a booking.
                frappe.db.set_value(case.doctype, case.name, "source_appointment", None)
                try:
                    verify_case_access(False)
                    download_837p(batch.name)
                    assert frappe.local.response["filecontent"] == payload
                finally:
                    frappe.db.set_value(case.doctype, case.name, "source_appointment", case.source_appointment)
                frappe.set_user(OTHER_REGISTRAR)
                verify_access(False)
                with checks.assertRaises(frappe.PermissionError):
                    download_837p(batch.name)
        finally:
            frappe.set_user(REGISTRAR)
            frappe.db.set_value(batch.doctype, batch.name, "frozen_billing", batch.frozen_billing)
    print("PASS: Frozen registry claims preserve office scope for reconstruction and upload evidence")
    print("PASS: Desk list and document access agree for revoked, multi-office, changed seal and legacy submissions")


def check_payer_identity_projection(registrar, scheduler, other_staff, sites_path, password):
    from unittest import TestCase

    import frappe
    from frappe.utils import getdate

    from claimlab.x837p import parse
    from open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import download_837p
    from open_practice.open_practice.doctype.openpractice_claim_batch.test_openpractice_claim_batch import (
        verify_novitas_report_import,
    )
    from open_practice.mock_openchart import registry_flu_encounter_reference
    from open_practice.tests.test_billing import FLU_SETTINGS

    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    identity = {"practice_id": scope["practice_id"], "legal_name": {"given": ["EXAMPLE"], "family": "ROSTERTEST"},
                "birth_date": "1950-01-01"}
    match = api_ok(registrar, "search_candidates", identity)
    patient = api_ok(registrar, "register_patient", {
        **identity, "office_id": scope["office_id"], "registration_mode": "new_party", "match_check": match["match_check"],
        "administrative_sex": "female", "gender_identity": "SYNTHETIC-STAFF-IDENTITY",
        "pronouns": "SYNTHETIC-STAFF-PRONOUNS", "preferred_language": "es",
        "preferred_name": "Synthetic Staff Alias",
    }, key="synthetic-payer-identity")
    staff_record = api_ok(registrar, "read_patient", {"practice_id": scope["practice_id"], "patient_id": patient["patient_id"]})
    assert staff_record["administrative_sex"] == "female" and staff_record["preferred_language"] == "es"
    markers = [staff_record[key] for key in ("gender_identity", "pronouns", "preferred_name")]
    assert markers == ["SYNTHETIC-STAFF-IDENTITY", "SYNTHETIC-STAFF-PRONOUNS", "Synthetic Staff Alias"]

    frappe.init(site=registrar.site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        config, config_path, original_config, roster_path = configure_novitas_fixture(
            frappe, scope["practice_id"], {"BILLING-TEST-000001": patient["patient_id"]},
            renderer_rules=[synthetic_renderer_rule(scope["practice_id"], scope["office_id"])],
        )
        try:
            with patch.dict(frappe.conf, config):
                frappe.set_user("Administrator")
                frappe.get_doc("User", REGISTRAR).add_roles("OpenPractice Test Biller", "OpenPractice Billing Evidence")
                frappe.get_doc("User", OTHER_REGISTRAR).add_roles("OpenPractice Test Biller", "OpenPractice Billing Evidence")
                settings = frappe.get_single("OpenPractice EDI Settings")
                settings.update({**FLU_SETTINGS, "first_interchange_control": 710_001})
                settings.save()
                insert_fixture(
                    frappe, "Registry Staff Grant", "synthetic-mock-billing-scheduler-only",
                    roster_binding="synthetic-registered-practice-reader", capability="session.schedule",
                    office=scope["office_id"], role=ROLE, active=1,
                )
                frappe.db.commit()
                wait_for_billing_config()
                # Role writes revoke Frappe sessions. Use fresh sessions for the
                # authored actors before exercising the normal HTTP boundary.
                registrar = HttpSession(registrar.base_url, registrar.site)
                registrar.login(REGISTRAR, password)
                other_staff = HttpSession(other_staff.base_url, other_staff.site)
                other_staff.login(OTHER_REGISTRAR, password)

                booking = {**scope, "provider_id": RENDERER, "patient_id": patient["patient_id"], "location_id": "alf-bound-fixture",
                           "mode": "in-person", "day": "2026-11-21", "time": "09:10"}
                visit = api_ok(registrar, "book_session", booking)
                selected = {**scope, "appointment_id": visit["appointment_id"]}
                api_error(registrar, "prepare_mock_billing", selected, status=409, code="action_held")
                api_error(registrar, "prepare_mock_billing", {**selected, "subscriber_ref": "WRONG"},
                          status=400, code="invalid_request")
                for stage in ("scheduled", "available", "ready", "started", "ended"):
                    values = {**selected, "stage": stage}
                    if stage == "ended":
                        values["chart_complete"] = True
                    wrapped = api_ok(registrar, "advance_session", values)
                assert wrapped["stage"] == "wrapped"
                api_error(scheduler, "prepare_mock_billing", selected, status=403, code="permission_denied")
                api_error(other_staff, "prepare_mock_billing", selected, status=403, code="permission_denied")
                request = {**scope, "day": booking["day"]}
                listed, = api_ok(registrar, "list_sessions", request)["sessions"]
                assert listed["can_prepare_mock_billing"] and not listed["billing_case_id"]
                raw_create = f"/api/resource/{quote('OpenPractice Billing Case', safe='')}"
                encounter = registry_flu_encounter_reference(
                    visit["appointment_id"], booking["day"], booking["time"], "BILLING-TEST-000001",
                )
                check_unsigned_documentation(frappe, registrar, scheduler, config_path, encounter, selected, request)
                check_status("generic create cannot bypass the registry handoff", registrar.request(
                    "POST", raw_create, {"source_appointment": visit["appointment_id"], "chart_encounter_ref": encounter},
                    csrf=registrar.csrf,
                )[0], 403)
                retry = HttpSession(registrar.base_url, registrar.site)
                retry.login(REGISTRAR, password)
                receipt = check_concurrent_billing_prepare(frappe, registrar, retry, selected)
                assert api_ok(registrar, "prepare_mock_billing", selected) == receipt
                listed, = api_ok(registrar, "list_sessions", request)["sessions"]
                assert listed["billing_case_id"] == receipt["billing_case_id"]
                limited, = api_ok(scheduler, "list_sessions", request)["sessions"]
                assert "billing_case_id" not in limited
                raw_case = f"/api/resource/{quote('OpenPractice Billing Case', safe='')}/{receipt['billing_case_id']}"
                check_status("named biller can open case", registrar.request("GET", raw_case)[0], 200)
                check_status("foreign biller cannot open case", other_staff.request("GET", raw_case)[0], (403, 404))
                raw_list = raw_case.rsplit("/", 1)[0]
                filters = quote(json.dumps([["name", "=", receipt["billing_case_id"]]]))
                status, own_listing = registrar.request("GET", raw_list + "?filters=" + filters)
                check_status("named biller case list", status, 200)
                assert [row["name"] for row in own_listing["data"]] == [receipt["billing_case_id"]]
                status, listing = other_staff.request("GET", raw_list + "?filters=" + filters)
                check_status("foreign biller case list", status, 200)
                assert listing.get("data") == []

                second_visit = api_ok(registrar, "book_session", {**booking, "time": "09:25"})
                second_selection = {**scope, "appointment_id": second_visit["appointment_id"]}
                for stage in ("scheduled", "available", "ready", "started", "ended"):
                    api_ok(registrar, "advance_session", {
                        **second_selection, "stage": stage, **({"chart_complete": True} if stage == "ended" else {}),
                    })
                second_receipt = api_ok(registrar, "prepare_mock_billing", second_selection)

                frappe.set_user(REGISTRAR)
                case = frappe.get_doc("OpenPractice Billing Case", receipt["billing_case_id"])
                assert frappe.db.count("OpenPractice Billing Case", {"source_appointment": visit["appointment_id"]}) == 1
                assert case.source_appointment == visit["appointment_id"]
                assert not case.coverage_verified and not case.place_of_service and case.docstatus == 0
                assert case.subscriber_ref == "BILLING-TEST-000001" and str(case.service_date) == booking["day"]
                assert case.diagnosis_count == 1 and case.charges[0].procedure_code == "G0008"
                case.place_of_service = "60"
                case.coverage_verified = 1
                case.save()

                frappe.set_user(OTHER_REGISTRAR)
                try:
                    case.submit()
                except frappe.PermissionError:
                    pass
                else:
                    raise AssertionError("A biller from another practice approved the linked registry identity.")

                frappe.set_user(REGISTRAR)
                case.reload().submit()
                assert case.registry_binding_sha256
                second_case = frappe.get_doc("OpenPractice Billing Case", second_receipt["billing_case_id"])
                second_case.place_of_service = "60"
                second_case.coverage_verified = 1
                second_case.save().submit()
                overflow = frappe.get_doc(
                    doctype="OpenPractice Claim Batch", billing_cases=[{"billing_case": second_case.name}],
                ).insert()
                rows = [{"billing_case": case.name}]
                batch = frappe.get_doc(doctype="OpenPractice Claim Batch", billing_cases=rows).insert()

                with patch.dict(frappe.conf, {"open_practice_novitas_registry": None}):
                    try:
                        batch.submit()
                    except frappe.PermissionError:
                        pass
                    else:
                        raise AssertionError("Removing the approved registry link did not hold release.")
                assert not batch.reload().phi_snapshot_ref

                frappe.db.set_value("Registry Patient Role", patient["patient_id"], "administrative_sex", "male")
                try:
                    batch.submit()
                except frappe.ValidationError as error:
                    assert "administrative sex" in str(error)
                else:
                    raise AssertionError("Release used the roster alone after registry administrative sex changed.")
                assert not batch.reload().phi_snapshot_ref

                previous_day = getdate(case.service_date) - timedelta(days=1)
                frappe.db.set_value("Registry Patient Role", patient["patient_id"], {
                    "active": 0, "deactivated_on": previous_day, "deactivation_reason": "no_longer_a_patient",
                })
                try:
                    batch.submit()
                except frappe.ValidationError as error:
                    assert "inactive for the date of service" in str(error)
                else:
                    raise AssertionError("Release accepted a charge after the registry cutoff.")
                assert not batch.reload().phi_snapshot_ref

                frappe.db.set_value("Registry Patient Role", patient["patient_id"], "administrative_sex", "female")
                frappe.db.set_value("Registry Patient Role", patient["patient_id"], "deactivated_on", case.service_date)

                first_control = settings.first_interchange_control
                frappe.set_user("Administrator")
                settings.last_interchange_control = first_control
                settings.save()
                frappe.set_user(REGISTRAR)
                batch.submit()
                assert batch.interchange_control == f"{first_control:09d}"
                frappe.local.response = frappe._dict()
                download_837p(batch.name)
                payload = frappe.local.response["filecontent"]
                segments = parse(payload.decode("ascii"))
                assert segments[0][15] == "T" and ["HI", "ABK:Z23"] in segments
                assert any(row[:2] == ["SV1", "HC:G0008"] for row in segments)
                assert hashlib.sha256(payload).hexdigest() == batch.file_sha256
                protected = frappe.db.get_value("OpenPractice Claim PHI Snapshot", batch.phi_snapshot_ref, "frozen_phi")
                _check_frozen_subscriber(
                    segments, json.loads(batch.frozen_billing), json.loads(protected), SYNTHETIC_ROSTER_MBI,
                )
                for text in (batch.frozen_billing, protected, payload.decode("ascii")):
                    assert all(marker.casefold() not in text.casefold() for marker in markers)

                with TestCase().assertRaisesRegex(frappe.ValidationError, "control number range is exhausted"):
                    overflow.submit()
                assert overflow.reload().docstatus == 0 and not overflow.phi_snapshot_ref and not overflow.file_sha256
                assert not frappe.db.exists("OpenPractice Claim PHI Snapshot", {"submission": overflow.name})
                assert not second_case.reload().claim_batch

                frappe.set_user("Administrator")
                settings.last_interchange_control = first_control + 1
                settings.save()
                frappe.set_user(REGISTRAR)
                overflow.submit()
                assert overflow.interchange_control == f"{first_control + 1:09d}"
                assert second_case.reload().claim_batch == overflow.name
                print("PASS: Earlier drafts did not consume the reserved control, and the next released only after extension")

                frappe.db.set_value("Registry Patient Role", patient["patient_id"], "administrative_sex", "male")
                frappe.local.response = frappe._dict()
                with patch.dict(frappe.conf, {"open_practice_novitas_registry": None}):
                    download_837p(batch.name)
                assert frappe.local.response["filecontent"] == payload
                checks = TestCase()
                check_frozen_claim_office_scope(frappe, checks, batch, payload, scope, case)
                verify_novitas_report_import(checks, batch.reload(), payload, REGISTRAR, OTHER_REGISTRAR)
                print("PASS: Matching raw 999 and 277CA were retained against the frozen Colorado 837P")
                print("PASS: One correlated 277CA retains a receiver and provider rejection without accepting a different tax ID")
        finally:
            write_bench_site_config(config_path, original_config)
            remove_novitas_fixture(roster_path)
    finally:
        frappe.destroy()
    print("PASS: Wrapped in-person registry session produced one reviewable mock openChart claim on retry")
    print("PASS: The frozen Colorado 837P uses registry administrative sex and excludes staff-only identity")


def _check_frozen_subscriber(segments, redacted, protected, member_id):
    """Check the exact roster projection and where each subscriber element is stored."""
    start, = [i for i, row in enumerate(segments) if row[:2] == ["NM1", "IL"]]
    subscriber = [
        ["NM1", "IL", "1", "ROSTERTEST", "EXAMPLE", "", "", "", "MI", member_id],
        ["N3", "20 EXAMPLE AVE"],
        ["N4", "DENVER", "CO", "80201"],
        ["DMG", "D8", "19500101", "F"],
    ]
    # This fixture records Spanish. Match the whole tag, never substrings of other values.
    assert all(value.casefold() != "es" for row in segments for value in row)
    for record in (redacted, protected):
        assert '"es"' not in json.dumps(record).casefold()
    assert segments[start:start + len(subscriber)] == subscriber
    assert [row for row in segments if row[0] == "DMG"] == [subscriber[-1]]
    for index, row in enumerate(subscriber, start):
        assert redacted["segments"][index] == [row[0]] + [None] * (len(row) - 1)
        assert protected[str(index)] == row[1:]


def _wrap_flu_visit(biller, scope, patient, day, slot):
    visit = api_ok(biller, "book_session", {
        **scope, "provider_id": RENDERER, "patient_id": patient, "location_id": "alf-bound-fixture", "mode": "in-person",
        "day": day, "time": slot,
    })
    selection = {**scope, "appointment_id": visit["appointment_id"]}
    for stage in ("scheduled", "available", "ready", "started", "ended"):
        values = {**selection, "stage": stage}
        if stage == "ended":
            values["chart_complete"] = True
        wrapped = api_ok(biller, "advance_session", values)
    assert wrapped["stage"] == "wrapped"
    return selection


def _wrap_flu_case(biller, scope, patient, day, slot):
    selection = _wrap_flu_visit(biller, scope, patient, day, slot)
    return api_ok(biller, "prepare_mock_billing", selection)["billing_case_id"]


def check_claim_coverage_history(base_url, site, sites_path, password):
    """PR-07-L97: read the actual frozen references after correcting the member number."""
    import frappe

    from open_practice.registry.patients import parse_identity
    from open_practice.tests.test_billing import SYNTHETIC_ROSTER_CSV

    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    staff = HttpSession(base_url, site)
    staff.login(REGISTRAR, password)
    identity = {
        "practice_id": scope["practice_id"], "legal_name": {"given": ["EXAMPLE"], "family": "VERSIONTEST"},
        "birth_date": "1950-01-01",
    }
    search = api_ok(staff, "search_candidates", identity)
    patient = api_ok(staff, "register_patient", {
        **identity, **scope, "match_check": search["match_check"], "registration_mode": "new_party",
        "administrative_sex": "female",
    }, key="synthetic-coverage-claim-patient")
    subject = {"practice_id": scope["practice_id"], "patient_id": patient["patient_id"]}
    frappe.init(site=site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        config, path, original, roster_path = configure_novitas_fixture(
            frappe, scope["practice_id"], {"BILLING-TEST-000001": subject["patient_id"]},
            roster_csv=SYNTHETIC_ROSTER_CSV.replace("ROSTERTEST", "VERSIONTEST"),
            renderer_rules=[synthetic_renderer_rule(scope["practice_id"], scope["office_id"])],
        )
        try:
            payer = parse_identity({"single": "Synthetic Colorado Payer"}, SYNTHETIC_DOB)
            config["open_practice_novitas_payer_party"] = "synthetic-colorado-payer"
            insert_fixture(
                frappe, "Registry Party", config["open_practice_novitas_payer_party"],
                practice=subject["practice_id"], kind="organization",
                legal_name_json=json.dumps(payer["legal_name"]), legal_name_key=payer["match_key"],
            )
            with patch.dict(frappe.conf, config):
                frappe.set_user("Administrator")
                settings = frappe.get_single("OpenPractice EDI Settings")
                settings.update({"first_interchange_control": 740_001, "last_interchange_control": None})
                settings.save()
                frappe.db.commit()
                wait_for_billing_config()
                _verify_coverage_release(frappe, staff, scope, subject)
        finally:
            write_bench_site_config(path, original)
            remove_novitas_fixture(roster_path)
    finally:
        frappe.destroy()
    print("PASS: PR-07-L97 persisted both service-date coverage references through correction and blocked stale release")


def _verify_coverage_release(frappe, staff, scope, subject):
    from unittest import TestCase

    from open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import download_837p

    values = {
        "payer_party_id": frappe.conf["open_practice_novitas_payer_party"], "member_id": SYNTHETIC_ROSTER_MBI,
        "priority": "primary", "subscriber": "self", "relationship": "self",
    }

    def change(day, prior=None, **changes):
        revision = api_ok(staff, "read_patient", subject)["revision"]
        action = {"action": "revise", "fact_id": prior["fact_id"]} if prior else {}
        return api_ok(staff, "change_patient_fact", fact_request(
            subject, revision, "coverage", day, values={**values, **changes}, **action,
        ), key=f"synthetic-coverage-claim-{revision}")["fact"]

    day_one, day_two = "2026-11-25", "2026-11-26"
    first = change(day_one)
    second = change(day_two, first, group_number="synthetic-second")
    cases = [
        _wrap_flu_case(staff, scope, subject["patient_id"], day, slot)
        for day, slot in [(day_one, "09:10"), (day_two, "09:10"), (day_two, "09:40"), (day_two, "10:10")]
    ]
    frappe.set_user(REGISTRAR)
    for name in cases:
        case = frappe.get_doc("OpenPractice Billing Case", name)
        case.place_of_service = "60"
        case.coverage_verified = 1
        case.save().submit()

    def draft(names):
        return frappe.get_doc(
            doctype="OpenPractice Claim Batch", billing_cases=[{"billing_case": name} for name in names],
        ).insert()

    batch = draft(cases[:2])
    pending = draft(cases[2:3])
    revised_batch = draft(cases[3:])
    batch.submit()
    download_837p(batch.name)
    original = frappe.local.response["filecontent"]
    assert original.count(f"*MI*{SYNTHETIC_ROSTER_MBI}~".encode("ascii")) == 2
    digest = hashlib.sha256(original).hexdigest()
    assert digest == batch.file_sha256
    expected = {cases[0]: first["version_id"], cases[1]: second["version_id"]}
    snapshot_id = batch.phi_snapshot_ref

    def read_versions():
        frozen = frappe.get_doc("OpenPractice Claim PHI Snapshot", snapshot_id)
        assert frozen.submission == batch.name
        assert frozen.get("coverage_versions"), "Released claim lost its coverage version references"
        return json.loads(frozen.coverage_versions)

    assert read_versions() == expected
    assert all(ref not in batch.frozen_billing and ref.encode() not in original for ref in expected.values())
    assert values["member_id"] not in batch.frozen_billing
    frappe.db.commit()

    # Changing the restricted pointer alone leaves the wire bytes unchanged.
    # The commitment in the paired billing record must still reject it.
    for incorrect in (None, json.dumps({cases[0]: second["version_id"], cases[1]: first["version_id"]})):
        frappe.db.set_value("OpenPractice Claim PHI Snapshot", snapshot_id, "coverage_versions", incorrect)
        with TestCase().assertRaisesRegex(frappe.ValidationError, "could not be reconstructed"):
            download_837p(batch.name)
        frappe.db.rollback()

    _check_tampered_coverage(frappe, batch, expected, download_837p)
    batch.reload()
    batch.portal_reference = "SYNTHETIC-COVERAGE-RELEASE"
    batch.save()
    assert batch.upload_file_sha256 == digest
    frappe.db.commit()
    # A same-member revision must also require a fresh approval.
    third = change(day_two, second, group_number="synthetic-changed")
    with TestCase().assertRaisesRegex(frappe.ValidationError, "coverage version"):
        pending.reload().submit()
    assert not pending.reload().phi_snapshot_ref and not pending.file_sha256 and pending.docstatus == 0
    assert not frappe.db.exists("OpenPractice Claim PHI Snapshot", {"submission": pending.name})
    assert not frappe.db.get_value("OpenPractice Billing Case", cases[2], "claim_batch")
    frappe.db.rollback()

    _check_coverage_reapproval(frappe, revised_batch, cases[3], cases[0], second, third)
    corrected = change(day_two, third, member_id=SYNTHETIC_CORRECTED_MBI)
    current = api_ok(staff, "read_patient", {**subject, "as_of": day_two, "include_history": True})
    assert current["coverages"][0]["version_id"] == corrected["version_id"]
    assert current["coverages"][0]["values"]["member_id"] == SYNTHETIC_CORRECTED_MBI
    versions = read_versions()
    assert versions == expected
    history = {row["version_id"]: row for row in current["coverage_history"]}
    for case_id, ref in versions.items():
        assert frappe.db.get_value("OpenPractice Billing Case", case_id, "claim_batch") == batch.name
        assert history[ref]["values"]["member_id"] == values["member_id"]
    batch.reload()
    assert batch.phi_snapshot_ref == snapshot_id and batch.file_sha256 == digest
    frappe.local.response = frappe._dict()
    download_837p(batch.name)
    assert frappe.local.response["filecontent"] == original
    with TestCase().assertRaisesRegex(frappe.ValidationError, "member"):
        pending.reload().submit()
    assert not pending.reload().phi_snapshot_ref and not pending.file_sha256
    frappe.db.rollback()
    _check_replacement_roster(frappe, pending, cases[2], corrected)
    # Correct a second live source after approval and the simulated upload.
    before = api_ok(staff, "read_patient", subject)
    assert before["birth_date"] == "1950-01-01"
    changed = api_ok(staff, "update_patient", {
        **subject, "expected_revision": before["revision"], "reason_code": "verified_correction",
        "changes": {"birth_date": SYNTHETIC_CORRECTED_DOB},
    }, key="synthetic-coverage-claim-dob")
    assert changed["revision"] != before["revision"]
    assert api_ok(staff, "read_patient", subject)["birth_date"] == SYNTHETIC_CORRECTED_DOB
    _check_corrected_claim_evidence(frappe, batch, original)
    _check_submitted_diagnoses(frappe, staff, batch, cases[0], original)
    assert batch.phi_snapshot_ref == snapshot_id and read_versions() == expected
    print("PASS: Service-date coverage and the frozen claim stayed consistent after correction")


def _check_corrected_claim_evidence(frappe, batch, original):
    """EB-16 and PR-07-L97 share the same released file, restricted snapshot and upload."""
    from base64 import b64encode
    from contextlib import ExitStack

    from open_practice.open_practice.doctype.openpractice_claim_batch import openpractice_claim_batch as claims
    from open_practice.tests.test_novitas_ack import response_277, response_999

    digest = hashlib.sha256(original).hexdigest()
    reference = "SYNTHETIC-COVERAGE-RELEASE"
    assert original.count(b"DMG*D8*19500101*") == 2
    reports = {"999": response_999(original, transaction=True), "277CA": response_277(original, summary_counts=True)}
    events = {"submission": batch.name, "performed_by": REGISTRAR, "file_sha256": digest}
    count = frappe.db.count("OpenPractice Reconstruction Event", events)
    frappe.local.response = frappe._dict()
    with ExitStack() as offline:
        offline.enter_context(patch("claimlab.x837p.build_segments", side_effect=AssertionError("Exporter called")))
        for name in ("load_site_registry_identity", "load_site_roster"):
            offline.enter_context(patch.object(claims, name, side_effect=AssertionError(f"Live lookup via {name}")))
        claims.download_837p(batch.name)
        assert frappe.local.response["filecontent"] == original
        for kind, report in reports.items():
            result = claims.record_novitas_acknowledgment(batch.name, b64encode(report).decode("ascii"))
            assert (result["kind"], result["status"]) == (kind, "Accepted")
            assert result["portal_result"] == ("Awaiting acknowledgments" if kind == "999" else "Accepted")
    frappe.db.commit()
    batch.reload()
    assert batch.portal_reference == reference and batch.portal_result == "Accepted"
    assert batch.file_sha256 == batch.upload_file_sha256 == digest
    assert frappe.db.count("OpenPractice Reconstruction Event", events) == count + 1
    rows = frappe.get_all(
        "OpenPractice Claim Acknowledgment",
        filters={"submission": batch.name},
        fields=["report_type", "report_sha256", "outbound_sha256", "portal_reference", "recorded_by"],
    )
    assert len(rows) == 2 and {row.report_type for row in rows} == set(reports)
    for row in rows:
        assert row.report_sha256 == hashlib.sha256(reports[row.report_type]).hexdigest()
        assert (row.outbound_sha256, row.portal_reference, row.recorded_by) == (digest, reference, REGISTRAR)
    print("PASS: EB-16 retained the same upload, audited bytes and both reports after identity and coverage edits")


def _check_submitted_diagnoses(frappe, staff, batch, name, original):
    from unittest import TestCase

    from open_practice.mock_openchart import read_mock_response
    from open_practice.open_practice.doctype.openpractice_claim_batch import openpractice_claim_batch as claims

    events = {"submission": batch.name, "performed_by": REGISTRAR, "file_sha256": batch.file_sha256}
    before = frappe.db.count("OpenPractice Reconstruction Event", events)
    route = f"/api/method/{claims.__name__}.compare_submitted_diagnoses"
    status, response = staff.request("POST", route, {"name": name}, csrf=staff.csrf)
    check_status("compare the submitted case", status, 200)
    assert "no-store" in staff.last_headers.get("Cache-Control", "").lower()
    assert response["message"] == {"submitted": ["Z23"], "current": ["Z23"], "status": "unchanged"}

    # The HTTPS read committed its own audit event outside this read-only snapshot.
    frappe.db.rollback()
    assert frappe.db.count("OpenPractice Reconstruction Event", events) == before + 1
    case = frappe.get_doc("OpenPractice Billing Case", name)
    message = read_mock_response(case.chart_encounter_ref)
    diagnosis = message["payload"]["conditions"][0]
    diagnosis["version"] = 2
    diagnosis["code"]["code"] = "I10"
    with patch("open_practice.mock_openchart.read_mock_response", return_value=message):
        assert claims.compare_submitted_diagnoses(name) == {
            "submitted": ["Z23"], "current": ["I10"], "status": "changed",
        }
        message["payload"] = {"result": "no_billable_facts"}
        assert claims.compare_submitted_diagnoses(name) == {
            "submitted": ["Z23"], "current": [], "status": "no_billable_facts",
        }
    frappe.db.commit()
    assert frappe.db.count("OpenPractice Reconstruction Event", events) == before + 3
    frappe.set_user(OTHER_REGISTRAR)
    try:
        with TestCase().assertRaises(frappe.PermissionError):
            claims.compare_submitted_diagnoses(name)
    finally:
        frappe.set_user(REGISTRAR)
    claims.download_837p(batch.name)
    assert frappe.local.response["filecontent"] == original and batch.reload().portal_result == "Accepted"
    assert case.reload().claim_batch == batch.name
    print("PASS: EB-16 compared one signed correction with the submitted codes and kept the accepted file intact")


def _check_replacement_roster(frappe, batch, case, corrected):
    from unittest import TestCase

    from open_practice.open_practice.doctype.openpractice_billing_case.openpractice_billing_case import (
        reapprove_registry_coverage, review_registry_coverage,
    )
    from open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import download_837p

    path = Path(frappe.get_site_path("private", "openpractice-novitas-synthetic-roster.csv"))
    old = frappe.conf["open_practice_novitas_roster_approval"]["sha256"]
    path.write_bytes(path.read_bytes().replace(
        SYNTHETIC_ROSTER_MBI.encode("ascii"), SYNTHETIC_CORRECTED_MBI.encode("ascii"),
    ))
    with TestCase().assertRaisesRegex(frappe.ValidationError, "approval digest"):
        review_registry_coverage(case)
    new = hashlib.sha256(path.read_bytes()).hexdigest()
    approval = {"reference": "LOCAL-CORRECTED-COVERAGE", "sha256": new}
    with patch.dict(frappe.conf, {"open_practice_novitas_roster_approval": approval}):
        preview = review_registry_coverage(case)
        assert preview["changed"] and preview["roster_changed"] and preview["roster_digest"] == new
        assert preview["digest"] == hashlib.sha256(corrected["version_id"].encode()).hexdigest()
        with TestCase().assertRaisesRegex(frappe.ValidationError, "changed again"):
            reapprove_registry_coverage(case, preview["digest"], old)
        reapprove_registry_coverage(case, preview["digest"], new)
        assert frappe.db.exists("Comment", {
            "reference_doctype": "OpenPractice Billing Case", "reference_name": case,
            "comment_type": "Info", "owner": REGISTRAR,
            "content": ["like", f"%Approved roster changed from {old} to {new}.%"],
        })
        batch.reload().submit()
        download_837p(batch.name)
        assert f"*MI*{SYNTHETIC_CORRECTED_MBI}~".encode("ascii") in frappe.local.response["filecontent"]
        frappe.db.commit()
    print("PASS: A corrected synthetic roster and current coverage required explicit joint approval")


def _check_tampered_coverage(frappe, batch, versions, download):
    from unittest import TestCase

    swapped = json.dumps(dict(zip(versions, reversed(list(versions.values())))))
    for replacement in (None, swapped):
        redacted = json.loads(batch.frozen_billing)
        if replacement:
            redacted["coverage_versions_sha256"] = hashlib.sha256(replacement.encode()).hexdigest()
        else:
            del redacted["coverage_versions_sha256"]
        frappe.db.set_value(batch.doctype, batch.name, "frozen_billing", json.dumps(redacted))
        frappe.db.set_value("OpenPractice Claim PHI Snapshot", batch.phi_snapshot_ref, "coverage_versions", replacement)
        with TestCase().assertRaisesRegex(frappe.ValidationError, "could not be reconstructed"):
            download(batch.name)
        frappe.db.rollback()
    for new_scope in ([], [[PRACTICE_B, OFFICE_B]]):
        altered = {**json.loads(batch.frozen_billing), "registry_scope": new_scope}
        frappe.db.set_value(batch.doctype, batch.name, "frozen_billing", json.dumps(altered))
        with patch.dict(frappe.flags, in_test=False):
            frappe.set_user(OTHER_REGISTRAR)
            try:
                with TestCase().assertRaises(frappe.PermissionError):
                    download(batch.name)
                outside = frappe.get_doc(batch.doctype, batch.name)
                outside.portal_reference = "SYNTHETIC-BAD-SCOPE"
                with TestCase().assertRaises(frappe.PermissionError):
                    outside.save()
                assert not frappe.db.exists("OpenPractice Reconstruction Event", {
                    "submission": batch.name, "performed_by": OTHER_REGISTRAR,
                })
            finally:
                frappe.set_user(REGISTRAR)
                frappe.db.rollback()


def _check_coverage_reapproval(frappe, batch, case, released, previous, current):
    from unittest import TestCase

    from open_practice.open_practice.doctype.openpractice_billing_case.openpractice_billing_case import (
        reapprove_registry_coverage, review_registry_coverage,
    )

    roster = frappe.conf["open_practice_novitas_roster_approval"]["sha256"]
    old_digest = hashlib.sha256(previous["version_id"].encode()).hexdigest()
    expected = hashlib.sha256(current["version_id"].encode()).hexdigest()
    with TestCase().assertRaisesRegex(frappe.ValidationError, "unreleased"):
        reapprove_registry_coverage(released, expected, roster)
    with TestCase().assertRaisesRegex(frappe.ValidationError, "changed again"):
        reapprove_registry_coverage(case, old_digest, roster)
    assert frappe.db.get_value("OpenPractice Billing Case", case, "registry_coverage_sha256") == old_digest
    with patch.dict(frappe.flags, in_test=False):
        frappe.set_user(OTHER_REGISTRAR)
        try:
            with TestCase().assertRaises(frappe.PermissionError):
                reapprove_registry_coverage(case, expected, roster)
        finally:
            frappe.set_user(REGISTRAR)
    preview = review_registry_coverage(case)
    assert preview == {"changed": True, "digest": expected, "roster_digest": roster, "roster_changed": False}
    for _ in range(2):
        assert reapprove_registry_coverage(case, expected, roster) == {"approved": True}
    assert review_registry_coverage(case) == {**preview, "changed": False}
    notes = frappe.get_all("Comment", filters={
        "reference_doctype": "OpenPractice Billing Case", "reference_name": case, "comment_type": "Info",
        "owner": REGISTRAR, "content": ["like", f"%{old_digest}%{expected}%"],
    }, pluck="content")
    assert len(notes) == 1 and "Approved roster changed" not in notes[0]
    batch.reload().submit()
    stored = frappe.db.get_value("OpenPractice Claim PHI Snapshot", batch.phi_snapshot_ref, "coverage_versions")
    assert json.loads(stored) == {case: current["version_id"]}
    frappe.db.commit()
    print("PASS: A scoped biller reapproved one corrected version once while the released claim stayed locked")


def check_colorado_subscribers(segments, expected_members):
    """Both public examples may repeat. Match each patient and member to the exact claim."""
    observed = {}
    subscriber = None
    for row in segments:
        if row[:2] == ["NM1", "IL"]:
            assert subscriber is None and row[8] == "MI"
            subscriber = (row[3], row[9])
        elif row[0] == "CLM":
            assert subscriber is not None and row[1] not in observed
            observed[row[1]] = subscriber
            subscriber = None
    assert subscriber is None and observed == expected_members


def check_colorado_25_claim_batch(base_url, site, sites_path, password):
    import frappe

    from open_practice.tests.test_billing import SYNTHETIC_ROSTER_CSV

    biller = HttpSession(base_url, site)
    biller.login(REGISTRAR, password)
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    subscribers = {}
    roster_rows = [SYNTHETIC_ROSTER_CSV.splitlines()[0]]
    member_by_patient = {}
    for number, suffix in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXY", start=1):
        ref = f"BILLING-TEST-{number:06d}"
        family = f"VAXTEST{suffix}"
        identity = {
            "practice_id": scope["practice_id"], "legal_name": {"given": ["SYNTHETIC"], "family": family},
            "birth_date": "1950-01-01",
        }
        match = api_ok(biller, "search_candidates", identity)
        patient = api_ok(biller, "register_patient", {
            **scope, **identity, "match_check": match["match_check"], "registration_mode": "new_party",
            "administrative_sex": "female",
        }, key=f"synthetic-colorado-batch-patient-{number}")
        subscribers[ref] = patient["patient_id"]
        # Vary the member value, retain 25 distinct synthetic subscriber bindings.
        member = SYNTHETIC_ROSTER_MBI if number % 2 else SYNTHETIC_CORRECTED_MBI
        member_by_patient[patient["patient_id"]] = (family, member)
        roster_rows.append(f"{ref},SYNTHETIC,{family},1950-01-01,F,25 QA AVENUE,DENVER,CO,80201,{member}")

    frappe.init(site=site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        config, config_path, original, roster_path = configure_novitas_fixture(
            frappe, scope["practice_id"], subscribers, roster_csv="\n".join(roster_rows) + "\n",
            renderer_rules=[synthetic_renderer_rule(scope["practice_id"], scope["office_id"])],
        )
        try:
            wait_for_billing_config()
            cases = []
            start = datetime.fromisoformat("2026-11-24T08:00")
            for index, patient_id in enumerate(subscribers.values()):
                slot = start + timedelta(minutes=15 * index)
                cases.append(_wrap_flu_case(
                    biller, scope, patient_id, slot.date().isoformat(), slot.strftime("%H:%M"),
                ))
            assert len(set(cases)) == 25
            with patch.dict(frappe.conf, config):
                expected_members = {
                    case: member_by_patient[patient]
                    for case, patient in zip(cases, subscribers.values(), strict=True)
                }
                batch = check_colorado_batch_release(
                    frappe, config["open_practice_novitas_registry"], cases, expected_members,
                )
                frappe.db.commit()
                audits = {"submission": batch, "performed_by": REGISTRAR}
                count = frappe.db.count("OpenPractice Reconstruction Event", audits)
                frappe.db.rollback()
                check_mixed_claim_readback(biller, batch, cases, password)
                assert frappe.db.count("OpenPractice Reconstruction Event", audits) == count + 2
                assert not frappe.db.exists("OpenPractice Reconstruction Event", {
                    "submission": batch, "performed_by": OTHER_REGISTRAR,
                })
        finally:
            write_bench_site_config(config_path, original)
            remove_novitas_fixture(roster_path)
    finally:
        frappe.destroy()


def check_colorado_batch_release(frappe, registry_config, cases, expected_members):
    from base64 import b64encode
    from unittest import TestCase

    from claimlab.x837p import parse
    from open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import (
        download_837p, record_novitas_acknowledgment,
    )
    from open_practice.tests.test_novitas_ack import response_277, response_999

    frappe.set_user("Administrator")
    settings = frappe.get_single("OpenPractice EDI Settings")
    settings.update({"first_interchange_control": 730_001, "last_interchange_control": None})
    settings.save()
    frappe.set_user(REGISTRAR)
    for case_id in cases:
        case = frappe.get_doc("OpenPractice Billing Case", case_id)
        case.place_of_service = "60"
        case.coverage_verified = 1
        case.save().submit()

    batch = frappe.get_doc(
        doctype="OpenPractice Claim Batch", billing_cases=[{"billing_case": case_id} for case_id in cases],
    ).insert()
    subscribers = dict(registry_config["subscribers"])
    subscribers["BILLING-TEST-000025"] = subscribers["BILLING-TEST-000024"]
    with patch.dict(frappe.conf, {"open_practice_novitas_registry": {**registry_config, "subscribers": subscribers}}):
        with patch.dict(frappe.flags, in_test=False):
            for ref in ("BILLING-TEST-000024", "BILLING-TEST-000025"):
                name = frappe.db.get_value("OpenPractice Billing Case", {"name": ["in", cases], "subscriber_ref": ref})
                assert name and not frappe.get_doc("OpenPractice Billing Case", name).has_permission("read")
            with TestCase().assertRaises(frappe.PermissionError):
                batch.submit()
    batch.reload()
    assert batch.docstatus == 0 and not batch.phi_snapshot_ref and not batch.file_sha256
    assert not frappe.db.exists("OpenPractice Claim PHI Snapshot", {"submission": batch.name})
    assert not any(frappe.get_all("OpenPractice Billing Case", filters={"name": ["in", cases]}, pluck="claim_batch"))

    batch.submit()
    assert batch.interchange_control == "000730001"
    assert batch.claim_count == 25
    assert set(frappe.get_all("OpenPractice Billing Case", filters={"claim_batch": batch.name}, pluck="name")) == set(cases)
    download_837p(batch.name)
    payload = frappe.local.response["filecontent"]
    digest = hashlib.sha256(payload).hexdigest()
    assert digest == batch.file_sha256
    segments = parse(payload.decode("ascii"))
    assert segments[0][15] == "T"
    assert [row[0] for row in segments if row[0] in {"ST", "SE"}] == ["ST", "SE"]
    assert {row[1] for row in segments if row[0] == "CLM"} == set(cases)
    assert len(expected_members) == 25 and len(set(expected_members.values())) == 25
    check_colorado_subscribers(segments, expected_members)
    assert [row[1] for row in segments if row[0] == "SV1"] == ["HC:G0008"] * 25
    assert [row[1] for row in segments if row[0] == "HI"] == ["ABK:Z23"] * 25
    with patch.dict(frappe.conf, {"open_practice_novitas_registry": None}):
        download_837p(batch.name)
        assert frappe.local.response["filecontent"] == payload

    reference = "SYNTHETIC-25-CLAIM-COLORADO"
    batch.portal_reference = reference
    batch.save()
    file_report = response_999(payload)
    claim_report = response_277(payload, rejected={cases[-1]}, summary_counts=True,
                                payer_controls={cases[0]: "000017X"})
    file_ack = record_novitas_acknowledgment(batch.name, b64encode(file_report).decode("ascii"))
    assert (file_ack["kind"], file_ack["portal_result"]) == ("999", "Awaiting acknowledgments")
    contradictory = response_277(payload, summary_counts=True).replace(
        b"QTY*90*25~\r\nQTY*AA*0~", b"QTY*90*24~\r\nQTY*AA*1~",
    )
    with TestCase().assertRaisesRegex(frappe.ValidationError, "277CA claim quantities"):
        record_novitas_acknowledgment(batch.name, b64encode(contradictory).decode("ascii"))
    contradictory_status = response_277(payload, summary_counts=True).replace(
        b"STC*A2:20*20261126*WQ~", b"STC*A2:20*20261126*WQ*25******A7:504~", 1,
    )
    with TestCase().assertRaisesRegex(frappe.ValidationError, "status categories conflict"):
        record_novitas_acknowledgment(batch.name, b64encode(contradictory_status).decode("ascii"))
    batch.reload()
    assert (batch.file_ack, batch.claim_ack, batch.portal_result) == ("Accepted", "Pending", "Awaiting acknowledgments")
    assert not frappe.db.exists("OpenPractice Claim Acknowledgment", {"submission": batch.name, "report_type": "277CA"})

    claim_ack = record_novitas_acknowledgment(batch.name, b64encode(claim_report).decode("ascii"))
    assert (claim_ack["kind"], claim_ack["portal_result"]) == ("277CA", "Rejected")
    assert record_novitas_acknowledgment(batch.name, b64encode(claim_report).decode("ascii")) == claim_ack
    batch.reload()
    assert (batch.portal_reference, batch.upload_file_sha256, batch.file_ack, batch.claim_ack) == (
        reference, digest, "Accepted", "Rejected",
    )
    reports = frappe.get_all(
        "OpenPractice Claim Acknowledgment",
        filters={"submission": batch.name, "outbound_sha256": digest, "portal_reference": reference},
        fields=["report_type", "report_sha256"],
    )
    assert {row.report_type: row.report_sha256 for row in reports} == {
        "999": hashlib.sha256(file_report).hexdigest(), "277CA": hashlib.sha256(claim_report).hexdigest(),
    }
    print("PASS: The 25-claim batch refused contradictory 277CA quantities and retained the matching mixed report")
    return batch.name


def check_mixed_claim_readback(biller, batch, cases, password):
    from open_practice.open_practice.doctype.openpractice_claim_batch import openpractice_claim_batch as claims

    route = f"/api/method/{claims.__name__}.claim_results"
    expected = {case: {"case": case, "status": "Accepted", "payer_control": None} for case in cases}
    expected[cases[0]]["payer_control"] = "000017X"
    expected[cases[-1]]["status"] = "Rejected"
    reopened = HttpSession(biller.base_url, biller.site)
    reopened.login(REGISTRAR, password)
    for staff in (biller, reopened):
        status, response = staff.request("POST", route, {"name": batch}, csrf=staff.csrf)
        check_status("read claim outcomes", status, 200)
        assert "no-store" in staff.last_headers.get("Cache-Control", "").lower()
        result = response["message"]
        assert set(result) == {"scope", "claims"} and result["scope"] == "claim"
        assert len(result["claims"]) == 25 and {row["case"]: row for row in result["claims"]} == expected
    outsider = HttpSession(biller.base_url, biller.site)
    outsider.login(OTHER_REGISTRAR, password)
    status, response = outsider.request("POST", route, {"name": batch}, csrf=outsider.csrf)
    check_status("deny a biller outside the frozen practice", status, 403)
    assert "no-store" in outsider.last_headers.get("Cache-Control", "").lower()
    assert "000017X" not in json.dumps(response) and not response.get("message")
    print("PASS: Two HTTPS sessions read 24 accepted and one rejected claim. Other-practice access was denied")


def api_ok(session, operation, request, *, key=None):
    if operation == "book_session" and key is None:
        key = secrets.token_hex(16)
    status, response = session.request(
        "POST", f"{REGISTRY_API}.{operation}", {"request": request},
        csrf=session.csrf, idempotency_key=key,
    )
    return checked_api_result(session, operation, status, response)


def checked_api_result(session, operation, status, response):
    check_status(f"registry {operation}", status, 200)
    assert "no-store" in session.last_headers.get("Cache-Control", "").lower()
    message = response.get("message", {})
    assert message.get("status") == "ok" and message.get("request_id"), "Missing success envelope."
    assert isinstance(message.get("result"), dict), "Missing registry result."
    return message["result"]


def api_error(session, operation, request, *, status, code, key=None):
    if operation == "book_session" and key is None:
        key = secrets.token_hex(16)
    actual_status, response = session.request(
        "POST", f"{REGISTRY_API}.{operation}", {"request": request},
        csrf=session.csrf, idempotency_key=key,
    )
    check_status(f"registry {operation} {code}", actual_status, status)
    assert "no-store" in session.last_headers.get("Cache-Control", "").lower()
    message = response.get("message", {})
    assert message.get("code") == code and message.get("request_id"), "Unexpected error envelope."
    assert "result" not in message, "A failed request disclosed a registry result."
    assert not {"exception", "exc", "_server_messages"} & response.keys(), "Error leaked details."
    rendered = json.dumps(response, ensure_ascii=False)
    assert "Évidence" not in rendered and SYNTHETIC_DOB not in rendered
    assert SYNTHETIC_CORRECTED_DOB not in rendered, "Error echoed a patient value."
    return message


def verify_mistaken_retirement(frappe, audit, review_id):
    practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
    review = frappe.get_doc("Registry Person Link Review", review_id)
    assert (review.practice, review.kind, review.state, review.route) == (
        practice, "duplicate_retirement", "rejected", "independent",
    )
    assert review.decider_roster == "synthetic-registered-practice-reader"
    parallel = frappe.get_all("Registry Person Link Review", filters={
        "practice": practice, "kind": "duplicate_retirement", "state": "superseded",
        "decision_event": review.decision_event,
    }, fields=["name", "decider_roster"])
    proposal = audit.read_event_after(
        practice, review.proposal_event, action="open_duplicate_retirement",
        subjects=[review.name, review.party_a, review.party_b],
    )
    event = audit.read_event_after(
        practice, review.decision_event, action="decline_duplicate_retirement",
        subjects=[review_id, MISTAKEN_FIRST, MISTAKEN_SECOND, proposal["relationship_work"]],
    )
    assert sorted(row.name for row in parallel) == event["superseded_reviews"]
    assert parallel and all(not row.decider_roster for row in parallel)
    edge, = frappe.get_all("Registry Same Person Edge", filters={
        "practice": practice, "party_a": MISTAKEN_FIRST + "-party", "party_b": MISTAKEN_SECOND + "-party",
    }, fields=["name", "signer", "ended_at", "end_signer", "end_reason"])
    assert edge.signer == GUARANTOR_READER_BINDING and edge.signer != review.decider_roster
    assert edge.ended_at and edge.end_reason == "mistaken" and edge.end_signer
    split, = frappe.get_all("Registry Split Review", filters={"practice": practice, "edge": edge.name},
                            fields=["name", "state", "ending_review"])
    assert split.state == "pending"
    assert frappe.db.get_value("Registry Person Link Review", split.ending_review, "proposer_roster") == (
        review.decider_roster
    )
    from open_practice.registry import same_person

    patients = [MISTAKEN_FIRST, MISTAKEN_SECOND]
    parties = {key + "-party" for key in patients}
    pair, = frappe.get_all("Registry Pair Protection", filters={"practice": practice, "split_review": split.name},
                           fields=["party_a", "party_b", "state", "charge_state"])
    assert {pair.party_a, pair.party_b} == parties and (pair.state, pair.charge_state) == ("open", "held")
    for party in parties:
        assert same_person.members(practice, party) == {party}
        assert same_person.protected_members(practice, party) == parties
    work = frappe.get_all("Registry Duplicate Work", filters={
        "practice": practice, "kind": "relationship_review", "duplicate_patient": ["in", patients],
        "staying_patient": ["in", patients],
    }, fields=["state", "duplicate_patient"])
    assert {row.duplicate_patient for row in work} == set(patients) and all(row.state == "resolved" for row in work)
    assert not frappe.db.exists("Registry Gateway Handoff", {
        "practice": practice, "duplicate_patient": ["in", [MISTAKEN_FIRST, MISTAKEN_SECOND]],
    })
    events = [json.loads(raw) if isinstance(raw, str) else raw for raw in frappe.get_all(
        "Registry Audit Event", filters={"practice": practice}, pluck="metadata",
    )]
    decisions = [item for item in events if review_id in item["subjects"]]
    refusal, = [item for item in decisions if item["action"] == "decline_duplicate_retirement"]
    assert refusal["event_id"] == review.decision_event and refusal["actor_id"] == review.decider_roster
    assert not any(item["action"] == "retire_duplicate" for item in decisions)
    audit.verify_practice(practice)


def check_mistaken_retirement(registrar, verifier, link_signer, manager):
    """PR-15-L344. The second human refuses retirement before a separately reviewed ending."""
    scope = {"practice_id": json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))["practice_id"]}
    run_audit_fixture(manager, "seed-mistaken-retirement")
    run_audit_fixture(manager, "mistaken-retirement-evidence")

    def sign_link_change(proposer, kind, proposal):
        base = {**scope, "kind": kind}
        opened = api_ok(proposer, "open_review", {**base, "proposed_action": proposal},
                        key="synthetic-distinct-" + kind)
        target = {**base, "review_id": opened["review_id"]}
        detail = api_ok(link_signer, "read_review", target)
        assert detail["can_decide"] and detail["route"] == "independent"
        return api_ok(link_signer, "decide_review", {
            **target, "review_revision": detail["review_revision"], "comparison": detail["comparison"],
            "decision": "approve", "confirmed_evidence": True,
        })

    link = sign_link_change(registrar, "same_person_link", {
        "party_ids": [MISTAKEN_FIRST + "-party", MISTAKEN_SECOND + "-party"],
        "source_ref": "synthetic-mistaken-original",
    })
    action = {"duplicate_patient_id": MISTAKEN_FIRST, "staying_patient_id": MISTAKEN_SECOND,
              "expected_duplicate_revision": "synthetic-retirement-initial",
              "expected_staying_revision": "synthetic-retirement-initial", "effective_on": "2025-06-01"}
    kind = {**scope, "kind": "duplicate_retirement"}
    opened = api_ok(registrar, "open_review", {**kind, "proposed_action": action}, key="synthetic-distinct-retire")
    target = {**kind, "review_id": opened["review_id"]}
    api_error(link_signer, "read_review", target, status=404, code="not_found")
    detail = api_ok(verifier, "read_review", target)
    assert detail["can_decide"] and detail["route"] == "independent"
    for side, key, name, birth in (
        ("duplicate", MISTAKEN_FIRST, "Synthetic Rowan", "1974-02-05"),
        ("staying", MISTAKEN_SECOND, "Synthetic Arden", "1991-10-12"),
    ):
        assert detail[side]["patient_id"] == key and detail[side]["active"]
        assert detail[side]["legal_name"] == {"single": name} and detail[side]["birth_date"] == birth
    proof = {**scope, "review_id": opened["review_id"], "review_revision": detail["review_revision"],
             "comparison": detail["comparison"]}

    def open_work():
        ids, query = set(), scope
        while True:
            page = api_ok(registrar, "list_duplicate_work", query)
            ids.update(row["work_id"] for row in page["items"])
            if not page["next_cursor"]:
                return ids
            query = {**scope, "after": page["next_cursor"]}

    # Both choices of surviving record may already be on another reviewer's screen.
    parallel = []
    work_ids = {opened["relationship_work_id"]}
    reverse = {**action, "duplicate_patient_id": MISTAKEN_SECOND, "staying_patient_id": MISTAKEN_FIRST}
    for index, proposed in enumerate((action, reverse)):
        other = api_ok(registrar, "open_review", {**kind, "proposed_action": proposed},
                       key=f"synthetic-distinct-parallel-{index}")
        work_ids.add(other["relationship_work_id"])
        other_target = {**kind, "review_id": other["review_id"]}
        pending = api_ok(verifier, "read_review", other_target)
        assert pending["can_decide"] and pending["comparison"]
        parallel.append((other_target, {
            **scope, **proposed, "review_id": other["review_id"], "confirmed_comparison": True,
            "review_revision": pending["review_revision"], "comparison": pending["comparison"],
        }))
    assert len(work_ids) == 2 and work_ids <= open_work()
    refusal = {**proof, "kind": "duplicate_retirement", "decision": "reject"}
    declined = api_ok(verifier, "decide_review", refusal)
    assert declined["status"] == "rejected" and api_ok(verifier, "decide_review", refusal) == declined
    assert work_ids.isdisjoint(open_work())
    retired_requests = {opened["review_id"]}
    for index, (other_target, other_command) in enumerate(parallel):
        api_error(verifier, "retire_duplicate", other_command, status=409, code="stale_revision",
                  key=f"synthetic-distinct-parallel-approval-{index}")
        blocked = api_ok(verifier, "read_review", other_target)
        assert blocked["status"] == "superseded" and blocked["stale_proposal"]
        assert not blocked["can_decide"] and not blocked["comparison"]
        retired_requests.add(other_target["review_id"])
    assert not any(row["review_id"] in retired_requests
                   for row in api_ok(verifier, "list_duplicate_reviews", scope)["items"])
    api_error(verifier, "retire_duplicate", {**proof, **action, "confirmed_comparison": True},
              status=409, code="stale_revision", key="synthetic-distinct-late-approval")
    patient = {**scope, "patient_id": MISTAKEN_FIRST}
    edge, = api_ok(verifier, "list_active_identity_links", patient)["items"]
    assert edge["edge_id"] == link["edge_id"] and edge["edge_revision"] == link["edge_revision"]
    ended = sign_link_change(verifier, "same_person_end", {
        "edge_id": edge["edge_id"], "expected_revision": edge["edge_revision"],
        "reason_code": "mistaken", "source_ref": "synthetic-distinct-correction",
    })
    assert ended["status"] == "approved" and ended["split_review_id"]
    assert not api_ok(verifier, "list_active_identity_links", patient)["items"]
    for key in (MISTAKEN_FIRST, MISTAKEN_SECOND):
        current = api_ok(registrar, "read_patient", {**scope, "patient_id": key})
        assert current["active"] and current["revision"] == "synthetic-retirement-initial"
        assert current["party_id"] == key + "-party" and not current.get("deactivated_on")
    run_audit_fixture(manager, "inspect-mistaken-retirement", patient_id=opened["review_id"])
    print("PASS: Second reviewer declined retirement, mistaken link ended, both patients active and split protected")


def verify_visit_charges(frappe, audit, work):
    """Check the locked MariaDB reads against synthetic rows only. Roll back the billing fixtures."""
    from open_practice.registry.duplicate_retirement import _desk_blocker
    from open_practice.site import registry_binding_fingerprint

    practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name", for_update=True)
    appointment = "OpenPractice Desk Appointment"
    billing = "OpenPractice Billing Case"
    batch = "OpenPractice Claim Batch"
    visit = frappe.db.get_value(appointment, {"registry_patient": VISIT_DUPLICATE, "stage": "wrapped"}, "name")
    assert visit and _desk_blocker(practice, VISIT_DUPLICATE) == ("uncharged_visit", visit)
    for table, column in ((appointment, "registry_patient"), (billing, "registry_binding_sha256")):
        indexes = frappe.db.sql(f"SHOW INDEX FROM `tab{table}`")
        assert any(row[3] == 1 and row[4] == column for row in indexes), column
    events = frappe.get_all("Registry Audit Event", filters={"practice": practice}, pluck="metadata")
    events = [json.loads(item) if isinstance(item, str) else item for item in events]
    held = [item for item in events if item["action"] == "record_duplicate_work" and work in item["subjects"]]
    assert len(held) == 4
    for event in held:
        source = audit._decrypt_value(practice, event["values"]["after"])["source_evidence"]
        assert not source[0]["uncharged_visit"] and source[-1]["desk_hold"] == "uncharged_visit"
        assert len(source[-1]["reference"]) == 64
    audit.verify_practice(practice)
    binding = registry_binding_fingerprint(practice, VISIT_DUPLICATE)
    digest = hashlib.sha256(b"synthetic-visit").hexdigest()
    frappe.db.savepoint("visit_billing")
    try:
        claim = "synthetic-visit-submission"
        case = "synthetic-visit-case"
        frappe.get_doc(doctype=billing, name=case, docstatus=1, source_appointment=visit,
                       registry_binding_sha256=binding, claim_batch=claim).db_insert()
        assert _desk_blocker(practice, VISIT_DUPLICATE) == ("unbilled_charge", case)
        frappe.get_doc(doctype=batch, name=claim, docstatus=1, file_sha256=digest,
                       portal_reference="synthetic", upload_file_sha256="0" * 64).db_insert()
        assert _desk_blocker(practice, VISIT_DUPLICATE) == ("unbilled_charge", case)
        frappe.db.set_value(batch, claim, "upload_file_sha256", digest)
        assert _desk_blocker(practice, VISIT_DUPLICATE) == ("unbilled_charge", case)
        frappe.db.set_value(batch, claim, {"frozen_billing": "{}", "phi_snapshot_ref": "synthetic-snapshot"})
        assert _desk_blocker(practice, VISIT_DUPLICATE) == (None, None)
        direct = "synthetic-visit-direct"
        frappe.get_doc(doctype=billing, name=direct, docstatus=1, registry_binding_sha256=binding).db_insert()
        assert _desk_blocker(practice, VISIT_DUPLICATE) == ("unbilled_charge", direct)
        assert _desk_blocker(practice, VISIT_STAYING) == (None, None)
    finally:
        frappe.db.rollback(save_point="visit_billing")
    assert _desk_blocker(practice, VISIT_DUPLICATE) == ("uncharged_visit", visit)


def check_busy_visit_charge(verifier, command, review, sites_path):
    """A second transaction is writing a direct charge while the reviewer signs."""
    import frappe
    from open_practice.site import registry_binding_fingerprint

    frappe.init(site=verifier.site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        require_disposable_site(frappe)
        binding = registry_binding_fingerprint(command["practice_id"], VISIT_DUPLICATE)
        frappe.get_doc(doctype="OpenPractice Billing Case", name="synthetic-visit-busy", docstatus=1,
                       registry_binding_sha256=binding).db_insert()
        start = monotonic()
        held = api_error(verifier, "retire_duplicate", command, status=409, code="dependency_unavailable",
                         key="synthetic-billing-busy")
        assert monotonic() - start < 10 and held["work_id"]
        assert set(held) == {"status", "code", "request_id", "work_id"}
    finally:
        frappe.db.rollback()
        frappe.destroy()
    released = api_ok(verifier, "read_review", review)
    assert released["can_decide"] and released["comparison"] and released["review_revision"] == command["review_revision"]
    print("PASS: Concurrent billing write held retirement without waiting for the writer to commit")


def check_unfinished_visit_retirement(registrar, verifier, link_signer, manager, sites_path):
    """PR-15-L412. The desk starts a visit after comparison without refreshing the activity summary."""
    run_audit_fixture(manager, "seed-visit-retirement")
    run_audit_fixture(manager, "visit-retirement-evidence")
    office = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    scope = {"practice_id": office["practice_id"]}
    link = {**scope, "kind": "same_person_link"}
    proposal = api_ok(registrar, "open_review", {**link, "proposed_action": {
        "party_ids": [VISIT_DUPLICATE + "-party", VISIT_STAYING + "-party"],
        "source_ref": "synthetic-visit-identity",
    }}, key="synthetic-visit-link")
    target = {**link, "review_id": proposal["review_id"]}
    detail = api_ok(link_signer, "read_review", target)
    api_ok(link_signer, "decide_review", {
        **target, "review_revision": detail["review_revision"], "comparison": detail["comparison"],
        "decision": "approve", "confirmed_evidence": True,
    })
    action = {"duplicate_patient_id": VISIT_DUPLICATE, "staying_patient_id": VISIT_STAYING,
              "expected_duplicate_revision": "synthetic-retirement-initial",
              "expected_staying_revision": "synthetic-retirement-initial", "effective_on": RETIREMENT_MONDAY}
    draft = {**scope, "kind": "duplicate_retirement", "proposed_action": action}
    opened = api_ok(registrar, "open_review", draft, key="synthetic-visit-retire")
    review = {**scope, "kind": "duplicate_retirement", "review_id": opened["review_id"]}
    compared = api_ok(verifier, "read_review", review)
    assert compared["can_decide"] and compared["comparison"]
    command = {**scope, **action, "review_id": opened["review_id"], "confirmed_comparison": True,
               "review_revision": compared["review_revision"], "comparison": compared["comparison"]}

    check_busy_visit_charge(verifier, command, review, sites_path)
    day = {**office, "day": "2025-05-29"}
    site = api_ok(registrar, "list_sessions", day)["locations"][0]["location_id"]
    visit = api_ok(registrar, "book_session", {
        **day, "provider_id": RENDERER, "patient_id": VISIT_DUPLICATE, "location_id": site, "time": "09:10", "mode": "in-person",
    }, key="synthetic-visit-before-retirement")
    work = None
    for stage in ("scheduled", "available", "ready", "started", "ended"):
        transition = {**office, "appointment_id": visit["appointment_id"], "stage": stage}
        if stage == "ended":
            transition["chart_complete"] = True
        visit = api_ok(registrar, "advance_session", transition)
        if visit["stage"] in ("started", "ended", "wrapped"):
            refused = api_error(verifier, "retire_duplicate", command, status=409, code="uncharged_visit",
                                key="synthetic-visit-held-" + stage)
            assert set(refused) == {"status", "code", "request_id", "work_id"}
            work = work or refused["work_id"]
            assert work and refused["work_id"] == work
            held = api_ok(verifier, "read_review", review)
            assert held["blocker"] == "uncharged_visit" and not held["can_decide"] and not held["comparison"]
            assert "desk_hold" not in json.dumps(held) and visit["appointment_id"] not in json.dumps(held)
    assert visit["stage"] == "wrapped" and visit["ready_for_billing"]
    retry = api_error(registrar, "open_review", draft, status=409, code="uncharged_visit",
                      key="synthetic-visit-retry")
    assert set(retry) == {"status", "code", "request_id", "work_id"} and retry["work_id"] == work
    row, = [item for item in api_ok(registrar, "list_duplicate_work", scope)["items"] if item["work_id"] == work]
    assert row["owner_roster"] == "synthetic-registered-practice-roster" and row["due_at"]
    for patient in (VISIT_DUPLICATE, VISIT_STAYING):
        assert api_ok(registrar, "read_patient", {**scope, "patient_id": patient})["active"]
    assert "desk_hold" not in json.dumps(row) and visit["appointment_id"] not in json.dumps(row)
    run_audit_fixture(manager, "inspect-visit-charges", patient_id=work)
    print("PASS: MariaDB verified patient indexes, visit holds, charge bindings and matched uploads")
    print("PASS: Uncharged Desk visit blocked a pending retirement from start through wrap-up with one owned hold")


def check_duplicate_retirement(registrar, verifier, link_signer, ungranted, manager):
    run_audit_fixture(manager, "seed-duplicate-retirement")
    office = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    scope = {"practice_id": office["practice_id"]}
    action = {"duplicate_patient_id": DUPLICATE_RECORD, "staying_patient_id": STAYING_RECORD,
              "expected_duplicate_revision": "synthetic-retirement-initial",
              "expected_staying_revision": "synthetic-retirement-initial", "effective_on": RETIREMENT_MONDAY}
    draft = {**scope, "kind": "duplicate_retirement", "proposed_action": action}
    api_error(ungranted, "open_review", draft, status=403, code="permission_denied",
              key="synthetic-unauthorized-retirement")
    api_error(registrar, "open_review", draft, status=409, code="different_identity_groups",
              key="synthetic-different-group-retirement")
    link = {**scope, "kind": "same_person_link"}
    proposed = api_ok(registrar, "open_review", {**link, "proposed_action": {
        "party_ids": [DUPLICATE_RECORD + "-party", STAYING_RECORD + "-party"],
        "source_ref": "synthetic-retirement-same-person-evidence",
    }}, key="synthetic-link-retirement-roles")
    linked_review = {**link, "review_id": proposed["review_id"]}
    compared = api_ok(link_signer, "read_review", linked_review)
    assert compared["can_decide"]
    api_ok(link_signer, "decide_review", {
        **linked_review, "review_revision": compared["review_revision"], "comparison": compared["comparison"],
        "decision": "approve", "confirmed_evidence": True,
    })
    api_error(registrar, "open_review", draft, status=409, code="dependency_unavailable",
              key="synthetic-missing-retirement-source")
    run_audit_fixture(manager, "retirement-evidence")
    run_audit_fixture(manager, "expire-duplicate-evidence")
    api_error(registrar, "open_review", draft, status=409, code="dependency_unavailable",
              key="synthetic-expired-retirement-source")
    run_audit_fixture(manager, "renew-duplicate-evidence")
    reverse = {**action, "duplicate_patient_id": STAYING_RECORD, "staying_patient_id": DUPLICATE_RECORD}
    api_error(registrar, "open_review", {**draft, "proposed_action": reverse}, status=409,
              code="ehr_link_requires_staying_record", key="synthetic-reverse-retirement")
    for fixture, code in (
        ("retirement-pending", "pending_ehr_link_requires_withdrawal"),
        ("retirement-conflict", "ehr_identity_conflict"),
        ("retirement-uncharged", "uncharged_visit"),
        ("retirement-unbilled", "unbilled_charge"),
    ):
        run_audit_fixture(manager, fixture)
        refused = api_error(registrar, "open_review", draft, status=409, code=code, key="synthetic-" + fixture)
        if code == "ehr_identity_conflict":
            work = refused["work_id"]
            run_audit_fixture(manager, "age-duplicate-conflict", patient_id=work)
            overdue = api_ok(registrar, "list_duplicate_work", scope)["items"]
            assert any(row["work_id"] == work and row["past_due"] for row in overdue)
            assert not any(row["work_id"] == work for row in api_ok(link_signer, "list_duplicate_work", scope)["items"])
    run_audit_fixture(manager, "retirement-clear")
    run_audit_fixture(manager, "seed-gateway-handoff")
    opened = api_ok(registrar, "open_review", draft, key="synthetic-duplicate-retirement-approved")
    target = {**scope, "kind": "duplicate_retirement", "review_id": opened["review_id"]}
    assert api_ok(registrar, "open_review", draft, key="synthetic-duplicate-retirement-approved")["review_id"] == (
        opened["review_id"]
    )
    assert not api_ok(registrar, "read_review", target)["can_decide"]
    api_error(link_signer, "read_review", target, status=404, code="not_found")
    assert any(row["review_id"] == opened["review_id"] for row in api_ok(verifier, "list_duplicate_reviews", scope)["items"])
    compare = api_ok(verifier, "read_review", target)
    assert compare["can_decide"] and compare["duplicate"]["patient_id"] == DUPLICATE_RECORD
    assert compare["staying"]["patient_id"] == STAYING_RECORD and compare["relationship_work_id"] == (
        opened["relationship_work_id"]
    )
    command = {**scope, **action, "review_id": opened["review_id"], "review_revision": compare["review_revision"],
               "comparison": compare["comparison"], "confirmed_comparison": True}
    api_error(registrar, "retire_duplicate", command, status=409, code="action_held",
              key="synthetic-duplicate-proposer-cannot-retire")
    run_audit_fixture(manager, "revoke-duplicate-signer")
    api_error(verifier, "retire_duplicate", command, status=403, code="permission_denied",
              key="synthetic-duplicate-revoked-grant")
    run_audit_fixture(manager, "restore-duplicate-signer")
    availability = api_ok(registrar, "list_sessions", {**office, "day": "2099-02-01"})
    booking = {**office, "provider_id": RENDERER, "patient_id": DUPLICATE_RECORD, "location_id": availability["locations"][0]["location_id"],
               "day": "2099-02-01", "time": "17:00", "mode": "in-person"}
    appointment = api_ok(registrar, "book_session", booking, key="synthetic-competing-duplicate-booking")
    refused = api_error(verifier, "retire_duplicate", command, status=409, code="future_appointment",
                        key="synthetic-duplicate-busy-at-commit")
    work, = [item for item in api_ok(registrar, "list_duplicate_work", scope)["items"]
             if item["work_id"] == refused["work_id"]]
    assert work["reason_code"] == "future_appointment" and work["owner_roster"] == "synthetic-registered-practice-roster"
    assert work["due_at"] and api_ok(registrar, "read_patient", {**scope, "patient_id": STAYING_RECORD})["active"]
    assert api_ok(registrar, "read_patient", {**scope, "patient_id": DUPLICATE_RECORD})["active"]
    run_audit_fixture(manager, "age-duplicate-booking", patient_id=appointment["appointment_id"])
    fresh = api_ok(verifier, "read_review", target)
    signed = {**command, "comparison": fresh["comparison"]}
    receipt = api_ok(verifier, "retire_duplicate", signed, key="synthetic-duplicate-retired")
    assert receipt["reason_code"] == "duplicate" and not receipt["duplicate_active"]
    assert api_ok(verifier, "retire_duplicate", signed, key="synthetic-duplicate-retired") == receipt
    retired = api_ok(registrar, "read_patient", {**scope, "patient_id": DUPLICATE_RECORD})
    assert not retired["active"] and retired["deactivation_reason"] == "duplicate"
    assert api_ok(registrar, "read_patient", {**scope, "patient_id": STAYING_RECORD})["active"]
    api_error(registrar, "book_session", booking, status=409, code="patient_inactive",
              key="synthetic-duplicate-new-booking-refused")
    run_audit_fixture(manager, "inspect-duplicate-retirement", patient_id=receipt["review_id"])
    print("PASS: Duplicate retirement preserves the linked survivor, historical ownership and anchored signature")
    check_gateway_handoff(verifier, ungranted, manager, scope, receipt["gateway_handoff_id"])
    check_lone_duplicate_signer(registrar, link_signer, verifier, manager, scope)
    return receipt["review_id"]


def surviving_ehr_patient(frappe, practice):
    from open_practice.registry import dependencies, reviews

    (patient,), = frappe.db.get_values(dependencies.EVIDENCE, {
        "practice": practice, "ehr_state": "active", "ehr_target": STAYING_EHR_TARGET,
    }, "patient", for_update=True)
    assert patient == STAYING_RECORD
    link = dependencies.retirement_evidence(practice, patient, reviews.work_now())
    assert link and link.ehr_target == STAYING_EHR_TARGET and link.ehr_state == "active"
    return patient, link


def assess_fixture_charge(session, action):
    status, response = session.request(
        "POST", f"/api/method/{PROBE_MODULE}.charge_fixture", {"action": action}, csrf=session.csrf,
    )
    check_status(f"controlled charge assessment {action}", status, 200)
    return response["message"]


def check_retired_encounter_charge(manager_view, biller, manager, retirement_id):
    run_audit_fixture(manager, "seed-duplicate-encounter-charge")
    scope = {"practice_id": json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))["practice_id"]}
    ordinary = {"status": "normal_finalization", "work_ids": []}
    assert assess_fixture_charge(biller, "surviving-new-visit") == ordinary
    assert assess_fixture_charge(biller, "retired-new-visit") == {"status": "patient_inactive", "work_ids": []}
    correction = assess_fixture_charge(biller, "retired-correction")
    retraction = assess_fixture_charge(biller, "retired-retraction")
    assert correction["status"] == retraction["status"] == "held"
    assert correction["work_ids"] != retraction["work_ids"]
    assert assess_fixture_charge(biller, "ended-link-retraction") == {"status": "pointer_only", "work_ids": []}
    escalated = {item["work_id"]: item for item in api_ok(manager_view, "list_charge_reconciliation", scope)["items"]}
    for work in (*correction["work_ids"], *retraction["work_ids"]):
        assert escalated[work]["escalated"] and escalated[work]["status"] == "held"
        run_audit_fixture(manager, "inspect-duplicate-encounter-reconciliation", patient_id=work)
    assert assess_fixture_charge(biller, "retired-correction") == correction
    assert assess_fixture_charge(biller, "surviving-new-visit") == ordinary
    run_audit_fixture(manager, "inspect-duplicate-retirement", patient_id=retirement_id)
    print("PASS: Wednesday's new visit on the retained EHR link clears the registry after Monday retirement")
    print("PASS: Corrections and retractions of an original duplicate encounter hold for reread and void or rebill")


def check_prior_visit_release(base_url, site, sites_path, password, family):
    """PR-11-L147 and PR-15-L264/L268/L432. Reuse the actual guarantor despite the matching patient."""
    import frappe

    from open_practice.tests.test_billing import SYNTHETIC_ROSTER_CSV

    identity, parent, dependent, other_id = family
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    staff, verifier = HttpSession(base_url, site), HttpSession(base_url, site)
    staff.login(REGISTRAR, password)
    verifier.login(OFFICE_REGISTRAR, password)
    matches = api_ok(staff, "search_candidates", identity)
    assert [item["patient_id"] for item in matches["items"]] == [other_id]
    candidate, = matches["guarantors"]
    independent, = api_ok(verifier, "search_candidates", identity)["guarantors"]
    proof = api_ok(verifier, "verify_guarantor_match", {
        **scope, "candidate_token": independent["candidate_token"],
        "method": "identity_document_and_prior_record", "source_ref": "synthetic-family-identity",
    }, key="synthetic-family-match")
    patient = api_ok(staff, "register_patient", {
        **scope, **identity, "match_check": matches["match_check"], "registration_mode": "reuse_party",
        "candidate_token": candidate["candidate_token"], "administrative_sex": "female",
        "evidence_ref": proof["evidence_ref"],
    }, key="synthetic-family-reuse")
    assert patient["party_id"] == parent and patient["patient_id"] != other_id
    patient_id = patient["patient_id"]
    subscriber = "BILLING-TEST-000002"
    roster = (SYNTHETIC_ROSTER_CSV.replace("BILLING-TEST-000001", subscriber)
              .replace("ROSTERTEST", "FAMILYTEST").replace("1950-01-01", identity["birth_date"]))
    frappe.init(site=site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        config, path, original, roster_path = configure_novitas_fixture(
            frappe, scope["practice_id"], {subscriber: patient_id}, roster_csv=roster,
            renderer_rules=[synthetic_renderer_rule(scope["practice_id"], scope["office_id"])],
        )
        try:
            config["open_practice_novitas_payer_party"] = SCOPE_PAYER
            write_bench_site_config(path, json.dumps({**json.loads(original), **config}).encode())
            wait_for_billing_config()
            with patch.dict(frappe.conf, config):
                frappe.set_user("Administrator")
                settings = frappe.get_single("OpenPractice EDI Settings")
                settings.update({"first_interchange_control": 760_001, "last_interchange_control": None})
                settings.save()
                insert_fixture(frappe, "Registry Retirement Evidence", "synthetic-prior-visit-link",
                               practice=scope["practice_id"], patient=patient_id, source_ref="synthetic-prior-visit",
                               valid_until=datetime(2099, 1, 1), activity_complete=1, ehr_state="active",
                               ehr_target="OC-PATIENT-000002")
                frappe.db.commit()
                frappe.set_user(REGISTRAR)
                _check_cutoff_and_subscriber(frappe, staff, scope, patient_id, other_id, dependent, subscriber)
        finally:
            write_bench_site_config(path, original)
            remove_novitas_fixture(roster_path)
    finally:
        frappe.destroy()
    print("PASS: PR-11-L147 late charge for Monday released after Wednesday death and Thursday release refused")
    print("PASS: Two patient substitutions refused before freeze and original subscriber restored on the same draft")


def _check_cutoff_and_subscriber(frappe, staff, scope, patient, other, dependent, subscriber):
    from open_practice.mock_openchart import _linked_patient
    from open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import download_837p
    from open_practice.registry import audit

    practice = scope["practice_id"]
    subject = {"practice_id": practice, "patient_id": patient}
    monday, wednesday, thursday = "2025-06-02", "2025-06-04", "2025-06-05"
    versions = {}
    for index, role in enumerate((patient, other)):
        selected = {**subject, "patient_id": role}
        revision = api_ok(staff, "read_patient", selected)["revision"]
        versions[role] = api_ok(staff, "change_patient_fact", fact_request(
            selected, revision, "coverage", "2025-05-01", values={
                "payer_party_id": SCOPE_PAYER, "member_id": SYNTHETIC_ROSTER_MBI, "priority": "primary",
                "subscriber": "self", "relationship": "self",
            },
        ), key=f"synthetic-family-coverage-{index}")["fact"]["version_id"]

    def approve(visit, day):
        name = api_ok(staff, "prepare_mock_billing", visit)["billing_case_id"]
        frappe.db.commit()
        case = frappe.get_doc("OpenPractice Billing Case", name)
        assert case.charge_source == "Chart" and case.chart_revision and str(case.service_date) == day
        assert case.subscriber_ref == subscriber
        target = frappe.db.get_value("Registry Retirement Evidence", "synthetic-prior-visit-link", "ehr_target")
        assert _linked_patient(case.chart_encounter_ref).ehr_patient[2] == target
        case.place_of_service = "60"
        case.coverage_verified = 1
        case.save().submit()
        batch = frappe.get_doc(doctype="OpenPractice Claim Batch", billing_cases=[{"billing_case": name}]).insert()
        frappe.db.commit()
        return case, batch

    def child():
        return api_ok(staff, "read_patient", {**dependent, "include_staff_actions": True})

    original = child()
    early = _wrap_flu_visit(staff, scope, patient, monday, "10:15")
    late = _wrap_flu_visit(staff, scope, patient, thursday, "10:15")
    late_case, pending = approve(late, thursday)
    assert not frappe.db.exists("OpenPractice Billing Case", {"source_appointment": early["appointment_id"]})
    frappe.db.commit()
    revision = api_ok(staff, "read_patient", subject)["revision"]
    inactive = api_ok(staff, "deactivate_patient", {
        **subject, "expected_revision": revision, "effective_on": wednesday, "reason_code": "deceased",
    }, key="synthetic-family-death")
    work = set(inactive["review_work_ids"])
    assert not inactive["active"] and len(work) == 2
    api_error(staff, "prepare_mock_billing", late, status=409, code="patient_inactive")
    _assert_release_refused(frappe, late_case, pending, "inactive for the date of service")

    case, batch = approve(early, monday)
    _check_subscriber_substitution(frappe, case, batch, subscriber, practice, other, versions, monday)
    batch.reload().submit()
    frappe.db.commit()
    snapshot = frappe.get_doc("OpenPractice Claim PHI Snapshot", batch.phi_snapshot_ref)
    assert snapshot.submission == batch.name
    assert json.loads(snapshot.coverage_versions) == {case.name: versions[patient]}
    assert case.reload().claim_batch == batch.name
    assert frappe.db.count(case.doctype, {"source_appointment": early["appointment_id"]}) == 1
    download_837p(batch.name)
    wire = frappe.local.response["filecontent"]
    assert hashlib.sha256(wire).hexdigest() == batch.file_sha256 and wire.split(b"~")[0].split(b"*")[15] == b"T"
    assert wire.count(b"CLM*") == 1 and b"CLM*" + case.name.encode() + b"*" in wire
    assert b"DTP*472*D8*20250602~" in wire and b"HI*ABK:Z23" in wire and b"SV1*HC:G0008" in wire
    assert late_case.name.encode() not in wire and b"DTP*472*D8*20250605~" not in wire
    frappe.db.commit()
    current = child()
    for key in ("guarantor", "guarantor_relationship_id", "revision"):
        assert current[key] == original[key]
    reviews = frappe.get_all("Registry Role Review Work", filters={"patient": patient, "state": "open"},
                             fields=["name", "role_kind", "role_ref"])
    assert {item.name for item in reviews} == work
    assert {(item.role_kind, item.role_ref) for item in reviews} == {
        ("guarantor", original["guarantor_relationship_id"]), ("ehr_link", "synthetic-prior-visit-link"),
    }
    download_837p(batch.name)
    assert frappe.local.response["filecontent"] == wire
    audit.verify_practice(practice)
    frappe.db.commit()
    print("PASS: Historical release used the approved subscriber and service date")


def _assert_release_refused(frappe, case, batch, reason):
    from unittest import TestCase

    checks = TestCase()
    denied = (checks.assertRaisesRegex(frappe.ValidationError, reason) if reason
              else checks.assertRaises(frappe.PermissionError))
    with denied:
        frappe.get_doc(batch.doctype, batch.name).submit()
    frappe.db.rollback()
    saved = frappe.get_doc(batch.doctype, batch.name)
    assert saved.docstatus == 0 and not saved.frozen_billing and not saved.phi_snapshot_ref and not saved.file_sha256
    assert not frappe.db.exists("OpenPractice Claim PHI Snapshot", {"submission": batch.name})
    assert not frappe.db.get_value(case.doctype, case.name, "claim_batch")
    assert frappe.db.get_value(case.doctype, case.name, "registry_binding_sha256") == case.registry_binding_sha256


def _check_subscriber_substitution(frappe, case, batch, subscriber, practice, other, versions, day):
    from open_practice.site import load_site_registry_identity, load_site_roster

    def identity():
        return load_site_registry_identity(subscriber, cases=[case.as_dict()], roster=load_site_roster())

    approved = identity()
    assert approved["binding_sha256"] == case.registry_binding_sha256
    substitute = {"practice_id": practice, "subscribers": {subscriber: other}}
    with patch.dict(frappe.conf, {"open_practice_novitas_registry": substitute}):
        changed = identity()
        for field in ("practice_id", "office_id", "legal_name_key", "birth_date", "administrative_sex"):
            assert approved[field] == changed[field]
        assert changed["binding_sha256"] != approved["binding_sha256"]
        assert changed["coverage_versions"][day] == versions[other] != approved["coverage_versions"][day]
        from unittest import TestCase
        from open_practice.billing import prepare_test_batch

        # The permission hook rejects the case before export. Independently check the exporter too.
        with TestCase().assertRaisesRegex(ValueError, "must be approved against the current registry binding"):
            prepare_test_batch({}, [case.as_dict()], control_number=1, now=frappe.utils.now_datetime(),
                               roster=load_site_roster(), registry_identities={subscriber: changed})
        with patch.dict(frappe.flags, in_test=False):
            assert not frappe.get_doc(case.doctype, case.name).has_permission("read")
            for _ in range(2):
                _assert_release_refused(frappe, case, batch, None)
    assert identity() == approved
    print("PASS: Refused subscriber changes left the approved identity intact")


def check_survivor_billing(base_url, site, sites_path, password):
    """PR-15. The ordinary follow-up reaches a frozen claim, never a same-day conflict."""
    import frappe

    from open_practice.tests.test_billing import SYNTHETIC_ROSTER_CSV

    staff = HttpSession(base_url, site)
    staff.login(REGISTRAR, password)
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    frappe.init(site=site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        patient, link = surviving_ehr_patient(frappe, scope["practice_id"])
        config, path, original, roster = configure_novitas_fixture(
            frappe, scope["practice_id"], {"BILLING-TEST-000001": patient},
            roster_csv=SYNTHETIC_ROSTER_CSV.replace("ROSTERTEST", "SURVIVORTEST"),
            renderer_rules=[synthetic_renderer_rule(scope["practice_id"], scope["office_id"])],
        )
        try:
            config["open_practice_novitas_payer_party"] = SCOPE_PAYER
            write_bench_site_config(path, json.dumps({**json.loads(original), **config}).encode())
            wait_for_billing_config()
            with patch.dict(frappe.conf, config):
                frappe.set_user("Administrator")
                settings = frappe.get_single("OpenPractice EDI Settings")
                settings.update({"first_interchange_control": 750_001, "last_interchange_control": None})
                settings.save()
                frappe.db.commit()
                frappe.set_user(REGISTRAR)
                _charge_surviving_visit(frappe, staff, scope, patient, link)
                _verify_billing_holds(frappe, staff, scope, patient)
        finally:
            write_bench_site_config(path, original)
            remove_novitas_fixture(roster)
    finally:
        frappe.destroy()
    print("PASS: Wednesday survivor billed once, historical changes held and same-date preparation, approval and release blocked")


def _charge_surviving_visit(frappe, staff, scope, patient, link):
    from open_practice.mock_openchart import _linked_patient
    from open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import download_837p
    from open_practice.registry import audit
    from open_practice.site import registry_binding_fingerprint

    practice = scope["practice_id"]
    subject = {"practice_id": practice, "patient_id": patient}
    revision = api_ok(staff, "read_patient", subject)["revision"]
    values = {"payer_party_id": SCOPE_PAYER, "member_id": SYNTHETIC_ROSTER_MBI, "priority": "primary",
              "subscriber": "self", "relationship": "self"}
    coverage = api_ok(staff, "change_patient_fact", fact_request(
        subject, revision, "coverage", "2025-05-01", values=values,
    ), key="synthetic-retained-payer")["fact"]
    name = _wrap_flu_case(staff, scope, patient, FOLLOWUP_WEDNESDAY, "09:10")
    frappe.db.commit()
    case = frappe.get_doc("OpenPractice Billing Case", name)
    assert _linked_patient(case.chart_encounter_ref).ehr_patient[2] == link.ehr_target
    assert case.charge_source == "Chart" and case.chart_revision and str(case.service_date) == FOLLOWUP_WEDNESDAY
    case.place_of_service = "60"
    case.coverage_verified = 1
    case.save().submit()
    assert case.registry_binding_sha256 == registry_binding_fingerprint(practice, patient)
    batch = frappe.get_doc(doctype="OpenPractice Claim Batch", billing_cases=[{"billing_case": name}]).insert()
    batch.submit()
    snapshot = frappe.get_doc("OpenPractice Claim PHI Snapshot", batch.phi_snapshot_ref)
    assert snapshot.submission == batch.name and json.loads(snapshot.coverage_versions) == {name: coverage["version_id"]}
    download_837p(batch.name)
    wire = frappe.local.response["filecontent"]
    assert hashlib.sha256(wire).hexdigest() == batch.file_sha256 and wire.split(b"~")[0].split(b"*")[15] == b"T"
    assert wire.count(b"CLM*") == 1 and b"CLM*" + name.encode() + b"*" in wire
    assert b"DTP*472*D8*20250604~" in wire and b"HI*ABK:Z23" in wire and b"SV1*HC:G0008" in wire
    assert surviving_ehr_patient(frappe, practice) == (patient, link)
    assert frappe.db.count("Registry Charge Reconciliation", {
        "practice": practice, "kind": "void_rebill", "state": "held", "patient_a": DUPLICATE_RECORD,
        "patient_b": patient, "escalated_on": ["is", "set"],
    }) == 2
    audit.verify_practice(practice)
    frappe.db.commit()


def _verify_billing_holds(frappe, staff, scope, patient):
    from unittest import TestCase

    from open_practice.registry import audit, dependencies

    practice = scope["practice_id"]
    cases = "OpenPractice Billing Case"
    # Leave a draft and a separately approved case open when history changes.
    names = [_wrap_flu_case(staff, scope, patient, day, "09:10") for day in ("2025-06-05", "2025-06-06")]
    frappe.db.commit()
    for name in names:
        case = frappe.get_doc(cases, name)
        case.place_of_service = "60"
        case.coverage_verified = 1
        case.save()
    case.submit()
    pending = frappe.get_doc(doctype="OpenPractice Claim Batch", billing_cases=[{"billing_case": case.name}]).insert()
    evidence = DUPLICATE_RECORD + "-evidence"
    original = frappe.db.get_value(dependencies.EVIDENCE, evidence, "charge_history_json")
    overlaps = [{"service_on": day, "encounter_ref": "synthetic-other-" + day, "charge_ref": "charge-" + day,
                 "filing_on": "2025-10-01"} for day in ("2025-06-05", "2025-06-06")]
    frappe.db.set_value(dependencies.EVIDENCE, evidence, "charge_history_json", json.dumps(json.loads(original) + overlaps))
    frappe.db.commit()
    for doc in (frappe.get_doc(cases, names[0]), pending):
        with TestCase().assertRaisesRegex(frappe.ValidationError, "requires reconciliation"):
            doc.submit()
        frappe.db.rollback()
    assert frappe.db.get_value(cases, names[0], "docstatus") == 0
    assert not frappe.db.get_value(cases, names[1], "claim_batch")
    assert not frappe.db.exists("OpenPractice Claim PHI Snapshot", {"submission": pending.name})
    frappe.db.set_value(dependencies.EVIDENCE, evidence, "charge_history_json", original)
    frappe.db.commit()

    # Same service date as the original, charged visit. Retrying cannot bypass the hold
    # or duplicate the work, even when the controlled ledger later reports no charge.
    day = "2025-06-01"
    selection = _wrap_flu_visit(staff, scope, patient, day, "09:10")
    for attempt in range(2):
        api_error(staff, "prepare_mock_billing", selection, status=409, code="action_held")
        frappe.db.commit()
        assert not frappe.db.exists(cases, {"source_appointment": selection["appointment_id"]})
        assert frappe.db.count("Registry Charge Reconciliation", {
            "practice": practice, "state": "held", "kind": "same_date", "service_on": day,
            "patient_a": DUPLICATE_RECORD, "patient_b": patient,
        }) == 1
        if not attempt:
            frappe.db.set_value(dependencies.EVIDENCE, evidence, "charge_history_json", "[]")
            frappe.db.commit()
    try:
        # The ledger now reports an empty history. The unresolved work still governs EHR reissues.
        for action, kind, count in (("ledger-reissue", "same_date", 1), ("encounter-reissue", "void_rebill", 2)):
            filters = {"practice": practice, "patient_a": DUPLICATE_RECORD, "patient_b": patient,
                       "state": "held", "kind": kind}
            if kind == "same_date":
                filters["service_on"] = day
            work = frappe.get_all("Registry Charge Reconciliation", filters=filters, pluck="name")
            assert len(work) == count
            assert assess_fixture_charge(staff, action) == {"status": "held", "work_ids": sorted(work)}
    finally:
        frappe.db.set_value(dependencies.EVIDENCE, evidence, "charge_history_json", original)
        frappe.db.commit()
    audit.verify_practice(practice)
    frappe.db.commit()
    print("PASS: Billing holds were verified against the surviving visit")


def check_patient_lifecycle(registrar, biller, ungranted, manager, patient_id):
    run_audit_fixture(manager, "seed-patient-lifecycle", patient_id=patient_id)
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    patient = {"practice_id": scope["practice_id"], "patient_id": patient_id}
    work_scope = {key: scope[key] for key in ("practice_id", "office_id")}
    role = {"practice_id": scope["practice_id"], "role_kind": "guarantor", "party_id": GUARANTOR,
            "relationship_id": GUARANTOR_ASSIGNMENT}
    original = api_ok(registrar, "read_patient", {**patient, "include_history": True, "include_communication": True})
    assert original["party_id"] == GUARANTOR and original["contacts"]["history"]
    assert original["communication_instruction_history"]

    def check_other_roles():
        current = api_ok(registrar, "read_patient", {**patient, "include_history": True, "include_communication": True})
        assert not current["active"] and current["party_id"] == GUARANTOR
        for field in ("contacts", "communication_instruction_history"):
            assert current[field] == original[field]
        child = api_ok(registrar, "read_patient", {**patient, "patient_id": GUARANTOR_CHILD})
        assert child["active"] and child["guarantor"] == {"party_id": GUARANTOR, "relationship": "parent"}
        # The link-review fixture has granted this biller office-scoped patient.read by now.
        assert api_ok(biller, "read_role_party", role) == {
            "party_id": GUARANTOR, "role_kind": "guarantor", "legal_name": GUARANTOR_NAME,
            "relationship_id": GUARANTOR_ASSIGNMENT, "relationship": "parent", "effective_on": "2025-01-01",
        }
        api_error(ungranted, "read_role_party", role, status=403, code="permission_denied")
        api_error(ungranted, "read_patient", patient, status=403, code="permission_denied")

    departure = {**patient, "expected_revision": original["revision"],
                 "effective_on": "2025-02-09", "reason_code": "no_longer_a_patient"}
    left = api_ok(registrar, "deactivate_patient", departure, key="synthetic-guarantor-departure")
    assert api_ok(registrar, "deactivate_patient", departure, key="synthetic-guarantor-departure") == left
    assert not left["review_work_ids"]
    assert all(row["patient_id"] != patient_id
               for row in api_ok(registrar, "list_death_reviews", work_scope)["items"])
    check_other_roles()
    resumed = api_ok(registrar, "reactivate_patient", {
        **patient, "expected_revision": left["revision"], "effective_on": "2025-02-10", "reason_code": "resumed_care",
    }, key="synthetic-guarantor-resume")
    assert resumed["active"] and resumed["patient_id"] == patient_id
    locations = api_ok(registrar, "list_sessions", {**scope, "day": "2025-02-16"})["locations"]
    location = next(row["location_id"] for row in locations if row["kind"] == "clinic")
    booking = {**scope, "provider_id": RENDERER, "patient_id": patient_id, "location_id": location,
               "mode": "in-person", "time": "16:10"}
    future_day = "2025-02-18"
    future_visit = api_ok(registrar, "book_session", {**booking, "day": future_day})
    arrival = {**scope, "appointment_id": future_visit["appointment_id"], "stage": "scheduled"}

    command = {**patient, "expected_revision": resumed["revision"],
               "effective_on": "2025-02-16", "reason_code": "deceased"}
    api_error(ungranted, "deactivate_patient", command, status=403, code="permission_denied",
              key="synthetic-lifecycle-ungranted")
    api_error(registrar, "deactivate_patient", {**command, "reason_code": "duplicate"}, status=400,
              code="invalid_request", key="synthetic-lifecycle-duplicate")
    inactive = api_ok(registrar, "deactivate_patient", command, key="synthetic-lifecycle-deactivate")
    assert inactive["patient_id"] == patient_id and inactive["deactivated_on"] == "2025-02-16"
    assert not inactive["active"] and inactive["deactivation_reason"] == "deceased"
    assert inactive["review_work_ids"]
    check_other_roles()
    items = api_ok(registrar, "list_death_reviews", work_scope)["items"]
    assert {item["work_id"] for item in items if item["patient_id"] == patient_id} == set(inactive["review_work_ids"])
    api_error(ungranted, "list_death_reviews", work_scope, status=403, code="permission_denied")
    assert api_ok(registrar, "deactivate_patient", command, key="synthetic-lifecycle-deactivate") == inactive
    api_error(registrar, "deactivate_patient", {**command, "reason_code": "other"}, status=409,
              code="idempotency_conflict", key="synthetic-lifecycle-deactivate")

    api_error(registrar, "advance_session", arrival, status=409, code="patient_inactive")
    listed = api_ok(registrar, "list_sessions", {**scope, "day": future_day})["sessions"]
    assert future_visit in listed, "Refused arrival changed or removed the booked session."
    for day in ("2025-02-14", "2025-02-16"):
        visit = api_ok(registrar, "book_session", {**booking, "day": day})
        assert visit["patient_id"] == patient_id
    api_error(registrar, "book_session", {**booking, "day": "2025-02-17"}, status=409, code="patient_inactive")
    assert assess_fixture_charge(biller, "lifecycle-prior-service") == {
        "status": "normal_finalization", "work_ids": [],
    }
    assert assess_fixture_charge(biller, "lifecycle-after-cutoff") == {
        "status": "patient_inactive", "work_ids": [],
    }

    restoration = {**patient, "expected_revision": inactive["revision"], "effective_on": "2025-02-18"}
    restored = api_ok(registrar, "reactivate_patient", restoration, key="synthetic-lifecycle-reactivate")
    assert restored["active"] and restored["patient_id"] == patient_id and restored["revision"] != inactive["revision"]
    assert api_ok(registrar, "reactivate_patient", restoration, key="synthetic-lifecycle-reactivate") == restored
    assert api_ok(registrar, "book_session", {**booking, "day": future_day}) == future_visit
    available = api_ok(registrar, "advance_session", arrival)
    assert available["appointment_id"] == future_visit["appointment_id"]
    assert available["stage"] == "available" and not available["ready_for_billing"]
    api_error(registrar, "book_session", {**booking, "day": "2025-02-17"}, status=409, code="patient_inactive")
    assert assess_fixture_charge(biller, "lifecycle-after-cutoff")["status"] == "patient_inactive"
    history = api_ok(registrar, "read_patient", {**patient, "include_history": True})["lifecycle_history"]
    assert [(row["operation"], row["effective_on"], row["reason_code"]) for row in history] == [
        ("deactivate_patient", "2025-02-09", "no_longer_a_patient"),
        ("reactivate_patient", "2025-02-10", "resumed_care"),
        ("deactivate_patient", "2025-02-16", "deceased"), ("reactivate_patient", "2025-02-18", None),
    ]
    assert [history[i]["prior_cutoff"] for i in (1, 3)] == ["2025-02-09", "2025-02-16"]
    child = api_ok(registrar, "read_patient", {**patient, "patient_id": GUARANTOR_CHILD})
    assert child["guarantor"] == {"party_id": GUARANTOR, "relationship": "parent"}
    run_audit_fixture(manager, "inspect-patient-lifecycle", patient_id=patient_id)
    print("PASS: Deactivation refuses arrival without removing the booking; reactivation restores the same session")
    print("PASS: Dated lifecycle preserves activity, ledger evidence and distinct roles with anchored attribution")
    print("PASS: Guarantor departure and death preserve the dependent account and contacts with separate role work")


def check_own_patient_lifecycle(staff, verifier, accountant, manager):
    run_audit_fixture(manager, "seed-lifecycle-review")
    run_audit_fixture(manager, "enable-authority-accountant")
    run_audit_fixture(manager, "remove-accountant-staff-role")
    practice = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))["practice_id"]
    scope = {"practice_id": practice, "patient_id": AUTHORITY_PATIENT}
    original = api_ok(staff, "read_patient", scope)
    command = {**scope, "expected_revision": original["revision"], "effective_on": "2025-02-16",
               "reason_code": "no_longer_a_patient"}
    api_error(staff, "deactivate_patient", command, status=409, code="action_held",
              key="synthetic-lifecycle-own-direct")

    def open_case(operation, action, key):
        opened = api_ok(staff, "open_review", {
            "practice_id": practice, "kind": "patient_lifecycle",
            "proposed_action": {"operation": operation, **{k: v for k, v in action.items() if k != "practice_id"}},
        }, key=key)
        target = {"practice_id": practice, "kind": "patient_lifecycle", "review_id": opened["review_id"]}
        return opened, target, {**target, "review_revision": opened["review_revision"], "decision": "approve"}

    opened, target, decision = open_case("deactivate_patient", command, "synthetic-lifecycle-own-deactivation")
    assert opened["route"] == "independent"
    assert not api_ok(staff, "read_review", target)["can_decide"]
    assert api_ok(verifier, "read_review", target)["can_decide"]
    api_error(staff, "decide_review", decision, status=409, code="action_held")
    api_error(verifier, "deactivate_patient", {
        **command, "effective_on": "2025-02-17", "review_id": opened["review_id"],
        "review_revision": opened["review_revision"],
    }, status=409, code="stale_revision")
    inactive = api_ok(verifier, "decide_review", decision)
    assert inactive["status"] == "approved" and not inactive["active"]
    assert api_ok(verifier, "decide_review", decision) == inactive

    restoration = {**scope, "expected_revision": inactive["revision"], "effective_on": "2025-02-18"}
    run_audit_fixture(manager, "disable-lifecycle-peer")
    notices = {"practice_id": practice, "office_id": AUTHORITY_OFFICE}
    initial_notices = {row["notice_id"] for row in api_ok(accountant, "list_review_notices", notices)["items"]}
    opened, target, decision = open_case("reactivate_patient", restoration, "synthetic-lifecycle-own-restoration")
    assert opened["route"] == "one_person"
    restored = api_ok(staff, "decide_review", decision)
    assert restored["status"] == "approved" and restored["active"]
    assert api_ok(staff, "decide_review", decision) == restored
    notice, = [row for row in api_ok(accountant, "list_review_notices", notices)["items"]
               if row["notice_id"] not in initial_notices]
    assert notice["status"] == "open" and "patient_id" not in notice and "proposed_action" not in notice
    ack = api_ok(accountant, "acknowledge_review_notice", {**notices, "notice_id": notice["notice_id"]})
    assert ack["status"] == "acknowledged"
    assert api_ok(staff, "read_patient", scope)["coverages"] == original["coverages"]
    run_audit_fixture(manager, "enable-lifecycle-peer")
    print("PASS: Own-record lifecycle requires a matched independent decision or accountable one-person alternative")


def check_link_boundary_effects(registrar, link_signer, split_signer, manager):
    run_audit_fixture(manager, "seed-boundary-effects")
    run_audit_fixture(manager, "boundary-ehr-evidence")
    scope = {"practice_id": json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))["practice_id"]}
    patient = {**scope, "patient_id": BOUNDARY_LEFT}
    original = api_ok(registrar, "read_patient", patient)
    restricted = api_ok(registrar, "change_patient_fact", fact_request(
        patient, original["revision"], "communication_instruction", "2025-01-01",
        values={"restrictions": ["no_email"], "source_ref": "synthetic-boundary-restriction",
                "alternate_channels": {"email": {"address": "synthetic-foreign-alternate@registry.test"}}},
    ), key="synthetic-boundary-instruction")

    def decide_link(kind, action, key):
        proposal = api_ok(registrar, "open_review", {
            **scope, "kind": kind, "proposed_action": action,
        }, key=key)
        target = {**scope, "kind": kind, "review_id": proposal["review_id"]}
        review = api_ok(link_signer, "read_review", target)
        command = {
            **target, "review_revision": review["review_revision"], "comparison": review["comparison"],
            "decision": "approve", "confirmed_evidence": True,
        }
        result = api_ok(link_signer, "decide_review", command)
        assert api_ok(link_signer, "decide_review", command) == result
        return result

    previous = {item["work_id"] for item in api_ok(link_signer, "list_duplicate_work", scope)["items"]}
    linked = decide_link("same_person_link", {
        "party_ids": [BOUNDARY_LEFT + "-party", BOUNDARY_RIGHT + "-party"],
        "source_ref": "synthetic-boundary-link-evidence",
    }, "synthetic-boundary-link")
    assert linked["status"] == "approved"
    existing, = [item for item in api_ok(link_signer, "list_charge_reconciliation", scope)["items"]
                 if item["kind"] == "same_date"]
    assert existing["status"] == "held" and existing["filing_on"] == "2025-10-01" and not existing["escalated"]
    incoming = assess_fixture_charge(link_signer, "new-reference")
    assert incoming["status"] == "held" and incoming["work_ids"] != [existing["work_id"]]
    assert assess_fixture_charge(link_signer, "new-reference") == incoming
    assert assess_fixture_charge(link_signer, "different-date") == {"status": "normal_finalization", "work_ids": []}
    escalated = {item["work_id"]: item for item in api_ok(registrar, "list_charge_reconciliation", scope)["items"]}
    for charge in (existing["work_id"], *incoming["work_ids"]):
        assert escalated[charge]["escalated"] and escalated[charge]["status"] == "held"
    work, = [item for item in api_ok(link_signer, "list_duplicate_work", scope)["items"]
             if item["work_id"] not in previous and item["kind"] == "ehr_identity_conflict"]
    assert work["owner_roster"] == GUARANTOR_READER_BINDING and not work["past_due"]
    assert BOUNDARY_LEFT not in json.dumps(work) and BOUNDARY_RIGHT not in json.dumps(work)
    run_audit_fixture(manager, "age-duplicate-conflict", patient_id=work["work_id"])
    assert any(item["work_id"] == work["work_id"] and item["past_due"]
               for item in api_ok(registrar, "list_duplicate_work", scope)["items"])
    run_audit_fixture(manager, "inspect-boundary-linked", patient_id=linked["edge_id"])
    staying = api_ok(registrar, "read_patient", {**scope, "patient_id": BOUNDARY_RIGHT})
    assert api_error(registrar, "open_review", {
        **scope, "kind": "duplicate_retirement", "proposed_action": {
            "duplicate_patient_id": BOUNDARY_LEFT, "staying_patient_id": BOUNDARY_RIGHT,
            "expected_duplicate_revision": restricted["revision"],
            "expected_staying_revision": staying["revision"], "effective_on": "2025-06-03",
        },
    }, status=409, code="ehr_identity_conflict", key="synthetic-boundary-duplicate-block")["work_id"] == work["work_id"]
    raw = f"/api/resource/{quote('Registry Boundary Intent', safe='')}"
    for session in (registrar, link_signer):
        check_status("raw refresh intent read", session.request("GET", raw)[0], (403, 404))

    ended = decide_link("same_person_end", {
        "edge_id": linked["edge_id"], "expected_revision": linked["edge_revision"], "reason_code": "mistaken",
        "source_ref": "synthetic-boundary-end-evidence",
    }, "synthetic-boundary-end")
    run_audit_fixture(manager, "inspect-boundary-ended", patient_id=linked["edge_id"])
    assert assess_fixture_charge(link_signer, "new-reference") == incoming
    # A first arrival after the split must be protected even with no pre-existing fact hold.
    late = assess_fixture_charge(link_signer, "post-split")
    assert late["status"] == "held" and len(late["work_ids"]) == 1
    assert late["work_ids"][0] not in {existing["work_id"], *incoming["work_ids"]}
    assert assess_fixture_charge(link_signer, "post-split") == late
    target = {**scope, "kind": "split_scope", "review_id": ended["split_review_id"]}
    pair, = api_ok(split_signer, "read_review", target)["pairs"]
    target["pair_id"] = pair["pair_id"]
    details = api_ok(split_signer, "read_review", target)
    affected = details["affected_work"]
    assert set(affected["charge_work"]) == {existing["work_id"], *incoming["work_ids"], *late["work_ids"]}
    command = {
        **target, "review_revision": details["review_revision"], "comparison": details["comparison"],
        "decision": "release", "reason_code": "verified_distinct", "confirmed_distinct": True,
        "evidence_ref": "synthetic-boundary-distinct",
        "dispositions": {"contact_work": affected["contact_work"], "role_work": affected["role_work"],
                         "charge_work": affected["charge_work"],
                         "restriction_policy": "apply_remaining", "contact_policy": "keep_for_recheck",
                         "role_policy": "recheck_registration", "charge_policy": "return_for_finalization"},
    }
    api_error(split_signer, "decide_review", {**command, "dispositions": {
        **command["dispositions"], "charge_work": [],
    }}, status=409, code="incomplete_disposition")
    # A new hold changes the scope. The old comparison cannot authorize it,
    # and seeing a complete ledger again is not itself a release decision.
    run_audit_fixture(manager, "expire-boundary-history")
    missing = assess_fixture_charge(link_signer, "different-date")
    assert missing["status"] == "held" and len(missing["work_ids"]) == 1
    assert assess_fixture_charge(link_signer, "different-date") == missing
    expected = {*affected["charge_work"], *missing["work_ids"]}
    for action, status in ((None, "unavailable"), ("restore-boundary-history", "ready")):
        if action:
            run_audit_fixture(manager, action)
        api_error(split_signer, "decide_review", command, status=409, code="stale_revision")
        current = api_ok(split_signer, "read_review", target)
        assert current["charge_history_status"] == status
        assert set(current["affected_work"]["charge_work"]) == expected
        command.update(comparison=current["comparison"], review_revision=current["review_revision"])
        command["dispositions"].update(current["affected_work"])
        if status == "unavailable":
            api_error(split_signer, "decide_review", command, status=409, code="action_held")
    released = api_ok(split_signer, "decide_review", command)
    assert assess_fixture_charge(link_signer, "different-date") == {"status": "normal_finalization", "work_ids": []}
    assert released["charge_state"] == "released" and api_ok(split_signer, "decide_review", command) == released
    assert assess_fixture_charge(link_signer, "new-reference") == {"status": "normal_finalization", "work_ids": []}
    assert assess_fixture_charge(link_signer, "post-split") == {"status": "normal_finalization", "work_ids": []}
    run_audit_fixture(manager, "inspect-boundary-released", patient_id=linked["edge_id"])
    print("PASS: Signed identity changes queue restricted refreshes and EHR conflict work without moving records")
    print("PASS: Local outbox intent commitments follow their source events in the verified audit journal")
    print("PASS: Same-date charges hold through split and filing escalation until scoped signed disposition")
    print("PASS: Missing charge history stays visible and held until restored and independently rechecked")


def check_gateway_handoff(reviewer, ungranted, manager, scope, handoff_id):
    query = {**scope, "handoff_id": handoff_id}
    safety = {"urgent_escalation", "billing_contact", "own_records_access"}
    clinical = {"clinical_messaging_nonurgent", "medical_ai_consult"}
    read = lambda: api_ok(reviewer, "read_gateway_handoff", query)
    api_error(ungranted, "read_gateway_handoff", query, status=403, code="permission_denied")
    view = read()
    assert not view["can_decide"] and view["action"] == "awaiting_verification"
    assert set(view["prior_access"]["granted"]) == safety | clinical
    assert view["prior_access"]["withheld"] == {"scheduling_new_nonurgent": "registry_inactive"}
    assert view["restriction_codes"] == ["alternate_channel_only"]
    assert "synthetic-account" not in json.dumps(view) and "synthetic-gateway-alternate" not in json.dumps(view)
    run_audit_fixture(manager, "gateway-notice-failed")
    assert set(read()["prior_access"]["granted"]) == safety | clinical
    run_audit_fixture(manager, "gateway-notice-delivered")
    assert set(read()["prior_access"]["granted"]) == safety
    run_audit_fixture(manager, "gateway-continuity")
    assert set(read()["prior_access"]["granted"]) == safety | clinical

    run_audit_fixture(manager, "gateway-verified")
    view = read()
    assert view["can_decide"] and view["action"] == "request_replacement"
    assert view["verification_ref"] == "synthetic-gateway-evidence"
    command = {**query, "decision": "request_replacement", "proof": view["proof"], "confirmed_comparison": True}
    api_error(reviewer, "decide_gateway_handoff", {**command, "confirmed_comparison": False},
              status=400, code="invalid_request")
    request = api_ok(reviewer, "decide_gateway_handoff", command)
    assert api_ok(reviewer, "decide_gateway_handoff", command) == request
    assert read()["action"] == "awaiting_replacement"
    api_error(reviewer, "decide_gateway_handoff", {**command, "decision": "revoke_prior"},
              status=409, code="action_held")
    run_audit_fixture(manager, "gateway-result-other-request", patient_id=handoff_id)
    assert read()["action"] == "awaiting_replacement"
    run_audit_fixture(manager, "gateway-result-confirmed", patient_id=handoff_id)
    view = read()
    assert view["can_decide"] and view["action"] == "revoke_prior"
    revoke = {**command, "decision": "revoke_prior", "proof": view["proof"]}
    result = api_ok(reviewer, "decide_gateway_handoff", revoke)
    assert api_ok(reviewer, "decide_gateway_handoff", revoke) == result
    assert read()["action"] == "awaiting_revocation" and set(read()["prior_access"]["granted"]) == safety | clinical
    run_audit_fixture(manager, "gateway-prior-revoked")
    ended = read()
    assert ended["action"] == "link_revoked" and ended["prior_access"] is None and not ended["can_decide"]
    run_audit_fixture(manager, "inspect-gateway-intents", patient_id=handoff_id)
    print("PASS: Gateway replacement uses named verification, correlated readback and prior-link revocation with grace protection")


def check_lone_duplicate_signer(registrar, link_signer, gateway_reviewer, manager, scope):
    run_audit_fixture(manager, "seed-solo-retirement")
    link = {**scope, "kind": "same_person_link"}
    proposed = api_ok(registrar, "open_review", {**link, "proposed_action": {
        "party_ids": [SOLO_RETIREMENT_RECORD + "-party", SOLO_STAYING_RECORD + "-party"],
        "source_ref": "synthetic-solo-duplicate-link-evidence",
    }}, key="synthetic-solo-retirement-link")
    target = {**link, "review_id": proposed["review_id"]}
    compared = api_ok(link_signer, "read_review", target)
    api_ok(link_signer, "decide_review", {
        **target, "review_revision": compared["review_revision"], "comparison": compared["comparison"],
        "decision": "approve", "confirmed_evidence": True,
    })
    run_audit_fixture(manager, "solo-retirement-evidence")
    run_audit_fixture(manager, "seed-existing-gateway-replacement")
    run_audit_fixture(manager, "solo-retirement-authority")
    try:
        action = {"duplicate_patient_id": SOLO_RETIREMENT_RECORD, "staying_patient_id": SOLO_STAYING_RECORD,
                  "expected_duplicate_revision": "synthetic-retirement-initial",
                  "expected_staying_revision": "synthetic-retirement-initial", "effective_on": "2025-06-01"}
        draft = {**scope, "kind": "duplicate_retirement", "proposed_action": action}
        reviewed = api_ok(link_signer, "open_review", draft, key="synthetic-solo-duplicate")
        assert reviewed["route"] == "awaiting_accountant"
        query = {**scope, "kind": "duplicate_retirement", "review_id": reviewed["review_id"]}
        waiting = api_ok(link_signer, "read_review", query)
        assert not waiting["can_decide"] and waiting["comparison"] is None
        run_audit_fixture(manager, "grant-retirement-accountant")
        compare = api_ok(link_signer, "read_review", query)
        assert compare["can_decide"] and compare["route"] == "one_person"
        receipt = api_ok(link_signer, "retire_duplicate", {
            **scope, **action, "review_id": reviewed["review_id"], "review_revision": compare["review_revision"],
            "comparison": compare["comparison"], "confirmed_comparison": True,
        }, key="synthetic-sole-retirement-signature")
        accountant = HttpSession(manager.base_url, manager.site)
        accountant.login(RETIREMENT_ACCOUNTANT_USER, read_password())
        notice, = api_ok(accountant, "list_review_notices", scope)["items"]
        assert "duplicate" not in notice and "staying" not in notice
        acknowledged = api_ok(accountant, "acknowledge_review_notice", {**scope, "notice_id": notice["notice_id"]})
        assert acknowledged["status"] == "acknowledged"
        run_audit_fixture(manager, "inspect-solo-retirement", patient_id=receipt["review_id"])
    finally:
        run_audit_fixture(manager, "restore-retirement-authority")
    print("PASS: Sole qualified link signer waits for an outside accountant and records the acknowledged alternative")
    query = {**scope, "handoff_id": receipt["gateway_handoff_id"]}
    view = api_ok(gateway_reviewer, "read_gateway_handoff", query)
    assert view["action"] == "revoke_prior" and view["can_decide"]
    api_ok(gateway_reviewer, "decide_gateway_handoff", {
        **query, "decision": "revoke_prior", "proof": view["proof"], "confirmed_comparison": True,
    })
    run_audit_fixture(manager, "inspect-existing-gateway-intents", patient_id=receipt["gateway_handoff_id"])
    print("PASS: An existing gateway replacement needs only the named prior-link revocation intent")



def check_linked_role_guard(registrar, verifier, ungranted, limited, subject, manager):
    run_audit_fixture(manager, "seed-linked-role-parties")
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    identity = {"practice_id": scope["practice_id"], "legal_name": LINKED_NAME, "birth_date": SYNTHETIC_DOB}
    candidates = api_ok(registrar, "search_candidates", identity)
    candidate, = candidates["guarantors"]
    selection_payload = {**identity, "include_identity_selection": True}
    selected, = api_ok(registrar, "search_candidates", selection_payload)["guarantors"]
    assert selected["identity_selection"] and selected["identity_selection_key"]
    assert "party_id" not in selected
    restricted, = api_ok(verifier, "search_candidates", selection_payload)["guarantors"]
    assert "identity_selection" not in restricted
    api_error(verifier, "open_review", {
        "practice_id": scope["practice_id"], "kind": "same_person_link", "proposed_action": {
            "selections": [selected["identity_selection"]] * 2, "source_ref": "synthetic-other-session",
        },
    }, status=409, code="refresh_search", key="synthetic-copied-selection")
    for_verifier, = api_ok(verifier, "search_candidates", identity)["guarantors"]
    evidence = api_ok(verifier, "verify_guarantor_match", {
        **scope, "candidate_token": for_verifier["candidate_token"],
        "method": "identity_document_and_prior_record", "source_ref": "synthetic-linked-role-verification",
    }, key="synthetic-linked-role-verification")
    request = {**scope, **identity, "match_check": candidates["match_check"], "registration_mode": "reuse_party",
               "candidate_token": candidate["candidate_token"], "administrative_sex": "unknown",
               "evidence_ref": evidence["evidence_ref"]}
    base = {"kind": "same_person_link", "practice_id": scope["practice_id"]}

    def propose(parties, suffix):
        return api_ok(registrar, "open_review", {
            **base, "proposed_action": {"party_ids": parties, "source_ref": "synthetic-link-evidence-" + suffix},
        }, key="synthetic-link-proposal-" + suffix)

    def read(proposal, reader):
        return api_ok(reader, "read_review", {**base, "review_id": proposal["review_id"]})

    def decision(proposal, compared):
        return {**base, "review_id": proposal["review_id"], "review_revision": proposal["review_revision"],
                "decision": "approve", "comparison": compared["comparison"], "confirmed_evidence": True}

    middle = LINKED_GUARANTOR + "-middle"
    comparison_parties = [middle, AUTHORITY_PARTY]
    stale = propose(comparison_parties, "stale")
    for assigned in (registrar, verifier):
        queue = api_ok(assigned, "list_identity_reviews", {"practice_id": scope["practice_id"]})["items"]
        queued = next(item for item in queue if item["review_id"] == stale["review_id"])
        assert queued["kind"] == "same_person_link" and "parties" not in queued and "source_ref" not in queued
    assert not api_ok(limited, "list_identity_reviews", {"practice_id": scope["practice_id"]})["items"]
    api_error(ungranted, "list_identity_reviews", {"practice_id": scope["practice_id"]},
              status=403, code="permission_denied")
    compared = read(stale, verifier)
    assert {side["party_id"] for side in compared["parties"]} == set(comparison_parties)
    assert all(set(side) == {"party_id", "legal_name", "birth_date", "role_kinds"} for side in compared["parties"])
    assert compared["source_ref"] == "synthetic-link-evidence-stale" and compared["can_decide"]
    assert not read(stale, registrar)["can_decide"]
    api_error(ungranted, "read_review", {**base, "review_id": stale["review_id"]},
              status=403, code="permission_denied")
    for staff in (limited, subject):
        api_error(staff, "read_review", {**base, "review_id": stale["review_id"]},
                  status=404, code="not_found")
    api_error(registrar, "decide_review", decision(stale, compared), status=409, code="action_held")
    run_audit_fixture(manager, "revise-link-comparison-party")
    api_error(verifier, "decide_review", decision(stale, compared), status=409, code="stale_revision")
    assert read(stale, verifier)["stale_proposal"]

    for index, parties in enumerate((comparison_parties, [LINKED_GUARANTOR, middle])):
        proposal = propose(parties, str(index))
        assert propose(parties, str(index)) == proposal
        approver = verifier if index == 0 else limited
        compared = read(proposal, approver)
        assert {side["party_id"] for side in compared["parties"]} == set(parties)
        if index == 1:
            assert AUTHORITY_PARTY not in json.dumps(compared) and AUTHORITY_PATIENT not in json.dumps(compared)
        command = decision(proposal, compared)
        api_error(approver, "decide_review", {**command, "confirmed_evidence": False},
                  status=400, code="invalid_request")
        approved = api_ok(approver, "decide_review", command)
        assert approved["status"] == "approved" and approved["edge_id"]
        assert api_ok(approver, "decide_review", command) == approved
    run_audit_fixture(manager, "seed-linked-role-edges")
    first = api_error(registrar, "register_patient", request, status=409, code="linked_patient_role",
                      key="synthetic-linked-role-registration")
    retry = api_error(registrar, "register_patient", request, status=409, code="linked_patient_role",
                      key="synthetic-linked-role-registration-retry")
    assert set(first) == {"status", "code", "request_id", "work_id"}
    assert retry["work_id"] == first["work_id"]
    assert AUTHORITY_PARTY not in json.dumps(first) and AUTHORITY_PATIENT not in json.dumps(first)
    run_audit_fixture(manager, "inspect-linked-role-guard", patient_id=first["work_id"])
    print("PASS: Transitive same-person role guard preserves existing records and creates one audited hold")


def check_linked_safeguards(registrar, reviewer, limited, manager, password):
    run_audit_fixture(manager, "seed-linked-safeguards-roster")
    staff = HttpSession(registrar.base_url, registrar.site)
    staff.login(RACE_REGISTRAR, password)
    linked_subject = HttpSession(registrar.base_url, registrar.site)
    linked_subject.login(SAFE_SUBJECT_USER, password)
    scope = {"practice_id": json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))["practice_id"]}
    patient = {**scope, "patient_id": SAFE_PATIENT}
    child = {**scope, "patient_id": SAFE_CHILD}
    link = {**scope, "kind": "same_person_link"}
    edges = {}
    for other in (SAFE_STAFF_PARTY, SAFE_GUARANTOR):
        proposal = api_ok(registrar, "open_review", {
            **link, "proposed_action": {"party_ids": [SAFE_PATIENT_PARTY, other],
                                        "source_ref": "synthetic-safeguards-evidence-" + other},
        }, key="synthetic-safeguards-link-" + other)
        review = {**link, "review_id": proposal["review_id"]}
        compared = api_ok(reviewer, "read_review", review)
        edges[other] = api_ok(reviewer, "decide_review", {
            **review, "review_revision": proposal["review_revision"], "decision": "approve",
            "comparison": compared["comparison"], "confirmed_evidence": True,
        })
        assert edges[other]["status"] == "approved"
    home = {"use": "home", "lines": ["72 Synthetic Linked Road"], "city": "Denver", "region": "CO",
            "country": "US", "postal_code": "80202", "preferred": True}
    initial = api_ok(registrar, "read_patient", patient)
    contact = api_ok(registrar, "change_patient_fact", fact_request(
        patient, initial["revision"], "postal_address", "2025-01-01", values=home,
    ), key="synthetic-linked-home")
    post = {**patient, "role": "patient", "channel": "postal_mail", "contact_ref": "synthetic-linked-mail"}
    email = {**child, "role": "guarantor", "channel": "email", "contact_ref": "synthetic-linked-guarantor-email"}
    assert api_ok(registrar, "resolve_contact_delivery", post)["destination"] == home
    assert api_ok(registrar, "resolve_contact_delivery", email)["destination"]["address"] == (
        "synthetic.linked-guarantor@registry.test"
    )
    run_audit_fixture(manager, "seed-linked-roster-policy")
    mail_hold = api_ok(registrar, "resolve_contact_delivery", post)
    email_hold = api_ok(registrar, "resolve_contact_delivery", email)
    assert mail_hold == api_ok(registrar, "resolve_contact_delivery", post)
    assert all(result["status"] == "held" and set(result) == {"status", "work_id"} for result in (mail_hold, email_hold))
    assert api_ok(registrar, "read_patient", {**patient, "include_communication": True})[
        "communication_instructions"
    ] == []
    review_contact = {**patient, "work_id": mail_hold["work_id"], "channel": "postal_mail"}
    api_error(registrar, "review_contact_hold", review_contact, status=409, code="action_held")
    own_alternate = {**home, "use": "mailing", "lines": ["Synthetic PO Box 452"]}
    local = api_ok(registrar, "change_patient_fact", fact_request(
        patient, contact["revision"], "communication_instruction", "2025-01-01",
        values={"restrictions": ["no_home_mail"], "source_ref": "synthetic-local-direction",
                "alternate_channels": {"postal_address": own_alternate}},
    ), key="synthetic-linked-recipient-alternate")
    assert api_ok(registrar, "review_contact_hold", review_contact)["status"] == "reviewed"
    assert api_ok(registrar, "resolve_contact_delivery", post)["destination"] == own_alternate

    coverage = fact_request(patient, local["revision"], "coverage", "2025-01-01", values={
        "payer_party_id": SCOPE_PAYER, "member_id": "SYNTHETIC-LINKED-OWN", "priority": "tertiary",
        "subscriber": "self", "relationship": "self",
    })
    actions = api_ok(staff, "read_patient", {**patient, "include_staff_actions": True})["staff_actions"]
    assert "coverage_review_request" in actions and "coverage_update" not in actions
    api_error(staff, "change_patient_fact", coverage, status=409, code="action_held", key="synthetic-linked-direct-coverage")
    proposal = api_ok(staff, "open_review", {
        **scope, "kind": "own_record", "reason_code": "request_coverage_change",
        "proposed_action": {key: value for key, value in coverage.items() if key != "practice_id"},
    }, key="synthetic-linked-coverage-review")
    assert proposal["route"] == "independent" and proposal["owner_roster"] == "synthetic-registered-practice-reader"
    queue = api_ok(reviewer, "list_coverage_reviews", {**scope, "office_id": SAFE_OFFICE})["items"]
    assert any(row["review_id"] == proposal["review_id"] and row["can_decide"] for row in queue)
    decision = {**scope, "review_id": proposal["review_id"], "review_revision": proposal["review_revision"],
                "decision": "approve"}
    api_error(staff, "decide_review", decision, status=409, code="action_held")
    api_error(linked_subject, "decide_review", decision, status=404, code="not_found")
    assert api_ok(reviewer, "decide_review", decision)["status"] == "approved"
    assert any(fact["values"]["member_id"] == "SYNTHETIC-LINKED-OWN"
               for fact in api_ok(staff, "read_patient", patient)["coverages"])

    dependent = api_ok(staff, "read_patient", {**child, "include_staff_actions": True})
    assert dependent["guarantor"]["party_id"] == SAFE_GUARANTOR and "guarantor_update" not in dependent["staff_actions"]
    api_error(staff, "change_patient_fact", fact_request(
        child, dependent["revision"], "guarantor_assignment", "2025-04-01", action="revise",
        fact_id=SAFE_GUARANTOR + "-assignment", values={"relationship": "self"},
    ), status=409, code="action_held", key="synthetic-linked-direct-guarantor")

    owner = api_ok(registrar, "change_owner_link", {
        **scope, "action": "record", "owner_party_id": SAFE_GUARANTOR, "effective_on": "2025-01-01",
        "source_ref": "synthetic-linked-owner-record",
    }, key="synthetic-linked-owner-record")
    owner_change = {**scope, "action": "change", "owner_link_id": owner["owner_link_id"],
                    "expected_revision": owner["revision"], "effective_on": "2025-02-01",
                    "source_ref": "synthetic-linked-owner-date"}
    own_link = next(row for row in api_ok(staff, "list_owner_links", scope)["items"]
                    if row["owner_link_id"] == owner["owner_link_id"])
    assert own_link["requires_own_review"]
    api_error(staff, "change_owner_link", owner_change, status=409, code="action_held",
              key="synthetic-direct-linked-owner-date")
    review = api_ok(staff, "open_owner_link_review", owner_change, key="synthetic-linked-owner-review")
    owner_decision = {**scope, "review_id": review["review_id"], "review_revision": review["review_revision"],
                      "decision": "approve"}
    api_error(staff, "decide_owner_link_review", owner_decision, status=409, code="action_held")
    assert api_ok(registrar, "decide_owner_link_review", owner_decision)["status"] == "approved"
    run_audit_fixture(manager, "inspect-linked-safeguards")
    print("PASS: Signed groups carry contact restrictions and govern linked coverage, guarantor and owner actions")
    check_safe_link_ending(registrar, staff, reviewer, limited, manager, scope, edges)
    run_audit_fixture(manager, "finish-linked-safeguards")


def check_safe_link_ending(registrar, staff, reviewer, limited, manager, scope, edges):
    link = {**scope, "kind": "same_person_link"}
    third = api_ok(registrar, "open_review", {**link, "proposed_action": {
        "party_ids": [SAFE_GUARANTOR, SAFE_STAFF_PARTY], "source_ref": "synthetic-redundant-edge-review",
    }}, key="synthetic-redundant-edge")
    target = {**link, "review_id": third["review_id"]}
    comparison = api_ok(limited, "read_review", target)["comparison"]
    api_ok(limited, "decide_review", {
        **target, "review_revision": third["review_revision"], "decision": "approve",
        "comparison": comparison, "confirmed_evidence": True,
    })
    run_audit_fixture(manager, "grant-linked-staff-unlink-review")
    end = {**scope, "kind": "same_person_end"}

    def end_edge(other):
        original = edges[other]
        proposal = api_ok(staff, "open_review", {**end, "proposed_action": {
            "edge_id": original["edge_id"], "expected_revision": original["edge_revision"],
            "reason_code": "mistaken", "source_ref": "synthetic-end-link-evidence",
        }}, key="synthetic-end-" + other)
        target = {**end, "review_id": proposal["review_id"]}
        compared = api_ok(reviewer, "read_review", target)
        assert compared["can_decide"] and compared["edge_id"] == original["edge_id"]
        assert not api_ok(staff, "read_review", target)["can_decide"]
        command = {**target, "review_revision": proposal["review_revision"], "decision": "approve",
                   "comparison": compared["comparison"], "confirmed_evidence": True}
        api_error(staff, "decide_review", command, status=409, code="action_held")
        result = api_ok(reviewer, "decide_review", command)
        assert result == api_ok(reviewer, "decide_review", command)
        assert result["status"] == "approved" and result["edge_id"] == original["edge_id"]
        return result

    assert not end_edge(SAFE_STAFF_PARTY)["split_review_id"]
    assert api_ok(registrar, "list_split_reviews", scope)["items"] == []
    patient = {**scope, "patient_id": SAFE_PATIENT}
    group_request = {**patient, "include_identity_group": True}
    patient_query = {**scope, "legal_name": {"single": "Synthetic Linked Patient Record"},
                     "birth_date": SYNTHETIC_DOB, "include_identity_group": True}
    guarantor_query = {**patient_query, "legal_name": {"single": "Synthetic Linked Guarantor Record"}}
    grouped = api_ok(registrar, "search_candidates", patient_query)
    match, = grouped["items"]
    assert match["patient_id"] == SAFE_PATIENT
    group = match["identity_group"]
    assert group == api_ok(registrar, "read_patient", group_request)["identity_group"]
    guarantor_match, = api_ok(registrar, "search_candidates", guarantor_query)["guarantors"]
    assert group == guarantor_match["identity_group"]
    assert group["members"] == [
        {"role_kind": "guarantor", "party_id": SAFE_GUARANTOR, "legal_name": guarantor_query["legal_name"]},
        {"role_kind": "patient", "party_id": SAFE_PATIENT_PARTY, "legal_name": patient_query["legal_name"],
         "patient_id": SAFE_PATIENT, "active": True},
    ]
    assert "identity_group" not in api_ok(registrar, "read_patient", patient)
    assert api_ok(limited, "search_candidates", patient_query)["items"] == []
    limited_match, = api_ok(limited, "search_candidates", guarantor_query)["guarantors"]
    assert "identity_group" not in limited_match
    api_error(limited, "read_patient", group_request, status=404, code="not_found")
    run_audit_fixture(manager, "inspect-group-projections")
    before = api_ok(registrar, "read_patient", patient)
    email = api_ok(registrar, "change_patient_fact", fact_request(
        patient, before["revision"], "email", "2025-01-01", values={"address": "synthetic-split-patient@registry.test"},
    ), key="synthetic-split-patient-email")
    assert api_ok(registrar, "resolve_contact_delivery", {
        **patient, "role": "patient", "channel": "email", "contact_ref": "synthetic-redundant-path-email",
    })["status"] == "held"
    split = end_edge(SAFE_GUARANTOR)["split_review_id"]
    assert split
    assert "identity_group" not in api_ok(registrar, "read_patient", group_request)
    assert "identity_group" not in api_ok(registrar, "search_candidates", patient_query)["items"][0]
    assert "identity_group" not in api_ok(registrar, "search_candidates", guarantor_query)["guarantors"][0]
    print("PASS: Staff groups label authorized roles and separate immediately while split safeguards remain")
    held = api_ok(registrar, "resolve_contact_delivery", {
        **patient, "role": "patient", "channel": "email", "contact_ref": "synthetic-split-path-email",
    })
    assert held["status"] == "held" and "destination" not in held
    api_error(staff, "change_patient_fact", fact_request(patient, email["revision"], "coverage", "2025-01-01", values={
        "payer_party_id": SCOPE_PAYER, "member_id": "SYNTHETIC-SPLIT-HOLD", "priority": "secondary",
        "subscriber": "self", "relationship": "self",
    }), status=409, code="action_held", key="synthetic-split-own-conflict")
    identity = {**scope, "legal_name": {"single": "Synthetic Linked Guarantor Record"}, "birth_date": SYNTHETIC_DOB}
    registration_scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    found = api_ok(registrar, "search_candidates", identity)
    candidate, = found["guarantors"]
    checked, = api_ok(reviewer, "search_candidates", identity)["guarantors"]
    evidence = api_ok(reviewer, "verify_guarantor_match", {
        **registration_scope, "candidate_token": checked["candidate_token"],
        "method": "identity_document_and_prior_record", "source_ref": "synthetic-unlink-role-proof",
    }, key="synthetic-split-guarantor-proof")
    api_error(registrar, "register_patient", {**registration_scope, **identity,
        "match_check": found["match_check"], "registration_mode": "reuse_party",
        "candidate_token": candidate["candidate_token"], "administrative_sex": "unknown",
        "evidence_ref": evidence["evidence_ref"],
    }, status=409, code="linked_patient_role", key="synthetic-split-role-hold")
    run_audit_fixture(manager, "age-and-inspect-split-review", patient_id=split)
    item, = api_ok(registrar, "list_split_reviews", scope)["items"]
    assert item["review_id"] == split and item["past_due"] and item["status"] == "pending" and item["pair_count"] == 2
    assert SAFE_PATIENT_PARTY not in json.dumps(item) and SAFE_GUARANTOR not in json.dumps(item)
    print("PASS: Signed link ending preserves alternate paths and holds separated pairs for independent review")
    check_split_disposition(registrar, staff, reviewer, limited, manager, scope, patient, split, held["work_id"])


def check_split_disposition(registrar, staff, ending_signer, limited, manager, scope, patient, split, held_contact):
    case = {**scope, "kind": "split_scope", "review_id": split}
    work = api_ok(registrar, "read_review", case)
    pairs = {frozenset(row["party_ids"]): row["pair_id"] for row in work["pairs"]}
    first = pairs[frozenset((SAFE_PATIENT_PARTY, SAFE_STAFF_PARTY))]
    second = pairs[frozenset((SAFE_PATIENT_PARTY, SAFE_GUARANTOR))]
    first_pair = {**case, "pair_id": first}
    second_pair = {**case, "pair_id": second}
    first_comparison = api_ok(registrar, "read_review", first_pair)
    stale_comparison = api_ok(registrar, "read_review", second_pair)
    assert held_contact in first_comparison["affected_work"]["contact_work"]
    assert first_comparison["restriction_codes"][SAFE_STAFF_PARTY] == ["no_email", "no_home_mail"]
    assert "Synthetic PO Box 451" not in json.dumps(first_comparison)
    api_error(limited, "read_review", first_pair, status=404, code="not_found")

    def release_request(target, compared, evidence):
        return {**target, "review_revision": compared["review_revision"], "comparison": compared["comparison"],
                "decision": "release", "reason_code": "verified_distinct", "evidence_ref": evidence,
                "confirmed_distinct": True, "dispositions": {
                    **compared["affected_work"], "restriction_policy": "apply_remaining",
                    "contact_policy": "keep_for_recheck", "role_policy": "recheck_registration",
                    "charge_policy": "retain",
                }}

    first_release = release_request(first_pair, first_comparison, "synthetic-distinct-staff-and-patient")
    api_error(ending_signer, "decide_review", first_release, status=409, code="action_held")
    api_error(staff, "decide_review", first_release, status=409, code="action_held")
    api_error(registrar, "decide_review", {**first_release, "confirmed_distinct": False},
              status=400, code="invalid_request")
    api_error(registrar, "decide_review", {**first_release, "reason_code": "mistaken"},
              status=400, code="invalid_request")
    incomplete = {**first_release, "dispositions": {**first_release["dispositions"], "contact_work": []}}
    api_error(registrar, "decide_review", incomplete, status=409, code="incomplete_disposition")
    first_receipt = api_ok(registrar, "decide_review", first_release)
    assert first_receipt["status"] == "pending" and first_receipt["pair_state"] == "released"
    assert first_receipt["charge_state"] == "held"
    assert api_ok(registrar, "decide_review", first_release) == first_receipt
    assert api_ok(registrar, "resolve_contact_delivery", {
        **patient, "role": "patient", "channel": "email", "contact_ref": "synthetic-one-split-pair-remains",
    })["status"] == "held"

    second_release = release_request(second_pair, stale_comparison, "synthetic-distinct-guarantor-and-patient")
    api_error(registrar, "decide_review", second_release, status=409, code="stale_revision")
    current = api_ok(registrar, "read_review", second_pair)
    second_receipt = api_ok(registrar, "decide_review", release_request(
        second_pair, current, "synthetic-distinct-guarantor-and-patient",
    ))
    assert second_receipt["status"] == "resolved" and second_receipt["charge_state"] == "held"
    assert api_ok(registrar, "decide_review", first_release) == first_receipt
    assert api_ok(registrar, "list_split_reviews", scope)["items"] == []
    assert api_ok(registrar, "resolve_contact_delivery", {
        **patient, "role": "patient", "channel": "email", "contact_ref": "synthetic-split-path-email",
    }) == {"status": "held", "work_id": held_contact}
    fresh = api_ok(registrar, "resolve_contact_delivery", {
        **patient, "role": "patient", "channel": "email", "contact_ref": "synthetic-split-released-email",
    })
    assert fresh["status"] == "permitted" and fresh["destination"]["address"] == "synthetic-split-patient@registry.test"
    run_audit_fixture(manager, "inspect-split-disposition", patient_id=split)
    assert "coverage_update" in api_ok(staff, "read_patient", {**patient, "include_staff_actions": True})["staff_actions"]
    print("PASS: Independent pair disposition releases only matched registry protections and preserves held work")

    def approved_identity_review(kind, proposed_action, key):
        target = {**scope, "kind": kind}
        opened = api_ok(registrar, "open_review", {**target, "proposed_action": proposed_action}, key=key)
        target["review_id"] = opened["review_id"]
        compared = api_ok(ending_signer, "read_review", target)
        result = api_ok(ending_signer, "decide_review", {
            **target, "review_revision": compared["review_revision"], "comparison": compared["comparison"],
            "decision": "approve", "confirmed_evidence": True,
        })
        assert result["status"] == "approved"
        return result

    relinked = approved_identity_review("same_person_link", {
        "party_ids": [SAFE_PATIENT_PARTY, SAFE_STAFF_PARTY], "source_ref": "synthetic-new-identity-evidence",
    }, "synthetic-split-relink")
    ended = approved_identity_review("same_person_end", {
        "edge_id": relinked["edge_id"], "expected_revision": relinked["edge_revision"],
        "reason_code": "evidence_retracted", "source_ref": "synthetic-new-evidence-retracted",
    }, "synthetic-relinked-ending")
    second_case = {**case, "review_id": ended["split_review_id"]}
    reopened = api_ok(registrar, "read_review", second_case)
    items = {frozenset(row["party_ids"]): row["pair_id"] for row in reopened["pairs"]}
    retain = {**second_case, "pair_id": items[frozenset((SAFE_PATIENT_PARTY, SAFE_STAFF_PARTY))]}
    compared = api_ok(registrar, "read_review", retain)
    retained = api_ok(registrar, "decide_review", {
        **retain, "review_revision": compared["review_revision"], "comparison": compared["comparison"],
        "decision": "retain", "reason_code": "retain_protection", "dispositions": {
            **compared["affected_work"], "restriction_policy": "retain", "contact_policy": "keep_for_recheck",
            "role_policy": "recheck_registration", "charge_policy": "retain",
        },
    })
    assert retained["status"] == "pending" and retained["pair_state"] == "retained"
    other = {**second_case, "pair_id": items[frozenset((SAFE_PATIENT_PARTY, SAFE_GUARANTOR))]}
    compared = api_ok(registrar, "read_review", other)
    closed = api_ok(registrar, "decide_review", release_request(other, compared, "synthetic-distinct-after-relink"))
    assert closed["status"] == "resolved"
    assert api_ok(registrar, "resolve_contact_delivery", {
        **patient, "role": "patient", "channel": "email", "contact_ref": "synthetic-retained-split-email",
    })["status"] == "held"
    run_audit_fixture(manager, "inspect-retained-split", patient_id=second_case["review_id"])
    print("PASS: A named retained safeguard keeps applying after all split dispositions are recorded")


def check_same_person_registration_race(registrar, verifier, manager, sites_path):
    import frappe

    from open_practice.registry import audit, same_person

    run_audit_fixture(manager, "seed-link-race-party")
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    practice = scope["practice_id"]
    identity = {"practice_id": practice, "legal_name": LINK_RACE_NAME, "birth_date": SYNTHETIC_DOB}
    match = api_ok(registrar, "search_candidates", identity)
    candidate, = match["guarantors"]
    own_candidate, = api_ok(verifier, "search_candidates", identity)["guarantors"]
    evidence = api_ok(verifier, "verify_guarantor_match", {
        **scope, "candidate_token": own_candidate["candidate_token"],
        "method": "identity_document_and_prior_record", "source_ref": "synthetic-link-race-role-evidence",
    }, key="synthetic-link-race-role-evidence")
    registration = {
        **scope, **identity, "match_check": match["match_check"], "registration_mode": "reuse_party",
        "candidate_token": candidate["candidate_token"], "administrative_sex": "unknown",
        "evidence_ref": evidence["evidence_ref"],
    }
    review_scope = {"kind": "same_person_link", "practice_id": practice}
    proposal = api_ok(registrar, "open_review", {
        **review_scope, "proposed_action": {"party_ids": [LINK_RACE_PARTY, AUTHORITY_PARTY],
                                            "source_ref": "synthetic-link-evidence-race"},
    }, key="synthetic-link-race-proposal")
    target = {**review_scope, "review_id": proposal["review_id"]}
    compared = api_ok(verifier, "read_review", target)
    decision = {**target, "review_revision": proposal["review_revision"], "decision": "approve",
                "comparison": compared["comparison"], "confirmed_evidence": True}

    frappe.init(site=registrar.site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        require_disposable_site(frappe)
        assert frappe.db.get_value("Registry Practice", practice, "name", for_update=True) == practice
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                role = pool.submit(registrar.request, "POST", f"{REGISTRY_API}.register_patient",
                                   {"request": registration}, csrf=registrar.csrf,
                                   idempotency_key="synthetic-racing-role-registration")
                link = pool.submit(verifier.request, "POST", f"{REGISTRY_API}.decide_review",
                                   {"request": decision}, csrf=verifier.csrf)
                _wait_for_practice_locks(frappe, practice)
            finally:
                frappe.db.rollback()
            role_status, role_body = role.result()
            link_status, link_body = link.result()
        assert sorted((role_status, link_status)) == [200, 409]
        group = same_person.members(practice, LINK_RACE_PARTY)
        role_id = frappe.db.get_value("Registry Patient Role", {"practice": practice, "party": LINK_RACE_PARTY},
                                      "name", for_update=True)
        if link_status == 200:
            assert role_body["message"]["code"] == "linked_patient_role"
            assert link_body["message"]["result"]["status"] == "approved"
            assert not role_id and AUTHORITY_PARTY in group
        else:
            assert link_body["message"]["code"] == "stale_revision"
            assert role_body["message"]["result"]["patient_id"] == role_id and group == {LINK_RACE_PARTY}
        audit.verify_practice(practice)
    finally:
        frappe.destroy()
    print("PASS: Staff identity-link approval and registration contend on the same practice lock")


def check_guarantor_reuse(registrar, verifier, other_staff, manager):
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    identity = {
        "practice_id": scope["practice_id"], "legal_name": GUARANTOR_NAME, "birth_date": SYNTHETIC_DOB,
    }
    matches = api_ok(registrar, "search_candidates", identity)
    assert matches["items"] == []
    candidate, = matches["guarantors"]
    assert set(candidate) == {"legal_name", "birth_date", "role_kinds", "candidate_token"}
    assert candidate["legal_name"] == GUARANTOR_NAME
    assert candidate["birth_date"] is None and candidate["role_kinds"] == ["guarantor"]
    api_error(other_staff, "search_candidates", identity, status=403, code="permission_denied")
    verification = {
        **scope, "candidate_token": candidate["candidate_token"],
        "method": "identity_document_and_prior_record", "source_ref": "synthetic-verifier-artifact",
    }
    api_error(registrar, "verify_guarantor_match", verification,
              status=403, code="permission_denied", key="synthetic-denied-verification")
    api_error(verifier, "verify_guarantor_match", verification,
              status=409, code="refresh_search", key="synthetic-wrong-session-verification")
    own_candidate, = api_ok(verifier, "search_candidates", identity)["guarantors"]
    verified_request = {**verification, "candidate_token": own_candidate["candidate_token"]}
    api_error(verifier, "verify_guarantor_match", {**verified_request, "verifier": "forged-actor"},
              status=400, code="invalid_request", key="synthetic-forged-verifier")
    evidence = api_ok(verifier, "verify_guarantor_match", verified_request,
                      key="synthetic-verified-guarantor")
    assert api_ok(verifier, "verify_guarantor_match", verified_request,
                  key="synthetic-verified-guarantor") == evidence
    request = {
        **identity, **scope, "match_check": matches["match_check"], "registration_mode": "reuse_party",
        "candidate_token": candidate["candidate_token"], "administrative_sex": "unknown",
        "evidence_ref": evidence["evidence_ref"],
    }
    api_error(registrar, "register_patient", {**request, "evidence_ref": "synthetic-unverified"},
              status=409, code="action_held", key="synthetic-unverified-promotion")
    patient = api_ok(registrar, "register_patient", request, key="synthetic-guarantor-promotion")
    assert patient["party_id"] == GUARANTOR and patient["birth_date"] == SYNTHETIC_DOB
    retry = api_ok(registrar, "register_patient", request, key="synthetic-guarantor-promotion")
    assert retry["patient_id"] == patient["patient_id"]
    api_error(registrar, "register_patient", request, status=409, code="refresh_search",
              key="synthetic-guarantor-promotion-again")
    child = api_ok(registrar, "read_patient", {"practice_id": scope["practice_id"],
                                              "patient_id": GUARANTOR_CHILD})
    assert child["guarantor"] == {"party_id": GUARANTOR, "relationship": "parent"}
    run_audit_fixture(manager, "inspect-guarantor-reuse", patient_id=patient["patient_id"])
    print("PASS: Verified guarantor reuse preserves party, relationship and named verifier audit")
    return patient["patient_id"]


def check_confidential_communication(registrar, read_only, manager, patient_id):
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    patient = {"practice_id": scope["practice_id"], "patient_id": patient_id}
    child = {**patient, "patient_id": GUARANTOR_CHILD}
    home = {"use": "home", "lines": ["10 Synthetic Home Street"], "city": "Denver",
            "region": "CO", "postal_code": "80202", "country": "US", "preferred": True}
    alternate = {**home, "use": "mailing", "lines": ["Synthetic PO Box 100"]}
    for selection in (patient, child):
        current = api_ok(registrar, "read_patient", selection)
        api_ok(registrar, "change_patient_fact", fact_request(
            selection, current["revision"], "postal_address", "2025-01-01", values=home,
        ), key="synthetic-home-" + selection["patient_id"])

    current = api_ok(registrar, "read_patient", patient)
    instruction = fact_request(
        patient, current["revision"], "communication_instruction", "2025-02-01",
        values={"restrictions": ["no_home_mail"], "alternate_channels": {"postal_address": alternate},
                "source_ref": "synthetic-person-instruction"},
    )
    api_error(read_only, "change_patient_fact", instruction, status=403, code="permission_denied",
              key="synthetic-unauthorized-instruction")
    created = api_ok(registrar, "change_patient_fact", instruction, key="synthetic-no-home-mail")
    prior = api_ok(registrar, "read_patient", {**patient, "as_of": "2025-01-31", "include_history": True, "include_communication": True})
    assert prior["communication_instructions"] == []
    assert prior["communication_instruction_history"][0]["version_id"] == created["fact"]["version_id"]
    assert "communication_instructions" not in api_ok(registrar, "read_patient", patient)
    assert "communication_instructions" not in api_ok(read_only, "read_patient", patient)
    api_error(read_only, "read_patient", {**patient, "include_communication": True},
              status=403, code="permission_denied")
    projection = api_ok(registrar, "read_patient", {**patient, "as_of": "2025-02-01",
                                                     "include_communication": True})
    assert projection["communication_instructions"] == [created["fact"]]
    stale = fact_request(patient, created["revision"], "communication_instruction", "2025-02-01",
                         action="revise", fact_id=created["fact"]["fact_id"],
                         expected_version_id="synthetic-old-patient-instruction", values=instruction["values"])
    api_error(registrar, "change_patient_fact", stale, status=409, code="stale_revision",
              key="synthetic-stale-patient-instruction")
    request = {**child, "role": "guarantor", "channel": "postal_mail", "contact_ref": "synthetic-child-statement"}
    api_error(read_only, "resolve_contact_delivery", request, status=403, code="permission_denied")
    assert api_ok(registrar, "resolve_contact_delivery", request) == {
        "status": "permitted", "channel": "postal_mail", "destination": alternate,
    }
    api_error(registrar, "resolve_contact_delivery", {**request, "as_of": "2025-01-31"},
              status=400, code="invalid_request")

    conflict = fact_request(
        patient, created["revision"], "communication_instruction", "2025-02-02",
        values={"restrictions": ["no_home_mail"],
                "alternate_channels": {"postal_address": {**alternate, "lines": ["Synthetic PO Box 101"]}},
                "source_ref": "synthetic-person-second-instruction"},
    )
    added = api_ok(registrar, "change_patient_fact", conflict, key="synthetic-competing-address")
    held_request = {**request, "contact_ref": "synthetic-child-statement-conflict"}
    held = api_ok(registrar, "resolve_contact_delivery", held_request)
    assert held["status"] == "held" and set(held) == {"status", "work_id"}
    assert held == api_ok(registrar, "resolve_contact_delivery", held_request)
    api_error(registrar, "resolve_contact_delivery", {**held_request, "channel": "email"},
              status=409, code="idempotency_conflict")
    ended = api_ok(registrar, "change_patient_fact", fact_request(
        patient, added["revision"], "communication_instruction", "2025-02-03",
        action="deactivate", fact_id=added["fact"]["fact_id"],
    ), key="synthetic-end-competing-address")
    assert api_ok(registrar, "resolve_contact_delivery", held_request) == held
    without_alternate = api_ok(registrar, "change_patient_fact", fact_request(
        patient, ended["revision"], "communication_instruction", "2025-02-04",
        action="revise", fact_id=created["fact"]["fact_id"],
        values={"restrictions": ["no_home_mail"], "source_ref": "synthetic-person-withdrew-address"},
    ), key="synthetic-withdraw-alternate")
    assert without_alternate["fact"]["values"]["alternate_channels"] == {}
    no_destination = api_ok(registrar, "resolve_contact_delivery", {
        **request, "contact_ref": "synthetic-child-statement-no-alternate",
    })
    assert no_destination["status"] == "held" and no_destination["work_id"] != held["work_id"]
    today = datetime.now(timezone.utc).date()
    start = (today - timedelta(days=1)).isoformat()
    end = (today + timedelta(days=1)).isoformat()
    exception = api_ok(registrar, "change_patient_fact", fact_request(
        patient, without_alternate["revision"], "communication_instruction", start,
        action="revise", fact_id=created["fact"]["fact_id"],
        values={"restrictions": ["no_home_mail"], "source_ref": "synthetic-person-dated-exception",
                "role_exception": {"role": "patient", "effective_on": start, "effective_through": end}},
    ), key="synthetic-dated-patient-exception")
    assert exception["fact"]["values"]["role_exception"]["effective_through"] == end
    after_exception = api_ok(registrar, "read_patient", {
        **patient, "as_of": (today + timedelta(days=2)).isoformat(), "include_communication": True,
    })
    assert after_exception["communication_instructions"] == [exception["fact"]]
    assert api_ok(registrar, "resolve_contact_delivery", {
        **patient, "role": "patient", "channel": "postal_mail", "contact_ref": "synthetic-own-letter",
    }) == {"status": "permitted", "channel": "postal_mail", "destination": home}
    still_held = api_ok(registrar, "resolve_contact_delivery", {
        **request, "contact_ref": "synthetic-child-statement-exception-does-not-cross",
    })
    assert still_held["status"] == "held"
    holds = api_ok(registrar, "list_contact_holds", child)["items"]
    assert {item["work_id"] for item in holds} == {
        held["work_id"], no_destination["work_id"], still_held["work_id"],
    }
    assert all(set(item) == {"work_id", "channel", "role", "opened_on"} for item in holds)
    api_error(read_only, "list_contact_holds", child, status=403, code="permission_denied")
    run_audit_fixture(manager, "inspect-confidential-communication", patient_id=patient_id)
    print("PASS: Confidential communication follows the party and creates owned work without a safe destination")


def check_guarantor_contact_review(registrar, read_only, manager, expired_assignment):
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    subject = {"practice_id": scope["practice_id"], "patient_id": GUARANTOR_CHILD + "-browser"}
    assignment = GUARANTOR_ASSIGNMENT + "-browser"
    selection = {**subject, "relationship_id": assignment}
    current = api_ok(registrar, "read_patient", subject)
    values = {
        "restrictions": ["no_home_mail"], "source_ref": "synthetic-guarantor-consent",
        "alternate_channels": {"email": {"address": "synthetic.guarantor-approved@registry.test"}},
    }
    request = fact_request(subject, current["revision"], "communication_instruction", "2025-01-01",
                           relationship_id=assignment, values=values)
    api_error(read_only, "change_patient_fact", request, status=403, code="permission_denied",
              key="synthetic-unauthorized-role-instruction")
    for reference in (GUARANTOR_ASSIGNMENT, expired_assignment[1], assignment + "-missing"):
        api_error(registrar, "change_patient_fact", {**request, "relationship_id": reference},
                  status=404, code="not_found", key="wrong-guarantor-" + reference)
    recorded = api_ok(registrar, "change_patient_fact", request, key="synthetic-guarantor-instruction")
    assert api_ok(registrar, "change_patient_fact", request, key="synthetic-guarantor-instruction")["revision"] == (
        recorded["revision"]
    )
    api_error(read_only, "read_guarantor_communication", selection, status=403, code="permission_denied")
    projection = api_ok(registrar, "read_guarantor_communication", selection)
    assert projection == {"communication_instructions": [recorded["fact"]]}
    assert api_ok(registrar, "read_patient", {**subject, "include_communication": True})[
        "communication_instructions"
    ] == []
    changed_values = {**values, "alternate_channels": {"email": {"address": "synthetic.guarantor-updated@registry.test"}}}
    revision = fact_request(subject, recorded["revision"], "communication_instruction", "2025-01-02",
                            action="revise", fact_id=recorded["fact"]["fact_id"], relationship_id=assignment,
                            expected_version_id=recorded["fact"]["version_id"], values=changed_values)
    api_error(registrar, "change_patient_fact", {**revision, "expected_version_id": "synthetic-stale-instruction"},
              status=409, code="stale_revision", key="synthetic-stale-guarantor-instruction")

    delivery = {**subject, "role": "guarantor", "channel": "postal_mail", "contact_ref": "synthetic-guarantor-held"}
    held = api_ok(registrar, "resolve_contact_delivery", delivery)
    review = {**subject, "work_id": held["work_id"], "channel": "email"}
    api_error(read_only, "review_contact_hold", review, status=403, code="permission_denied")
    api_error(registrar, "review_contact_hold", {**review, "channel": "postal_mail"},
              status=409, code="action_held")
    api_error(registrar, "review_contact_hold", {**review, "destination": "synthetic-not-approved@registry.test"},
              status=400, code="invalid_request")
    approved = api_ok(registrar, "review_contact_hold", review)
    assert approved == {"status": "reviewed", "work_id": held["work_id"], "channel": "email"}
    assert api_ok(registrar, "review_contact_hold", review) == approved
    assert api_ok(registrar, "list_contact_holds", subject)["items"] == []
    assert api_ok(registrar, "resolve_contact_delivery", delivery) == {
        "status": "permitted", "channel": "email", "destination": values["alternate_channels"]["email"],
    }

    api_ok(registrar, "change_patient_fact", revision, key="synthetic-revise-guarantor-instruction")
    assert api_ok(registrar, "resolve_contact_delivery", delivery) == held
    assert [item["work_id"] for item in api_ok(registrar, "list_contact_holds", subject)["items"]] == [held["work_id"]]
    run_audit_fixture(manager, "inspect-guarantor-contact-review", patient_id=subject["patient_id"])
    print("PASS: Guarantor instructions stay with the role holder and reviewed holds reopen if the destination changes")


def check_own_coverage_review(own_staff, peer, accountant, manager):
    setup = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    scope = {"practice_id": setup["practice_id"], "patient_id": AUTHORITY_PATIENT}
    baseline = api_ok(own_staff, "read_patient", scope)
    values = {"payer_party_id": SCOPE_PAYER, "member_id": "SYNTHETIC-OWN-ORIGINAL",
              "priority": "primary", "subscriber": "self", "relationship": "self"}
    proposal = fact_request(scope, baseline["revision"], "coverage", "2025-01-01", values=values)
    api_error(own_staff, "change_patient_fact", proposal, status=409, code="action_held", key="synthetic-direct-own")
    review_body = {
        "practice_id": scope["practice_id"], "kind": "own_record", "reason_code": "request_coverage_change",
        "proposed_action": {key: value for key, value in proposal.items() if key != "practice_id"},
    }
    for kind in ("confirm_representative_authority", "refund"):
        api_error(own_staff, "open_review", {**review_body, "kind": kind,
                  "proposed_action": {"patient_id": AUTHORITY_PATIENT, "expected_revision": baseline["revision"]}},
                  status=400, code="invalid_request", key=f"synthetic-boundary-{kind}")
    address = fact_request(scope, baseline["revision"], "postal_address", "2025-01-01", values={
        "use": "home", "lines": ["61 Synthetic Avenue"], "city": "Denver", "region": "CO",
        "postal_code": "80202", "country": "US", "preferred": True,
    })
    api_error(own_staff, "open_review", {
        **review_body, "proposed_action": {key: value for key, value in address.items() if key != "practice_id"},
    }, status=400, code="invalid_request", key="synthetic-boundary-patient-proposal")
    assert api_ok(own_staff, "read_patient", scope)["revision"] == baseline["revision"]
    opened = api_ok(own_staff, "open_review", review_body, key="synthetic-own-create")
    assert opened["status"] == "pending" and opened["route"] == "independent" and opened["due_at"]
    assert opened == api_ok(own_staff, "open_review", review_body, key="synthetic-own-create")
    case = {"practice_id": scope["practice_id"], "review_id": opened["review_id"]}
    queue = {"practice_id": case["practice_id"], "office_id": AUTHORITY_OFFICE}
    assigned, = api_ok(peer, "list_coverage_reviews", queue)["items"]
    assert assigned["review_id"] == opened["review_id"] and assigned["can_decide"]
    submitted, = api_ok(own_staff, "list_coverage_reviews", queue)["items"]
    assert submitted["review_id"] == opened["review_id"] and not submitted["can_decide"]
    api_error(accountant, "list_coverage_reviews", queue, status=403, code="permission_denied")
    review = api_ok(peer, "read_review", case)
    assert review["can_decide"] and review["proposed_action"]["values"]["member_id_suffix"] == "INAL"
    assert set(review["proposed_action"]["values"]) == {"priority", "payer_name", "member_id_suffix"}
    assert "member_id" not in json.dumps(review).replace("member_id_suffix", "")
    decision = {**case, "review_revision": opened["review_revision"], "decision": "approve"}
    api_error(own_staff, "decide_review", decision, status=409, code="action_held")
    api_error(peer, "decide_review", {**decision, "values": {"member_id": "substituted"}},
              status=400, code="invalid_request")
    approved = api_ok(peer, "decide_review", decision)
    assert approved["status"] == "approved"
    assert api_ok(peer, "decide_review", decision) == approved
    after_peer = api_ok(own_staff, "read_patient", scope)
    original, = after_peer["coverages"]
    assert original["values"]["member_id"] == values["member_id"]

    run_audit_fixture(manager, "disable-authority-peer")
    updated_values = {**values, "member_id": "SYNTHETIC-OWN-UPDATED"}
    correction = fact_request(scope, after_peer["revision"], "coverage", "2025-02-01",
                              action="revise", fact_id=original["fact_id"], values=updated_values)
    requested = api_ok(own_staff, "open_review", {
        **review_body, "proposed_action": {key: value for key, value in correction.items() if key != "practice_id"},
    }, key="synthetic-own-correction")
    assert requested["route"] == "awaiting_accountant"
    request = {**case, "review_id": requested["review_id"], "review_revision": requested["review_revision"],
               "decision": "approve"}
    api_error(own_staff, "decide_review", request, status=409, code="action_held")
    assert api_ok(own_staff, "read_patient", scope)["coverages"] == [original]
    run_audit_fixture(manager, "enable-authority-accountant")
    run_audit_fixture(manager, "add-accountant-staff-role")
    api_error(own_staff, "decide_review", request, status=409, code="action_held")
    run_audit_fixture(manager, "remove-accountant-staff-role")
    done = api_ok(own_staff, "decide_review", request)
    assert done["status"] == "approved" and done["route"] == "one_person"
    assert api_ok(own_staff, "decide_review", request) == done
    assert api_ok(own_staff, "read_patient", scope)["coverages"][0]["values"]["member_id"] == updated_values["member_id"]

    notice_scope = {"practice_id": scope["practice_id"], "office_id": AUTHORITY_OFFICE}
    notice, = api_ok(accountant, "list_review_notices", notice_scope)["items"]
    assert notice["status"] == "open" and notice["due_at"]
    assert any(member["roster_id"] == "synthetic-registered-practice-reader" for member in notice["roster"])
    assert not any(key in notice for key in ("patient_id", "proposed_action", "member_id"))
    acknowledgement = {**notice_scope, "notice_id": notice["notice_id"]}
    api_error(own_staff, "acknowledge_review_notice", acknowledgement, status=403, code="permission_denied")
    run_audit_fixture(manager, "add-accountant-staff-role")
    api_error(accountant, "acknowledge_review_notice", acknowledgement, status=403, code="permission_denied")
    run_audit_fixture(manager, "remove-accountant-staff-role")
    run_audit_fixture(manager, "link-accountant-to-proposer")
    api_error(accountant, "list_review_notices", notice_scope, status=403, code="permission_denied")
    api_error(accountant, "acknowledge_review_notice", acknowledgement, status=403, code="permission_denied")
    run_audit_fixture(manager, "remove-accountant-link-fixture")
    still_open, = api_ok(accountant, "list_review_notices", notice_scope)["items"]
    assert still_open["notice_id"] == notice["notice_id"] and still_open["status"] == "open"
    ack = api_ok(accountant, "acknowledge_review_notice", acknowledgement)
    assert ack == {"notice_id": notice["notice_id"], "status": "acknowledged"}
    assert api_ok(accountant, "acknowledge_review_notice", acknowledgement) == ack
    assert api_ok(accountant, "list_review_notices", notice_scope)["items"] == []
    run_audit_fixture(manager, "inspect-own-coverage-review")
    print("PASS: Own coverage waits for independent review or an accountant, with attributable open notice and acknowledgement")
    print("PASS: Linked staff alias cannot acknowledge an accountant notice; gateway and refund commands stay outside registry review")

    # Leave a fresh notice for the separate accountant browser session, then
    # restore the second reviewer for the independent browser scenario.
    current = api_ok(own_staff, "read_patient", scope)
    proposal = fact_request(
        scope, current["revision"], "coverage", "2025-02-15",
        action="revise", fact_id=original["fact_id"], values={**values, "member_id": "SYNTHETIC-OWN-FOR-BROWSER"},
    )
    notice_seed = api_ok(own_staff, "open_review", {
        **review_body, "proposed_action": {key: value for key, value in proposal.items() if key != "practice_id"},
    }, key="synthetic-accountant-browser-notice")
    api_ok(own_staff, "decide_review", {
        **case, "review_id": notice_seed["review_id"], "review_revision": notice_seed["review_revision"],
        "decision": "approve",
    })
    run_audit_fixture(manager, "enable-authority-peer")


def check_own_guarantor_review(proposer, reviewer, accountant, manager):
    practice = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))["practice_id"]
    scope = {"practice_id": practice, "patient_id": AUTHORITY_PATIENT}
    office = {"practice_id": practice, "office_id": AUTHORITY_OFFICE}
    before = api_ok(proposer, "read_patient", {**scope, "include_staff_actions": True})
    assert "guarantor_review_request" in before["staff_actions"]
    assert "guarantor_update" not in before["staff_actions"]
    change = fact_request(scope, before["revision"], "guarantor_assignment", "2025-01-01", values={
        "relationship": "parent", "new_guarantor": {
            "legal_name": {"single": "Synthetic Reviewed Parent"},
            "contact": {"kind": "email", "address": "synthetic.reviewed-parent@registry.test"},
        },
    })
    api_error(proposer, "change_patient_fact", change, status=409, code="action_held", key="direct-own-guarantor")
    body = {
        "practice_id": practice, "kind": "own_record", "reason_code": "request_guarantor_change",
        "proposed_action": {key: value for key, value in change.items() if key != "practice_id"},
    }
    opened = api_ok(proposer, "open_review", body, key="own-guarantor-review")
    assert opened["route"] == "independent" and opened["status"] == "pending"
    assert api_ok(proposer, "open_review", body, key="own-guarantor-review") == opened
    pending = api_ok(proposer, "read_patient", scope)
    assert (pending["revision"], pending["guarantor"]) == (before["revision"], before["guarantor"])
    assigned, = api_ok(reviewer, "list_guarantor_reviews", office)["items"]
    assert assigned["review_id"] == opened["review_id"] and assigned["can_decide"]
    api_error(accountant, "list_guarantor_reviews", office, status=403, code="permission_denied")
    case = {"practice_id": practice, "kind": "guarantor_change", "review_id": opened["review_id"]}
    readback = api_ok(reviewer, "read_review", case)
    assert readback["can_decide"] and readback["proposed_action"]["values"]["relationship"] == "parent"
    assert "synthetic.reviewed-parent@registry.test" not in json.dumps(readback)
    api_error(proposer, "read_review", {key: value for key, value in case.items() if key != "kind"},
              status=404, code="not_found")
    decision = {**case, "review_revision": opened["review_revision"], "decision": "approve"}
    api_error(proposer, "decide_review", decision, status=409, code="action_held")
    api_error(reviewer, "decide_review", {**decision, "values": {"relationship": "self"}},
              status=400, code="invalid_request")
    competing = api_ok(proposer, "open_review", {**body, "proposed_action": {
        **body["proposed_action"], "effective_on": "2025-01-02",
    }}, key="competing-own-guarantor-review")
    decided = api_ok(reviewer, "decide_review", decision)
    assert decided["status"] == "approved"
    assert api_ok(reviewer, "decide_review", decision) == decided
    after = api_ok(proposer, "read_patient", {**scope, "include_history": True})
    assert after["revision"] != before["revision"] and after["guarantor"]["relationship"] == "parent"
    historical = api_ok(proposer, "read_patient", {**scope, "as_of": "2024-12-31"})
    assert historical["guarantor"] == before["guarantor"]
    stale = {**case, "review_id": competing["review_id"]}
    stale_detail = api_ok(reviewer, "read_review", stale)
    assert stale_detail["stale_proposal"] and not stale_detail["can_decide"] and stale_detail["can_reject"]
    stale_decision = {**stale, "review_revision": competing["review_revision"], "decision": "approve"}
    api_error(reviewer, "decide_review", stale_decision, status=409, code="stale_revision")
    assert api_ok(reviewer, "decide_review", {**stale_decision, "decision": "reject"})["status"] == "rejected"
    assert api_ok(reviewer, "list_guarantor_reviews", office)["items"] == []
    print("PASS: Own guarantor change holds until its named reviewer approves the exact dated change")

    # A guarantor acting on a dependent's record needs review even though it is not their patient role.
    dependent = {**scope, "patient_id": AUTHORITY_DEPENDENT}
    original = api_ok(proposer, "read_patient", {**dependent, "include_staff_actions": True})
    assert "guarantor_review_request" in original["staff_actions"] and original["guarantor"]["party_id"] == AUTHORITY_PARTY
    release = fact_request(dependent, original["revision"], "guarantor_assignment", "2025-02-01", action="revise",
                           fact_id=original["guarantor_edit"]["version_id"], values={"relationship": "self"})
    api_error(proposer, "change_patient_fact", release, status=409, code="action_held", key="direct-dependent-guarantor")
    run_audit_fixture(manager, "disable-guarantor-peer")
    run_audit_fixture(manager, "disable-guarantor-accountant")
    pending = api_ok(proposer, "open_review", {**body, "proposed_action": {
        key: value for key, value in release.items() if key != "practice_id"
    }}, key="dependent-guarantor-review")
    assert pending["route"] == "awaiting_accountant"
    dependent_decision = {**decision, "review_id": pending["review_id"], "review_revision": pending["review_revision"]}
    api_error(proposer, "decide_review", dependent_decision, status=409, code="action_held")
    run_audit_fixture(manager, "enable-authority-accountant")
    one_person = api_ok(proposer, "decide_review", dependent_decision)
    assert one_person["status"] == "approved" and one_person["route"] == "one_person"
    updated = api_ok(proposer, "read_patient", dependent)
    assert updated["guarantor"] == {"party_id": updated["party_id"], "relationship": "self"}
    former = api_ok(proposer, "read_patient", {**dependent, "as_of": "2025-01-31"})
    assert former["guarantor"] == original["guarantor"]
    notice, = [item for item in api_ok(accountant, "list_review_notices", office)["items"]
               if item.get("kind") == "guarantor_change"]
    assert set(notice) == {"notice_id", "kind", "status", "due_at", "past_due", "roster"}
    ack = api_ok(accountant, "acknowledge_review_notice", {**office, "notice_id": notice["notice_id"]})
    assert ack["status"] == "acknowledged"
    run_audit_fixture(manager, "inspect-own-guarantor-review", patient_id=pending["review_id"])
    run_audit_fixture(manager, "enable-guarantor-peer")
    print("PASS: Staff guarantor change waits for an eligible accountant and preserves dependent history and audit")


def check_distinct_guarantor(registrar, manager):
    """PR-15-L268: a matching guarantor remains separate after a coded new registration."""
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    identity = {"practice_id": scope["practice_id"], "birth_date": "1985-02-14",
                "legal_name": {"given": ["EXAMPLE"], "family": "FAMILYTEST"}}
    before = api_ok(registrar, "search_candidates", identity)
    child = {**identity, "birth_date": "2016-04-05", "legal_name": {"single": "Synthetic Distinct Child"}}
    found = api_ok(registrar, "search_candidates", child)
    dependent = api_ok(registrar, "register_patient", {
        **scope, **child, "match_check": found["match_check"], "administrative_sex": "unknown",
        "registration_mode": "new_party",
    }, key="synthetic-distinct-child")
    selection = {"practice_id": scope["practice_id"], "patient_id": dependent["patient_id"]}
    assigned = api_ok(registrar, "change_patient_fact", fact_request(
        selection, dependent["revision"], "guarantor_assignment", "2025-01-01",
        values={"relationship": "parent", "new_guarantor": {
            "legal_name": identity["legal_name"], "birth_date": identity["birth_date"],
            "contact": {"kind": "email", "address": "synthetic-distinct-parent@registry.test"},
        }},
    ), key="synthetic-distinct-parent")
    parent = assigned["fact"]["party_id"]
    matches = api_ok(registrar, "search_candidates", identity)
    candidate, = matches["guarantors"]
    assert not matches["items"] and candidate["birth_date"] == identity["birth_date"]
    request = {**scope, **identity, "registration_mode": "new_party", "administrative_sex": "female",
               "match_check": matches["match_check"], "distinct_reason_code": "verified_distinct"}
    api_error(registrar, "register_patient", {**request, "match_check": before["match_check"]},
              status=409, code="refresh_search", key="synthetic-distinct-stale")
    api_error(registrar, "register_patient", {k: v for k, v in request.items() if k != "distinct_reason_code"},
              status=400, code="invalid_request", key="synthetic-distinct-no-reason")
    registered = api_ok(registrar, "register_patient", request, key="synthetic-distinct-registration")
    assert registered["party_id"] != parent
    retry = api_ok(registrar, "register_patient", request, key="synthetic-distinct-registration")
    assert retry["patient_id"] == registered["patient_id"]
    retained = api_ok(registrar, "read_patient", selection)
    assert retained["guarantor"] == {"party_id": parent, "relationship": "parent"}
    assert retained["revision"] == assigned["revision"]
    after = api_ok(registrar, "search_candidates", identity)
    assert [item["patient_id"] for item in after["items"]] == [registered["patient_id"]]
    assert len(after["guarantors"]) == 1
    run_audit_fixture(manager, "inspect-distinct-guarantor", patient_id=registered["patient_id"])
    print("PASS: PR-15-L268 distinct registration preserved the matching guarantor and audited one reason")
    return identity, parent, selection, registered["patient_id"]


def replace_guarantor_during_registration(registrar, change, separate, sites_path):
    """Hold the patient row until the change owns the practice lock and registration waits behind it."""
    from copy import copy
    import frappe

    writer = HttpSession(registrar.base_url, registrar.site)
    for cookie in registrar.cookies:
        writer.cookies.set_cookie(copy(cookie))
    writer.csrf = registrar.csrf
    frappe.init(site=registrar.site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        require_disposable_site(frappe)
        child = change["patient_id"]
        assert frappe.db.get_value("Registry Patient Role", child, "name", for_update=True) == child
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                changed = pool.submit(api_ok, writer, "change_patient_fact", change,
                                      key="synthetic-assign-return-to-self")
                _wait_for_registry_locks(frappe, "tabregistry patient role", child, 1)
                stale = pool.submit(api_error, registrar, "register_patient", separate,
                                    status=409, code="refresh_search", key="synthetic-previous-assignment-stale")
                _wait_for_practice_locks(frappe, separate["practice_id"], expected=1)
            finally:
                frappe.db.rollback()
            result = changed.result()
            stale.result()
            return result
    finally:
        frappe.destroy()


def check_guarantor_assignment(registrar, read_only, manager, sites_path):
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    identity = {
        "practice_id": scope["practice_id"], "legal_name": {"single": "Synthetic Assignment Child"},
        "birth_date": "2014-02-01",
    }
    match = api_ok(registrar, "search_candidates", identity)
    patient = api_ok(registrar, "register_patient", {
        **identity, **scope, "match_check": match["match_check"],
        "registration_mode": "new_party", "administrative_sex": "unknown",
    }, key="synthetic-assignment-child")
    selection = {"practice_id": scope["practice_id"], "patient_id": patient["patient_id"]}
    assert patient["guarantor"] == {"party_id": patient["party_id"], "relationship": "self"}
    original = run_audit_fixture(manager, "inspect-default-guarantor", patient_id=patient["patient_id"])
    proposed = fact_request(selection, patient["revision"], "guarantor_assignment", "2025-01-01",
        values={"relationship": "parent", "new_guarantor": {
            "legal_name": {"single": "Synthetic Assignment Parent"},
            "contact": {"kind": "email", "address": "synthetic.parent@registry.test"},
        }})
    api_error(read_only, "change_patient_fact", proposed, status=403, code="permission_denied",
              key="synthetic-assign-unauthorized")
    created = api_ok(registrar, "change_patient_fact", proposed, key="synthetic-assign-parent")
    parent = created["fact"]
    assert parent["party_id"] != patient["party_id"] and parent["relationship"] == "parent"
    assert api_ok(registrar, "change_patient_fact", proposed, key="synthetic-assign-parent") == {
        "patient_id": patient["patient_id"], "revision": created["revision"],
    }
    parent_match = {
        "practice_id": scope["practice_id"], "legal_name": {"single": "Synthetic Assignment Parent"},
        "birth_date": "1990-01-15",
    }
    parent_results = api_ok(registrar, "search_candidates", parent_match)
    guarantor, = parent_results["guarantors"]
    assert guarantor["birth_date"] is None and "contact" not in guarantor
    api_error(registrar, "change_patient_fact",
              {**proposed, "expected_revision": created["revision"], "effective_on": "2025-02-01",
               "action": "revise", "fact_id": parent["version_id"]},
              status=409, code="action_held", key="synthetic-assign-existing-name")
    change = fact_request(
        selection, created["revision"], "guarantor_assignment", "2025-03-01",
        action="revise", fact_id=parent["version_id"], values={"relationship": "self"},
    )
    separate = {**scope, **parent_match, "registration_mode": "new_party", "administrative_sex": "unknown",
                "match_check": parent_results["match_check"], "distinct_reason_code": "identity_unconfirmed"}
    replaced = replace_guarantor_during_registration(registrar, change, separate, sites_path)
    assert replaced["fact"]["party_id"] == patient["party_id"]
    refreshed = api_ok(registrar, "search_candidates", parent_match)
    assert not refreshed["items"] and not refreshed.get("guarantors")
    api_error(registrar, "register_patient", {**separate, "match_check": refreshed["match_check"]},
              status=409, code="action_held", key="synthetic-invisible-assignment-held")
    print("PASS: Concurrent assignment replacement invalidated the original search and held the hidden match")
    at = lambda day: api_ok(registrar, "read_patient", {
        **selection, "as_of": day, "include_history": True,
    })
    before = at("2024-12-31")
    assert before["guarantor"]["relationship"] == "self"
    feb = at("2025-02-28")
    mar = at("2025-03-01")
    assert feb["guarantor"]["party_id"] == parent["party_id"]
    assert mar["guarantor"]["party_id"] == patient["party_id"]
    old, current = mar["guarantor_history"]
    assert old["version_id"] == parent["version_id"] and old["effective_through"] == "2025-02-28"
    assert current["effective_on"] == "2025-03-01" and current["effective_through"] is None
    assert "guarantors" not in api_ok(registrar, "search_candidates", parent_match)
    final = run_audit_fixture(manager, "inspect-guarantor-assignment", patient_id=patient["patient_id"])
    assert original["digest"] == final["digest"]
    for response in (patient, created, replaced, before, feb, mar):
        assert "account_ref" not in json.dumps(response)
    print("PASS: A synthetic parent assignment was replaced with self, preserving both dates and history")

    return old["party_id"], old["version_id"]


def check_guarantor_role_read(registrar, role_reader, read_only, other_staff, setup_only, manager,
                              patient_id, expired_assignment):
    practice = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))["practice_id"]
    request = {"practice_id": practice, "role_kind": "guarantor", "party_id": GUARANTOR,
               "relationship_id": GUARANTOR_ASSIGNMENT}
    projection = api_ok(role_reader, "read_role_party", request)
    assert projection == {"party_id": GUARANTOR, "role_kind": "guarantor", "legal_name": GUARANTOR_NAME,
                          "relationship_id": GUARANTOR_ASSIGNMENT, "relationship": "parent",
                          "effective_on": "2025-01-01"}
    api_error(role_reader, "read_patient", {"practice_id": practice, "patient_id": patient_id},
              status=403, code="permission_denied")
    for denied in (read_only, other_staff, setup_only):
        api_error(denied, "read_role_party", request, status=403, code="permission_denied")
    expired_party, expired_link = expired_assignment
    for target in (
        {"party_id": GUARANTOR + "-browser"},
        {"relationship_id": "synthetic-unknown-guarantor-link"},
        {"party_id": GUARANTOR + "-other-office", "relationship_id": GUARANTOR_ASSIGNMENT + "-other-office"},
        {"party_id": expired_party, "relationship_id": expired_link},
    ):
        api_error(role_reader, "read_role_party", {**request, **target}, status=404, code="not_found")
    dependent = api_ok(registrar, "read_patient", {"practice_id": practice, "patient_id": GUARANTOR_CHILD,
                                                   "include_staff_actions": True})
    assert dependent["guarantor_names"] == {GUARANTOR: GUARANTOR_NAME}
    assert dependent["guarantor_relationship_id"] == GUARANTOR_ASSIGNMENT
    run_audit_fixture(manager, "inspect-guarantor-role-read", patient_id=patient_id)
    print("PASS: Guarantor role reads disclose only the assigned role and audit the related patient record")



def check_existing_guarantor_assignment(registrar, verifier, manager):
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    old_identity = {"practice_id": scope["practice_id"], "legal_name": {"single": "Synthetic Assignment Child"},
                    "birth_date": "2014-02-01"}
    original, = api_ok(registrar, "search_candidates", old_identity)["items"]
    old_selection = {"practice_id": scope["practice_id"], "patient_id": original["patient_id"]}
    old_record = api_ok(registrar, "read_patient", {**old_selection, "include_history": True})
    previous_assignment = old_record["guarantor_history"][-1]
    parent, = [row for row in old_record["guarantor_history"] if row["relationship"] == "parent"]
    parent_party = parent["party_id"]

    identity = {**old_identity, "legal_name": {"single": "Synthetic Existing Guarantor Dependent"}}
    match = api_ok(registrar, "search_candidates", identity)
    dependent = api_ok(registrar, "register_patient", {
        **identity, **scope, "match_check": match["match_check"], "registration_mode": "new_party",
        "administrative_sex": "unknown",
    }, key="synthetic-known-guarantor-dependent")
    selection = {"practice_id": scope["practice_id"], "patient_id": dependent["patient_id"]}
    review = {**selection, "expected_revision": dependent["revision"], "relationship": "parent",
              "effective_on": "2025-06-01", "party_id": parent_party,
              "legal_name": {"single": "Synthetic Assignment Parent"},
              "source_ref": "synthetic-existing-guarantor-evidence"}
    api_error(verifier, "verify_guarantor_assignment", {
        **review, "legal_name": {"single": "Synthetic Different Person"},
    }, status=409, code="action_held", key="synthetic-guarantor-wrong-identity")
    review["contact"] = {"kind": "email", "address": "synthetic.verified-but-existing@registry.test"}
    verification = api_ok(verifier, "verify_guarantor_assignment", review, key="synthetic-known-guarantor-verification")
    assert api_ok(verifier, "verify_guarantor_assignment", review, key="synthetic-known-guarantor-verification") == verification
    api_error(registrar, "verify_guarantor_assignment", review, status=403, code="permission_denied",
              key="synthetic-guarantor-verifier-denied")

    values = {"relationship": "parent",
              "existing_guarantor": {"party_id": parent_party, "evidence_ref": verification["evidence_ref"],
                                     "contact": review["contact"]}}
    command = fact_request(selection, dependent["revision"], "guarantor_assignment", "2025-06-01", values=values)
    command_for_wrong_patient = fact_request(
        old_selection, old_record["revision"], "guarantor_assignment", "2025-06-01",
        action="revise", fact_id=previous_assignment["version_id"], values=values,
    )
    api_error(registrar, "change_patient_fact", command_for_wrong_patient,
              status=409, code="action_held", key="synthetic-known-guarantor-other-patient")
    api_error(registrar, "change_patient_fact", {**command, "effective_on": "2025-06-02"},
              status=409, code="action_held", key="synthetic-known-guarantor-other-date")
    withheld_contact = {"relationship": "parent", "existing_guarantor": {
        "party_id": parent_party, "evidence_ref": verification["evidence_ref"],
    }}
    api_error(registrar, "change_patient_fact", {**command, "values": withheld_contact},
              status=409, code="action_held", key="synthetic-known-guarantor-altered-contact")
    saved = api_ok(registrar, "change_patient_fact", command, key="synthetic-known-guarantor-assignment")
    replay = api_ok(registrar, "change_patient_fact", command, key="synthetic-known-guarantor-assignment")
    assert replay == {"patient_id": saved["patient_id"], "revision": saved["revision"]}
    assert saved["fact"]["party_id"] == parent_party
    assert "account_ref" not in saved["fact"]
    assert api_ok(registrar, "read_patient", selection)["guarantor"] == {
        "party_id": parent_party, "relationship": "parent",
    }
    assert api_ok(registrar, "read_patient", old_selection)["guarantor"]["relationship"] == "self"
    run_audit_fixture(manager, "inspect-existing-guarantor-assignment", patient_id=dependent["patient_id"])
    print("PASS: Named verification reuses an existing guarantor party and protected account")


def check_nonself_coverage(registrar, verifier, foreign, manager):
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    identity = {"practice_id": scope["practice_id"], "legal_name": {"single": "Synthetic Subscriber Dependent"},
                "birth_date": "2014-02-01"}
    match = api_ok(registrar, "search_candidates", identity)
    patient = api_ok(registrar, "register_patient", {
        **identity, **scope, "match_check": match["match_check"], "registration_mode": "new_party",
        "administrative_sex": "unknown",
    }, key="synthetic-subscriber-dependent")
    selection = {"practice_id": scope["practice_id"], "patient_id": patient["patient_id"]}
    subscriber = {"legal_name": {"single": "Synthetic Subscriber Parent"}, "birth_date": "1984-04-05",
                  "administrative_sex": "female"}
    review = {**selection, "expected_revision": patient["revision"], "subscriber": subscriber,
              "relationship": "child", "source_ref": "synthetic-subscriber-card-and-identity"}
    api_error(verifier, "verify_coverage_subscriber", {
        **review, "subscriber": {**subscriber, "party_id": "synthetic-nonpatient-party"},
    }, status=409, code="action_held", key="synthetic-foreign-subscriber")
    verified = api_ok(verifier, "verify_coverage_subscriber", review, key="synthetic-subscriber-verification")
    assert api_ok(verifier, "verify_coverage_subscriber", review, key="synthetic-subscriber-verification") == verified
    api_error(registrar, "verify_coverage_subscriber", review, status=403, code="permission_denied",
              key="synthetic-subscriber-verification-ungranted")
    evidence = verified["evidence_ref"]
    values = {"payer_party_id": SCOPE_PAYER, "member_id": "SYNTHETIC-PARENT-ORIGINAL", "priority": "primary",
              "subscriber": {**subscriber, "evidence_ref": evidence}, "relationship": "child"}
    proposed = fact_request(selection, patient["revision"], "coverage", "2025-01-01", values=values)
    for suffix, invalid in (
        ("forged", {**subscriber, "evidence_ref": "synthetic-unverified-reference"}),
        ("changed", {**values["subscriber"], "birth_date": "1984-04-06"}),
    ):
        api_error(registrar, "change_patient_fact", {**proposed, "values": {**values, "subscriber": invalid}},
                  status=409, code="action_held", key=f"synthetic-subscriber-{suffix}")
    released = api_ok(registrar, "change_patient_fact", proposed, key="synthetic-subscriber-coverage")
    original = released["fact"]
    assert original["values"]["subscriber"] == subscriber
    subscriber_party = original["values"]["subscriber_party_id"]
    assert subscriber_party != patient["party_id"]
    correction = fact_request(
        selection, released["revision"], "coverage", "2025-03-01", action="revise", fact_id=original["fact_id"],
        values={**values, "member_id": "SYNTHETIC-PARENT-CORRECTED", "subscriber": {"retain": True}},
    )
    corrected = api_ok(registrar, "change_patient_fact", correction, key="synthetic-subscriber-correction")["fact"]
    assert corrected["version_id"] != original["version_id"]
    assert corrected["values"]["subscriber_party_id"] == subscriber_party
    old, = api_ok(registrar, "read_patient", {**selection, "as_of": "2025-02-28"})["coverages"]
    current = api_ok(verifier, "read_patient", {**selection, "as_of": "2025-03-01", "include_history": True})
    assert old["version_id"] == original["version_id"] and old["values"]["member_id"] == "SYNTHETIC-PARENT-ORIGINAL"
    assert current["coverages"][0]["values"]["subscriber"] == subscriber
    assert current["coverages"][0]["values"]["member_id"] == "SYNTHETIC-PARENT-CORRECTED"
    assert {row["version_id"] for row in current["coverage_history"]} == {
        original["version_id"], corrected["version_id"],
    }
    api_error(foreign, "read_patient", selection, status=403, code="permission_denied")
    run_audit_fixture(manager, "inspect-subscriber-coverage", patient_id=patient["patient_id"])
    print("PASS: Verified nonpatient subscriber coverage preserves the original version and scoped subscriber facts")


def check_subscriber_reactivation(registrar, verifier, manager):
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    identity = {"practice_id": scope["practice_id"], "legal_name": {"single": "Synthetic Reactivation Dependent"},
                "birth_date": "2014-02-01"}
    match = api_ok(registrar, "search_candidates", identity)
    patient = api_ok(registrar, "register_patient", {
        **identity, **scope, "match_check": match["match_check"], "registration_mode": "new_party",
        "administrative_sex": "unknown",
    }, key="synthetic-reactivation-dependent")
    selection = {"practice_id": scope["practice_id"], "patient_id": patient["patient_id"]}
    subscriber = {"party_id": GUARANTOR, "legal_name": GUARANTOR_NAME,
                  "birth_date": SYNTHETIC_DOB, "administrative_sex": "unknown"}
    review = {**selection, "expected_revision": patient["revision"], "subscriber": subscriber,
              "relationship": "child", "source_ref": "synthetic-existing-subscriber-source"}
    initial = api_ok(verifier, "verify_coverage_subscriber", review, key="synthetic-coverage-original-proof")
    opened = api_ok(registrar, "change_patient_fact", fact_request(
        selection, patient["revision"], "coverage", "2025-01-01", values={
            "payer_party_id": SCOPE_PAYER, "member_id": "SYNTHETIC-EXISTING-SUBSCRIBER", "priority": "primary",
            "subscriber": {**subscriber, "evidence_ref": initial["evidence_ref"]}, "relationship": "child",
        },
    ), key="synthetic-coverage-existing-subscriber")
    original = opened["fact"]
    assert original["values"]["subscriber_party_id"] == GUARANTOR
    lineage = original["fact_id"]
    ended = api_ok(registrar, "change_patient_fact", fact_request(
        selection, opened["revision"], "coverage", "2025-03-01", action="deactivate", fact_id=lineage,
    ), key="synthetic-end-existing-subscriber")
    restore = fact_request(
        selection, ended["revision"], "coverage", "2025-04-01", action="reactivate", fact_id=lineage,
    )
    api_error(registrar, "change_patient_fact", restore, status=409, code="action_held",
              key="synthetic-restore-missing-evidence")
    api_error(registrar, "change_patient_fact", {**restore, "values": {
        "subscriber": {**subscriber, "evidence_ref": initial["evidence_ref"]},
    }}, status=409, code="action_held", key="synthetic-restore-stale-evidence")
    fresh = api_ok(verifier, "verify_coverage_subscriber", {
        **review, "expected_revision": ended["revision"], "source_ref": "synthetic-current-eligibility-evidence",
    }, key="synthetic-coverage-restoration-proof")
    verified = {**subscriber, "evidence_ref": fresh["evidence_ref"]}
    api_error(registrar, "change_patient_fact", {**restore, "values": {"subscriber": {"retain": True}}},
              status=409, code="action_held", key="synthetic-restore-with-retain")
    restored = api_ok(registrar, "change_patient_fact", {**restore, "values": {"subscriber": verified}},
                      key="synthetic-restore-existing-subscriber")
    assert restored["fact"]["fact_id"] == lineage
    assert restored["fact"]["values"] == original["values"]
    for day, version in (("2025-02-28", original["version_id"]), ("2025-03-01", None),
                         ("2025-03-31", None), ("2025-04-01", restored["fact"]["version_id"])):
        readback = api_ok(registrar, "read_patient", {**selection, "as_of": day})
        assert [row["version_id"] for row in readback["coverages"]] == ([version] if version else [])
    run_audit_fixture(manager, "inspect-subscriber-reactivation", patient_id=patient["patient_id"])
    print("PASS: Existing subscriber coverage restored with fresh verification and preserved dated history")


def check_bound_patient(registrar, other_staff, setup_only, manager, desk_only, office_staff, sites_path):
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    search = {
        "practice_id": scope["practice_id"],
        "legal_name": {"single": "Synthetic Bound Registry Patient"},
        "birth_date": SYNTHETIC_DOB,
    }
    for session in (other_staff, setup_only):
        api_error(session, "search_candidates", search, status=403, code="permission_denied")
    results = api_ok(registrar, "search_candidates", search)
    assert results["items"] == [] and results["match_check"]
    created = api_ok(
        registrar, "register_patient",
        {**search, "office_id": scope["office_id"], "match_check": results["match_check"],
         "administrative_sex": "unknown", "registration_mode": "new_party"},
        key="synthetic-bound-practice-registration",
    )
    read = {"practice_id": scope["practice_id"], "patient_id": created["patient_id"]}
    assert api_ok(registrar, "read_patient", read)["legal_name"] == search["legal_name"]
    for session in (other_staff, setup_only):
        api_error(session, "read_patient", read, status=403, code="permission_denied")
    print("PASS: A separately granted registrar can register in the migrated practice; both other actors are denied")
    run_audit_fixture(manager, "seed-staff-parent-booking", patient_id=created["patient_id"])
    assert api_ok(registrar, "read_patient", read)["guarantor"] == {
        "party_id": "synthetic-registered-practice-actor", "relationship": "parent",
    }
    check_bound_sessions(
        registrar, other_staff, setup_only, manager, desk_only, office_staff,
        scope, created["patient_id"], sites_path,
    )
    check_alf_registration(registrar, other_staff, setup_only, manager, desk_only, scope, created["patient_id"])
    print("PASS: A staff parent books a routine session under the ordinary scheduling grant")


def check_bound_sessions(registrar, other_staff, setup_only, manager, desk_only, office_staff, scope, patient_id, sites_path):
    day = "2026-12-10"
    location_request = {**scope, "day": day}
    operations = {"practice_id": scope["practice_id"], "office_id": scope["office_id"]}
    for refused in (setup_only, desk_only, other_staff):
        api_error(refused, "list_sessions", location_request, status=403, code="permission_denied")
    other_search = {"practice_id": PRACTICE_B, "legal_name": {"single": "Synthetic Foreign Practice Patient"},
                    "birth_date": SYNTHETIC_DOB}
    other_match = api_ok(other_staff, "search_candidates", other_search)
    other_patient = api_ok(
        other_staff, "register_patient",
        {**other_search, "office_id": OFFICE_B, "match_check": other_match["match_check"],
         "administrative_sex": "unknown", "registration_mode": "new_party"},
        key="synthetic-foreign-practice-registration",
    )
    initial = api_ok(registrar, "list_sessions", location_request)
    locations = {row["kind"]: row["location_id"] for row in initial["locations"]}
    assert len(initial["locations"]) == 2 and set(locations) == {"clinic", "alf"} and not initial["sessions"]
    primary_clinic, = [row for row in initial["locations"] if row["kind"] == "clinic"]
    assert primary_clinic["label"] == SCOPE_OFFICE and primary_clinic["location_id"] != "clinic"
    other_scope = {"practice_id": PRACTICE_B, "office_id": OFFICE_B}
    other_sessions = api_ok(other_staff, "list_sessions", {**other_scope, "day": day})
    assert primary_clinic["location_id"] not in {row["location_id"] for row in other_sessions["locations"]}
    assert {row["provider_id"] for row in other_sessions["providers"]} == {"synthetic-other-clinician"}
    api_error(other_staff, "book_session",
              {**other_scope, "provider_id": "synthetic-other-clinician",
               "location_id": primary_clinic["location_id"], "patient_id": other_patient["patient_id"],
               "mode": "in-person", "day": day, "time": "09:10"},
              status=404, code="not_found")
    for index, (kind, mode) in enumerate((
        ("clinic", "in-person"), ("clinic", "telemedicine"),
        ("alf", "in-person"), ("alf", "telemedicine"),
    )):
        request = {**operations, "provider_id": RENDERER, "patient_id": patient_id, "location_id": locations[kind],
                   "mode": mode, "day": day, "time": f"{9 + index:02d}:10"}
        if index == 0:
            assert initial["providers"] == [{"provider_id": RENDERER, "label": "Synthetic Visit Clinician"}]
            assert RENDERER not in {row["provider_id"] for row in other_sessions["providers"]}
            no_provider = {k: v for k, v in request.items() if k != "provider_id"}
            api_error(registrar, "book_session", no_provider, status=400, code="invalid_request")
            for invalid in ("synthetic-other-clinician", "synthetic-registered-practice-roster", RENDERER.upper()):
                api_error(registrar, "book_session", {**request, "provider_id": invalid},
                          status=404, code="not_found")
            assert not api_ok(registrar, "list_sessions", location_request)["sessions"]
            historical = {**no_provider, "day": "2025-01-11"}
            old = seed_legacy_scoped_session(registrar, historical, "15:30", sites_path)
            previous, = api_ok(registrar, "list_sessions", {**operations, "day": historical["day"]})["sessions"]
            assert previous["appointment_id"] == old and previous["provider_id"] is None
            legacy_slot = request["time"] + "-07:00"
            legacy_reference = seed_legacy_scoped_session(registrar, request, legacy_slot, sites_path)
            seed_legacy_scoped_session(
                registrar, request, legacy_slot, sites_path, office="synthetic-desk-other-office",
            )
        if index == 0:
            status, body = registrar.request(
                "POST", f"{REGISTRY_API}.book_session", {"request": request}, csrf=registrar.csrf,
            )
            assert status == 400 and body["message"]["code"] == "invalid_request"
            assert "result" not in body["message"]
        key = secrets.token_hex(16)
        visit = api_ok(registrar, "book_session", request, key=key)
        assert visit["patient_id"] == patient_id and visit["stage"] == "scheduled"
        if index == 0:
            assert visit["appointment_id"] == legacy_reference and visit["time"] == legacy_slot
        assert visit["location_kind"] == kind and visit["mode"] == mode
        assert api_ok(registrar, "book_session", {**request, "visit_type": "standard"}, key=key) == visit
        api_error(registrar, "book_session", {**request, "time": request["time"][:3] + "12"},
                  status=409, code="idempotency_conflict", key=key)
        assert api_ok(registrar, "book_session", request)["appointment_id"] == visit["appointment_id"]
        appointment = visit["appointment_id"]
        transition = {**operations, "appointment_id": appointment, "stage": "scheduled"}
        if index == 0:
            api_error(registrar, "book_session", {**request, "time": request["time"] + "+00:00"},
                      status=400, code="invalid_request")
            scheduled = api_ok(registrar, "list_sessions", location_request)["sessions"]
            assert [row["appointment_id"] for row in scheduled] == [appointment]
            collision_request = {**request, "day": (date.fromisoformat(day) + timedelta(days=1)).isoformat()}
            historical = {
                seed_legacy_scoped_session(registrar, collision_request, request["time"] + offset, sites_path)
                for offset in ("-07:00", "+00:00")
            }
            api_error(registrar, "book_session", collision_request, status=409, code="session_conflict")
            collision_day = {**scope, "day": collision_request["day"]}
            saved_ids = {row["appointment_id"] for row in api_ok(registrar, "list_sessions", collision_day)["sessions"]}
            assert saved_ids == historical
            print("PASS: A canonical retry ignored the other office and refused two local aliases")
            api_error(registrar, "book_session", {**request, "location_id": "alf-not-registered"}, status=404, code="not_found")
            api_error(registrar, "book_session", {**request, "patient_id": other_patient["patient_id"]},
                      status=404, code="not_found")
            api_error(other_staff, "advance_session", transition, status=403, code="permission_denied")
            api_error(other_staff, "advance_session", {**transition, "practice_id": PRACTICE_B, "office_id": OFFICE_B},
                      status=404, code="not_found")
            raw = f"/api/resource/{quote('OpenPractice Desk Appointment', safe='')}/{appointment}"
            check_status("raw scoped visit denied", manager.request("GET", raw)[0], (403, 404))
            filters = quote(json.dumps([["name", "=", appointment]]))
            status, body = manager.request("GET", raw.rsplit("/", 1)[0] + "?filters=" + filters)
            check_status("native appointment list", status, 200)
            assert body.get("data") == [], "Scoped appointment appeared in the native resource list."
            legacy = "/api/method/open_practice.frappe_session_desk.request"
            status, listing = desk_only.request("GET", legacy + "?route=/api/appointments")
            check_status("legacy desk listing", status, 200)
            assert appointment not in json.dumps(listing)
            status, _ = desk_only.request("POST", legacy, {
                "route": f"/api/appointments/{appointment}/advance", "values": {"stage": "scheduled"},
            }, csrf=desk_only.csrf)
            check_status("legacy desk cannot advance a scoped visit", status, 404)
        for current, expected in zip(
            ("scheduled", "available", "ready", "started", "ended"),
            ("available", "ready", "started", "ended", "wrapped"),
        ):
            transition["stage"] = current
            if current == "ended":
                api_error(registrar, "advance_session", transition, status=400, code="chart_confirmation_required")
                transition["chart_complete"] = True
            if index == 0 and current == "ended":
                result = check_concurrent_session_writes(registrar, office_staff, request, transition, sites_path)
            else:
                result = api_ok(registrar, "advance_session", transition)
            assert result["stage"] == expected and result["patient_id"] == patient_id
            assert result["ready_for_billing"] == (expected == "wrapped")
        final = api_ok(registrar, "list_sessions", location_request)
        saved = next(row for row in final["sessions"] if row["appointment_id"] == appointment)
        assert saved["stage"] == "wrapped" and saved["patient_id"] == patient_id
        replay = api_ok(registrar, "book_session", request, key=key)
        assert replay["appointment_id"] == appointment and replay["stage"] == "wrapped"
        assert saved["provider_id"] == visit["provider_id"] == RENDERER
        assert saved["location_id"] == locations[kind] and saved["location_kind"] == kind
        assert "legal_name" not in saved and "birth_date" not in saved
    print("PASS: Booking keys rejected a changed minute in all four modes and replayed the wrapped appointment")
    print("PASS: The setup clinic and registered ALF were bookable in both modes with scoped reads and writes")


def seed_legacy_scoped_session(registrar, request, slot, sites_path, *, office=None):
    import frappe

    from open_practice.session_desk import _event

    scoped_office = office or request["office_id"]
    key = [request[field] for field in ("patient_id", "location_id", "mode", "day")]
    reference = "visit-" + hashlib.sha256(json.dumps([request["practice_id"], scoped_office, *key, slot]).encode()).hexdigest()
    frappe.init(site=registrar.site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        require_disposable_site(frappe)
        if office:
            insert_fixture(frappe, "Registry Office", office, practice=request["practice_id"], active=1)
        insert_fixture(
            frappe, "OpenPractice Desk Appointment", reference,
            registry_practice=request["practice_id"], registry_office=scoped_office,
            registry_patient=request["patient_id"], location=request["location_id"],
            registry_provider=request.get("provider_id"),
            mode=request["mode"], day=request["day"], slot=slot, visit_type="standard", roster="[]",
            staffing_windows="[]", events=json.dumps([{**_event("scheduled"), "recorded_by": REGISTRAR}]),
        )
        if office:
            verify_appointment_minute_indexes(frappe, request)
        frappe.db.commit()
    finally:
        frappe.destroy()
    return reference


def verify_appointment_minute_indexes(frappe, request):
    common = {"location": request["location_id"], "mode": request["mode"], "day": request["day"],
              "slot": ["like", f"{request['time']}%"]}
    filters_by_index = (
        ("desk_appointment_scoped_minute", {
            **common, "registry_practice": request["practice_id"], "registry_office": request["office_id"],
            "registry_patient": request["patient_id"],
        }),
        ("desk_appointment_legacy_minute", {
            **common, "registry_practice": ["is", "not set"], "patient": "demo-01",
        }),
    )
    for index, filters in filters_by_index:
        query, params = frappe.qb.get_query(
            table="OpenPractice Desk Appointment", fields=["name", "slot"], filters=filters, for_update=True,
        ).walk()
        plan = frappe.db.sql(f"EXPLAIN {query}", params, as_dict=True)
        assert any(index in (step.possible_keys or "").split(",") for step in plan), index
    print("PASS: MariaDB EXPLAIN recognizes both scoped minute lookup indexes")


def concurrent_session_requests(frappe, sessions, operation, payload):
    # Each request must pass preflight before either writer can proceed.
    practice = payload["practice_id"]
    key = secrets.token_hex(16) if operation == "book_session" else None
    assert frappe.db.get_value("Registry Practice", practice, "name", for_update=True) == practice
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            pending = [
                pool.submit(session.request, "POST", f"{REGISTRY_API}.{operation}",
                            {"request": payload}, csrf=session.csrf, idempotency_key=key)
                for session in sessions
            ]
            _wait_for_practice_locks(frappe, practice)
        finally:
            frappe.db.rollback()
        return [request.result() for request in pending]


def check_concurrent_billing_prepare(frappe, registrar, retry, selected):
    sessions = (registrar, retry)
    operation = "prepare_mock_billing"
    responses = concurrent_session_requests(frappe, sessions, operation, selected)
    first, second = [
        checked_api_result(session, operation, status, body)
        for session, (status, body) in zip(sessions, responses, strict=True)
    ]
    assert len({body["message"]["request_id"] for _, body in responses}) == 2
    assert first == second and first["billing_case_id"]
    return first


def check_concurrent_session_writes(registrar, office_staff, booking, transition, sites_path):
    import frappe

    from open_practice.registry import audit

    practice = transition["practice_id"]
    appointment = transition["appointment_id"]
    office_roster = "synthetic-registered-practice-reader"
    grant = "synthetic-concurrent-session-wrap"
    frappe.init(site=registrar.site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        require_disposable_site(frappe)
        insert_fixture(frappe, "Registry Staff Grant", grant, roster_binding=office_roster, role=ROLE,
                       capability="session.schedule", office=transition["office_id"], active=1)
        frappe.db.commit()
        try:
            actors = (
                (registrar, REGISTRAR, "synthetic-registered-practice-roster"),
                (office_staff, OFFICE_REGISTRAR, office_roster),
            )
            fresh = {**booking, "time": "09:11"}
            writers = tuple(session for session, _, _ in actors)
            bookings = concurrent_session_requests(frappe, writers, "book_session", fresh)
            statuses = [status for status, _ in bookings]
            assert statuses == [200, 200], statuses
            first, second = [body["message"]["result"] for _, body in bookings]
            assert first == second and first["time"] == fresh["time"] and first["stage"] == "scheduled"
            scheduled = frappe.db.get_value("OpenPractice Desk Appointment", first["appointment_id"], "events")
            assert [event["stage"] for event in json.loads(scheduled)] == ["scheduled"]
            print("PASS: Both schedulers received the same new appointment and one scheduled event")

            responses = concurrent_session_requests(frappe, writers, "advance_session", transition)
            assert sorted(status for status, _ in responses) == [200, 409]
            winner = next(index for index, (status, _) in enumerate(responses) if status == 200)
            _, user, roster = actors[winner]
            approved = responses[winner][1]["message"]
            refused = responses[1 - winner][1]["message"]
            assert refused["code"] == "session_conflict"
            # A repeat also refuses without changing the recorded wrap-up.
            api_error(registrar, "advance_session", transition, status=409, code="session_conflict")
            persisted = json.loads(frappe.db.get_value("OpenPractice Desk Appointment", appointment, "events"))
            assert [event["stage"] for event in persisted] == [
                "scheduled", "available", "ready", "started", "ended", "wrapped",
            ]
            assert persisted[-1]["recorded_by"] == user and persisted[-1]["at"]
            events = [
                json.loads(event.metadata) if isinstance(event.metadata, str) else event.metadata
                for event in frappe.get_all("Registry Audit Event", filters={"practice": practice}, fields=["metadata"])
            ]
            changes = [event for event in events if event["action"] == "advance_session" and appointment in event["subjects"]]
            assert len(changes) == 5
            wrap, = [event for event in changes if event["request_id"] == approved["request_id"]]
            result = approved["result"]
            assert wrap["actor_id"] == roster
            assert audit._decrypt_value(practice, wrap["values"]["before"])["ready_for_billing"] is False
            assert audit._decrypt_value(practice, wrap["values"]["after"]) == result
            audit.verify_practice(practice)
        finally:
            frappe.db.rollback()
            frappe.db.delete("Registry Staff Grant", {"name": grant})
            frappe.db.commit()
    finally:
        frappe.destroy()
    print("PASS: Both schedulers reached wrap-up together; one billing-ready event and its actor survived retries")
    return result


def check_alf_registration(registrar, other_staff, setup_only, manager, desk_only, scope, patient_id):
    request = {**scope, "label": "Synthetic Workflow ALF", "address": "1 Synthetic Avenue, Denver, CO",
               "contract_status": "unknown"}
    for refused in (setup_only, desk_only, other_staff):
        api_error(refused, "register_alf_location", request, status=403, code="permission_denied")
    assert api_ok(registrar, "list_alf_locations", scope)["locations"] == []
    api_error(registrar, "register_alf_location", {**request, "address": ""}, status=400, code="invalid_request")
    api_error(registrar, "register_alf_location", {**request, "contract_status": "preferred"},
              status=400, code="invalid_request")
    registered = api_ok(registrar, "register_alf_location", request)
    location = registered["location_id"]
    assert registered == {"location_id": location, "label": request["label"], "address": request["address"],
                          "contract_status": "unknown", "revision": 1}
    assert api_ok(registrar, "register_alf_location", {**request, "label": " synthetic  workflow alf "}) == registered
    api_error(registrar, "register_alf_location", {**request, "contract_status": "contracted"},
              status=409, code="location_exists")
    update = {**scope, "location_id": location, "contract_status": "contracted", "expected_revision": 1}
    other_scope = {"practice_id": PRACTICE_B, "office_id": OFFICE_B}
    api_error(other_staff, "set_alf_agreement", {**update, **other_scope}, status=404, code="not_found")
    assert api_ok(other_staff, "list_alf_locations", other_scope)["locations"] == []
    raw = f"/api/resource/{quote('Registry Session Location', safe='')}/{location}"
    check_status("raw ALF location denied", manager.request("GET", raw)[0], (403, 404))
    visit = {**scope, "provider_id": RENDERER, "patient_id": patient_id, "location_id": location, "day": "2026-12-11",
             "time": "09:10", "mode": "in-person"}
    original = api_ok(registrar, "book_session", visit)
    revised = api_ok(registrar, "set_alf_agreement", update)
    assert revised == {**registered, "contract_status": "contracted", "revision": 2}
    assert api_ok(registrar, "set_alf_agreement", update) == revised
    api_error(registrar, "set_alf_agreement", {**update, "contract_status": "no_contract"},
              status=409, code="stale_revision")
    assert api_ok(registrar, "list_alf_locations", scope)["locations"] == [revised]
    assert api_ok(registrar, "book_session", visit) == original
    remote = api_ok(registrar, "book_session", {**visit, "mode": "telemedicine", "time": "10:10"})
    assert remote["location_id"] == original["location_id"] == location
    assert original["location_kind"] == remote["location_kind"] == "alf"
    assert original["mode"] == "in-person" and remote["mode"] == "telemedicine"
    api_error(other_staff, "book_session", {**visit, **other_scope}, status=404, code="not_found")
    run_audit_fixture(manager, "inspect-alf-registration:" + location)
    print("PASS: Office-scoped ALF registration, agreement audit, and stable in-person and telemedicine bookings")


def check_registry_api(registrar, other_staff, manager, setup_only, guest, office_staff, site, sites_path):
    search = {
        "practice_id": PRACTICE_A,
        "legal_name": SYNTHETIC_NAME,
        "birth_date": SYNTHETIC_DOB,
    }
    first = api_ok(registrar, "search_candidates", search)
    assert first.get("items") == [], "Synthetic record already exists on a fresh bench."
    assert isinstance(first.get("match_check"), str) and first["match_check"], "No match check."

    create = {
        **search,
        "match_check": first["match_check"],
        "office_id": OFFICE_A,
        "administrative_sex": "unknown",
        "registration_mode": "new_party",
        "gender_identity": "synthetic-reported-identity",
        "pronouns": "synthetic-reported-pronouns",
    }
    nonpatient_search = {**search, "legal_name": {"single": "Synthetic Nonpatient Role"}}
    nonpatient_result = api_ok(registrar, "search_candidates", nonpatient_search)
    assert nonpatient_result["items"] == [], "Unreviewed party details were exposed."
    api_error(
        registrar, "register_patient",
        {**create, **nonpatient_search, "match_check": nonpatient_result["match_check"]},
        status=409, code="action_held", key="synthetic-nonpatient-hold",
    )

    key = "synthetic-registry-register-001"
    patient = api_ok(registrar, "register_patient", create, key=key)
    patient_id, revision = patient.get("patient_id"), patient.get("revision")
    assert isinstance(patient_id, str) and patient_id and revision, "Missing patient or revision."
    assert patient["legal_name"] == SYNTHETIC_NAME
    assert patient["birth_date"] == SYNTHETIC_DOB
    assert patient["administrative_sex"] == "unknown"
    assert patient["gender_identity"] != patient["pronouns"]
    replayed = api_ok(registrar, "register_patient", create, key=key)
    assert replayed == {"patient_id": patient_id, "revision": revision}, (
        "A registration retry exposed data beyond the opaque receipt."
    )
    api_error(
        registrar, "register_patient", {**create, "administrative_sex": "other"},
        status=409, code="idempotency_conflict", key=key,
    )
    api_error(
        registrar, "register_patient", create,
        status=409, code="refresh_search", key="synthetic-registry-register-002",
    )
    exact = api_ok(registrar, "search_candidates", {
        **search, "legal_name": {"single": "synthetic   ada E\u0301vidence"},
    })
    assert len(exact["items"]) == 1, "Canonical name and exact DOB did not match one record."
    near = api_ok(registrar, "search_candidates", {
        **search, "legal_name": {"single": "Synthetic Ada Evidence"},
    })
    assert near["items"] == [], "An accent-insensitive near match was disclosed."
    other_search = api_ok(other_staff, "search_candidates", {**search, "practice_id": PRACTICE_B})
    assert other_search["items"] == [], "Search leaked a patient across practices."

    selection = {"practice_id": PRACTICE_A, "patient_id": patient_id}
    result = api_ok(registrar, "read_patient", selection)
    assert result["revision"] == revision and result["legal_name"] == SYNTHETIC_NAME
    check_native_registry_permissions(registrar, manager, site, sites_path, result)
    api_error(
        other_staff, "read_patient", {**selection, "practice_id": PRACTICE_B},
        status=404, code="not_found",
    )
    api_error(
        registrar, "read_patient", {**selection, "patient_id": "synthetic-nonexistent-id"},
        status=404, code="not_found",
    )
    api_error(setup_only, "search_candidates", search, status=403, code="permission_denied")
    guest_status, guest_response = guest.request(
        "POST", f"{REGISTRY_API}.search_candidates", {"request": search}
    )
    check_status("guest denied by real registry API", guest_status, (401, 403))
    assert "Évidence" not in json.dumps(guest_response, ensure_ascii=False)

    change = {
        **selection,
        "expected_revision": revision,
        "changes": {"birth_date": SYNTHETIC_CORRECTED_DOB},
        "reason_code": "verified_correction",
    }
    api_error(
        registrar, "update_patient", {**change, "changes": {"diagnosis": "synthetic-not-allowed"}},
        status=400, code="invalid_request", key="synthetic-registry-invalid-001",
    )
    updated = api_ok(registrar, "update_patient", change, key="synthetic-registry-update-001")
    assert updated["revision"] != revision and updated["birth_date"] == SYNTHETIC_CORRECTED_DOB
    api_error(
        registrar, "update_patient", change,
        status=409, code="stale_revision", key="synthetic-registry-update-002",
    )
    after = api_ok(registrar, "read_patient", selection)
    assert after["birth_date"] == SYNTHETIC_CORRECTED_DOB
    assert after["revision"] == updated["revision"]

    resource = f"/api/resource/{quote('Registry Patient Role', safe='')}/{quote(patient_id, safe='')}"
    for session in (manager, registrar):
        status, _ = session.request("GET", resource)
        check_status("raw patient resource denied", status, (403, 404))
        status, _ = session.request("PUT", resource, {"birth_date": SYNTHETIC_DOB}, csrf=session.csrf)
        check_status("raw patient mutation denied", status, (403, 404))
    updated_search = api_ok(registrar, "search_candidates", {
        **search, "birth_date": SYNTHETIC_CORRECTED_DOB,
    })
    assert len(updated_search["items"]) == 1, "Updated birth date failed exact search."
    check_office_registration_boundary(office_staff)
    check_audit_boundary(registrar, manager, selection, updated)
    check_protected_audit_documents(site, sites_path, patient_id)
    check_dated_facts(registrar, other_staff, manager, setup_only, selection, updated["revision"])
    print("PASS: Actual registry RPCs, exact matching, scoped reads, idempotency and revisions")


def check_native_registry_permissions(registrar, manager, site, sites_path, patient):
    import frappe
    from open_practice.registry.audit import verify_practice

    form_path = "/api/method/frappe.desk.form.load.getdoc"
    report_path = "/api/method/frappe.desk.reportview.get"
    import_path = "/api/resource/Data%20Import"
    protected = (
        ("Registry Patient Role", patient["patient_id"], "gender_identity"),
        ("Registry Party", patient["party_id"], "birth_date"),
    )

    def storage_state():
        frappe.init(site=site, sites_path=str(Path(sites_path).resolve()))
        frappe.connect()
        try:
            require_disposable_site(frappe)
            role = frappe.db.get_value("Registry Patient Role", patient["patient_id"],
                                       ["revision_token", "gender_identity"])
            party = frappe.db.get_value("Registry Party", patient["party_id"],
                                        ["legal_name_json", "birth_date"])
            imports = frappe.db.count("Data Import", {"reference_doctype": ["in", [row[0] for row in protected]]})
            return role, party, imports, verify_practice(PRACTICE_A)
        finally:
            frappe.destroy()

    def report_query(doctype, name, field):
        return {
            "doctype": doctype, "fields": ["name", field],
            "filters": [["name", "=", name]], "limit_page_length": 1,
        }

    # Ordinary controls prove that the native routes are live and the
    # System Manager can use the same operations for a permitted DocType.
    control_name = "Synthetic Native Access Control"
    status, response = manager.request("POST", "/api/resource/Contact", {"first_name": control_name},
                                       csrf=manager.csrf)
    check_status("create ordinary native control", status, (200, 201))
    control_id = response["data"]["name"]
    status, response = manager.request("POST", form_path, {"doctype": "Contact", "name": control_id},
                                       csrf=manager.csrf)
    check_status("native Desk control", status, 200)
    assert any(doc.get("first_name") == control_name for doc in response.get("docs", []))
    status, response = manager.request("POST", report_path, report_query("Contact", control_id, "first_name"),
                                       csrf=manager.csrf)
    check_status("native report control", status, 200)
    assert control_name in json.dumps(response)
    status, response = manager.request("POST", import_path, {
        "reference_doctype": "Contact", "import_type": "Update Existing Records",
    }, csrf=manager.csrf)
    check_status("native import draft control", status, (200, 201))
    assert response.get("data", {}).get("reference_doctype") == "Contact"

    original = storage_state()
    assert original[0] and original[1] and original[2] == 0
    for session in (registrar, manager):
        for doctype, name, field in protected:
            for label, path, payload, expected in (
                ("Desk form", form_path, {"doctype": doctype, "name": name}, 403),
                ("report", report_path, report_query(doctype, name, field), 403),
                ("import draft", import_path, {
                    "reference_doctype": doctype, "import_type": "Update Existing Records",
                }, (403, 417)),
            ):
                status, response = session.request("POST", path, payload, csrf=session.csrf)
                check_status(f"protected native {label}", status, expected)
                assert response.get("exc_type") in {"PermissionError", "ValidationError"}
                if status == 417:
                    assert "Data Import is not allowed" in json.dumps(response)
                assert not response.get("docs") and not response.get("data")
                rendered = json.dumps(response, ensure_ascii=False)
                assert "Évidence" not in rendered and SYNTHETIC_DOB not in rendered
                assert patient["gender_identity"] not in rendered
    assert storage_state() == original, "Denied native requests changed registry data or its audit."
    print("PASS: Native Desk forms, reports and imports respect registry permissions and leave protected state intact.")


def check_dated_facts(registrar, other_staff, manager, setup_only, selection, revision):
    revision = check_contact_history(registrar, other_staff, setup_only, selection, revision)
    check_coverage_history(registrar, manager, selection, revision)
    run_audit_fixture(manager, "inspect-dated", patient_id=selection["patient_id"])
    print("PASS: Dated contact and coverage API, scoped reads, version history, and anchored audit")


def fact_request(selection, revision, kind, effective_on, *, action="create", **details):
    return {
        **selection,
        "expected_revision": revision,
        "fact_kind": kind,
        "action": action,
        "effective_on": effective_on,
        **details,
    }


def check_contact_history(registrar, other_staff, setup_only, selection, revision):
    first_phone = fact_request(
        selection, revision, "phone", "2025-01-01",
        values={"use": "mobile", "number": "+15550100001", "preferred": True},
    )
    for session, foreign_selection, status, code in (
        (setup_only, selection, 403, "permission_denied"),
        (other_staff, {**selection, "practice_id": PRACTICE_B}, 404, "not_found"),
    ):
        api_error(
            session, "change_patient_fact", {**first_phone, **foreign_selection},
            status=status, code=code, key="synthetic-dated-unauthorized",
        )
    api_error(
        registrar, "change_patient_fact",
        {**first_phone, "values": {**first_phone["values"], "diagnosis": "synthetic-refused"}},
        status=400, code="invalid_request", key="synthetic-dated-invalid",
    )
    first = api_ok(
        registrar, "change_patient_fact", first_phone, key="synthetic-dated-phone-001"
    )
    assert first["revision"] != revision
    assert first["fact"]["values"] == first_phone["values"]
    api_error(
        registrar, "change_patient_fact", first_phone,
        status=409, code="stale_revision", key="synthetic-dated-stale",
    )
    second_phone = fact_request(
        selection, first["revision"], "phone", "2025-01-10",
        values={"use": "mobile", "number": "+15550100002", "preferred": True},
    )
    second = api_ok(
        registrar, "change_patient_fact", second_phone, key="synthetic-dated-phone-002"
    )
    replay = api_ok(
        registrar, "change_patient_fact", second_phone, key="synthetic-dated-phone-002"
    )
    assert replay == {"patient_id": selection["patient_id"], "revision": second["revision"]}
    api_error(
        registrar, "change_patient_fact",
        {**second_phone, "values": {**second_phone["values"], "number": "+15550100003"}},
        status=409, code="idempotency_conflict", key="synthetic-dated-phone-002",
    )

    home = {
        "use": "home", "lines": ["1 Synthetic Old Road"], "city": "Synthetic",
        "region": "PR", "postal_code": "00000", "country": "US", "preferred": True,
    }
    old = api_ok(
        registrar, "change_patient_fact",
        fact_request(selection, second["revision"], "postal_address", "2025-02-01", values=home),
        key="synthetic-dated-address-001",
    )
    moved = api_ok(
        registrar, "change_patient_fact",
        fact_request(
            selection, old["revision"], "postal_address", "2025-03-01",
            action="revise", fact_id=old["fact"]["fact_id"],
            values={**home, "lines": ["2 Synthetic New Road"]},
        ),
        key="synthetic-dated-address-002",
    )
    assert moved["fact"]["fact_id"] == old["fact"]["fact_id"]
    assert moved["fact"]["version_id"] != old["fact"]["version_id"]

    email = api_ok(
        registrar, "change_patient_fact",
        fact_request(
            selection, moved["revision"], "email", "2025-01-01",
            values={"address": "synthetic.dated@example.invalid"},
        ),
        key="synthetic-dated-email-001",
    )
    email_id = email["fact"]["fact_id"]
    disabled = api_ok(
        registrar, "change_patient_fact",
        fact_request(
            selection, email["revision"], "email", "2025-04-01",
            action="deactivate", fact_id=email_id,
        ),
        key="synthetic-dated-email-002",
    )
    reenabled = api_ok(
        registrar, "change_patient_fact",
        fact_request(
            selection, disabled["revision"], "email", "2025-05-01",
            action="reactivate", fact_id=email_id,
        ),
        key="synthetic-dated-email-003",
    )
    assert disabled["fact"]["active"] is False and reenabled["fact"]["active"] is True

    before_preference = api_ok(registrar, "read_patient", {**selection, "as_of": "2025-01-09"})
    prior_phones = before_preference["contacts"]["phones"]
    assert len(prior_phones) == 1 and prior_phones[0]["values"]["preferred"] is True
    assert prior_phones[0]["version_id"] == first["fact"]["version_id"]
    before_move = api_ok(registrar, "read_patient", {**selection, "as_of": "2025-02-28"})
    assert [item["values"]["lines"] for item in before_move["contacts"]["postal_addresses"]] == [
        ["1 Synthetic Old Road"]
    ]
    stopped = api_ok(registrar, "read_patient", {**selection, "as_of": "2025-04-01"})
    assert stopped["contacts"]["emails"] == [], "Deactivated email remained effective."
    after = api_ok(
        registrar, "read_patient", {**selection, "as_of": "2025-05-01", "include_history": True}
    )
    assert after["facts_as_of"] == "2025-05-01"
    assert {
        item["values"]["number"]: item["values"]["preferred"]
        for item in after["contacts"]["phones"]
    } == {"+15550100001": False, "+15550100002": True}
    assert [item["values"]["lines"] for item in after["contacts"]["postal_addresses"]] == [
        ["2 Synthetic New Road"]
    ]
    assert after["contacts"]["emails"][0]["values"]["address"] == "synthetic.dated@example.invalid"
    history = {item["version_id"]: item for item in after["contacts"]["history"]}
    assert history[first["fact"]["version_id"]]["effective_through"] == "2025-01-09"
    assert history[old["fact"]["version_id"]]["effective_through"] == "2025-02-28"
    print("PASS: Contact history retained both prior effective periods")
    return after["revision"]


def check_coverage_history(registrar, manager, selection, revision):
    values = {
        "payer_party_id": SYNTHETIC_PAYER, "member_id": "synthetic-member-v1",
        "group_number": "synthetic-group", "subscriber": "self", "relationship": "self",
        "priority": "primary",
    }
    original = fact_request(
        selection, revision, "coverage", "2025-03-01",
        effective_through="2025-06-30", values=values,
    )
    run_audit_fixture(manager, "pause")
    try:
        api_error(
            registrar, "change_patient_fact", original,
            status=503, code="temporarily_unavailable", key="synthetic-coverage-outage",
        )
        api_error(
            registrar, "read_patient", {**selection, "as_of": "2025-03-01", "include_history": True},
            status=503, code="temporarily_unavailable",
        )
    finally:
        run_audit_fixture(manager, "restore")
    after_rollback = api_ok(registrar, "read_patient", {**selection, "as_of": "2025-03-01"})
    assert after_rollback["revision"] == revision and after_rollback["coverages"] == []
    primary = api_ok(
        registrar, "change_patient_fact", original, key="synthetic-coverage-primary"
    )
    overlap = api_error(
        registrar, "change_patient_fact",
        fact_request(
            selection, primary["revision"], "coverage", "2025-06-30",
            values={**values, "member_id": "synthetic-overlap"},
        ),
        status=409, code="coverage_overlap", key="synthetic-coverage-overlap",
    )
    assert overlap["conflict_fact_id"] == primary["fact"]["fact_id"]
    secondary = api_ok(
        registrar, "change_patient_fact",
        fact_request(
            selection, primary["revision"], "coverage", "2025-03-01",
            values={**values, "priority": "secondary", "member_id": "synthetic-secondary"},
        ),
        key="synthetic-coverage-secondary",
    )
    changed_values = {**values, "member_id": "synthetic-member-v2"}
    correction = fact_request(
        selection, secondary["revision"], "coverage", "2025-04-01",
        action="revise", fact_id=primary["fact"]["fact_id"],
        effective_through="2025-06-30", values=changed_values,
    )
    revised = api_ok(
        registrar, "change_patient_fact", correction, key="synthetic-coverage-revise"
    )
    retry = api_ok(
        registrar, "change_patient_fact", correction, key="synthetic-coverage-revise"
    )
    assert retry == {"patient_id": selection["patient_id"], "revision": revised["revision"]}
    assert revised["fact"]["fact_id"] == primary["fact"]["fact_id"]
    assert revised["fact"]["version_id"] != primary["fact"]["version_id"]

    prior = api_ok(registrar, "read_patient", {**selection, "as_of": "2025-03-31"})
    assert {
        item["values"]["priority"]: item["values"]["member_id"] for item in prior["coverages"]
    } == {"primary": "synthetic-member-v1", "secondary": "synthetic-secondary"}
    current = api_ok(
        registrar, "read_patient", {**selection, "as_of": "2025-04-01", "include_history": True}
    )
    assert {
        item["values"]["priority"]: item["values"]["member_id"] for item in current["coverages"]
    } == {"primary": "synthetic-member-v2", "secondary": "synthetic-secondary"}
    history = {item["version_id"]: item for item in current["coverage_history"]}
    prior_version = history[primary["fact"]["version_id"]]
    assert prior_version["values"]["member_id"] == "synthetic-member-v1"
    assert prior_version["effective_through"] == "2025-03-31"
    assert prior_version["recorded_effective_through"] == "2025-06-30"
    next_day = api_ok(registrar, "read_patient", {**selection, "as_of": "2025-07-01"})
    assert [item["values"]["priority"] for item in next_day["coverages"]] == ["secondary"]
    print("PASS: Coverage overlap and inclusive end dates matched the prior versions")

def check_office_registration_boundary(office_staff):
    for label, name, count in (
        ("visible", SYNTHETIC_NAME, 1),
        ("empty", {"single": "Synthetic Office Scope"}, 0),
    ):
        identity = {
            "practice_id": PRACTICE_A,
            "legal_name": name,
            "birth_date": SYNTHETIC_CORRECTED_DOB,
        }
        search = api_ok(office_staff, "search_candidates", identity)
        assert len(search["items"]) == count, "An office-scoped search did not return its permitted set."
        api_error(
            office_staff,
            "register_patient",
            {
                **identity,
                "office_id": OFFICE_A,
                "match_check": search["match_check"],
                "administrative_sex": "unknown",
                "registration_mode": "new_party",
                "distinct_reason_code": "identity_unconfirmed",
            },
            status=403,
            code="permission_denied",
            key=f"synthetic-office-registration-{label}",
        )


OWNER_CORRECTION_MAIL = {
    OWNER_CORRECTION_PARTY: "synthetic.corrected-owner@registry.test",
    OWNER_OTHER_PARTY: "synthetic.continuing-owner@registry.test",
}


def owner_error_fallback_fixture(frappe, action, review_id):
    from open_practice.registry import audit, owner_links, owner_notices, owner_reviews, privacy, reviews

    practice = frappe.db.get_value("Registry Practice", {"setup_source": FUTURE_SETUP}, "name")
    assert practice
    if action == "seed-owner-error-fallback":
        seed_staff_party(frappe, practice, OWNER_CORRECTION_PARTY, "Synthetic Temporary Co-owner")
        frappe.db.set_value("Registry Staff Grant", OWNER_ACCOUNTANT_GRANT, "active", 0)
        for party, address in OWNER_CORRECTION_MAIL.items():
            privacy.change({"practice_id": practice, "party_id": party}, action="create", effective_on="2025-01-01",
                           effective_through=None, fact_id=None, values={
                               "restrictions": ["alternate_channel_only"], "source_ref": "synthetic-owner-mail",
                               "alternate_channels": {"email": {"address": address}},
                           })
        frappe.db.commit()
        return

    link = frappe.db.get_value(owner_reviews.REVIEW, {"practice": practice, "name": review_id}, "owner_link")
    assert link
    recipients = frappe.get_all(owner_links.NOTICE, filters={
        "practice": practice, "owner_link": link, "event_kind": "owner_link_ended",
    }, pluck="recipient_roster")
    scope = {"practice": practice, "review": review_id}
    rows = frappe.get_all(owner_notices.WORK, filters=scope,
                          fields=["name", "recipient_party", "owner_roster", "status", "notice_event"])
    acknowledgements = frappe.get_all(reviews.NOTICE, filters={"practice": practice, "owner_review": review_id},
                                      fields=["owner_roster", "state"])
    if action == "inspect-held-owner-error":
        assert not recipients and not rows and not acknowledgements
        assert not frappe.db.exists(owner_links.ENDING, {"practice": practice, "owner_link": link})
        return
    assert sorted(recipients) == sorted([OWNER_SOLE_ROSTER, OWNER_ACCOUNTANT])
    ending, = frappe.get_all(owner_links.ENDING, filters={**scope, "owner_link": link},
                             fields=["recorded_actor", "reason_code"])
    assert ending.recorded_actor == OWNER_SOLE_ROSTER and ending.reason_code == "recorded_in_error"
    acknowledgement, = acknowledgements
    assert acknowledgement.owner_roster == OWNER_ACCOUNTANT and acknowledgement.state == "open"
    assert len(rows) == len(OWNER_CORRECTION_MAIL)
    assert {row.recipient_party for row in rows} == set(OWNER_CORRECTION_MAIL)
    attempts = [assert_fallback_owner_delivery(frappe, practice, row, review_id) for row in rows]
    assert len(set(attempts)) == len(rows)
    # Restore the continuing owner's missing-contact state for the later browser case.
    subject = {"practice_id": practice, "party_id": OWNER_OTHER_PARTY}
    instruction, = privacy.project(practice, OWNER_OTHER_PARTY, "2025-01-01")[0]
    privacy.change(subject, action="deactivate", effective_on="2025-02-01", effective_through=None,
                   fact_id=instruction["fact_id"], values=None)
    frappe.db.commit()
    audit.verify_practice(practice)


def assert_fallback_owner_delivery(frappe, practice, row, review_id):
    from open_practice.registry import audit, owner_notice_delivery, owner_notices
    from open_practice.registry.frappe_context import resolve_staff_actor

    assert row.owner_roster == OWNER_SOLE_ROSTER and row.status == "ready_for_delivery"
    destination = {"address": OWNER_CORRECTION_MAIL[row.recipient_party]}
    prepared = audit.read_event_after(practice, row.notice_event, action="prepare_owner_ending_notice",
                                      subjects=[row.name, row.recipient_party, review_id])
    assert prepared == {"template": "owner_link_corrected", "status": "ready_for_delivery",
                        "channel": "email", "destination": destination}
    sent = []

    def authorize():
        return resolve_staff_actor(REGISTRAR, practice_id=practice, capability=OWNER_WRITE, for_update=True)

    def deliver(parcel):
        sent.append(parcel)
        return owner_notice_delivery.DeliveryResult("delivered", "synthetic-receipt-" + parcel.attempt_id)

    for _ in range(2):
        outcome = owner_notice_delivery.dispatch(practice, row.name, authenticate=authorize, deliver=deliver,
                                                 request_id="synthetic-coowner-delivery")
        assert outcome["status"] == "delivered"
    parcel, = sent
    receipt = frappe.get_doc(owner_notices.WORK, row.name)
    assert receipt.attempt_id and receipt.status == "delivered"
    evidence = audit.read_event_after(practice, receipt.dispatch_event, action="finish_owner_notice_delivery",
                                      subjects=[row.name, row.recipient_party, review_id])
    assert evidence["attempt_id"] == receipt.attempt_id and evidence["status"] == "delivered"
    assert evidence["receipt_ref"] == "synthetic-receipt-" + receipt.attempt_id
    assert vars(parcel) == {"work_id": row.name, "attempt_id": receipt.attempt_id,
                            "template": "owner_link_corrected", "channel": "email", "destination": destination}
    return receipt.attempt_id


def assert_owner_notice_delivery(frappe, review_id):
    from open_practice.registry import audit, owner_notice_delivery, privacy
    from open_practice.registry.frappe_context import resolve_staff_actor

    practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
    rows = frappe.get_all("Registry Owner Notice Work", filters={"practice": practice, "review": review_id},
                          fields=["name", "recipient_party", "notice_event"])
    work = {row.recipient_party: row for row in rows}
    other = work[AUTHORITY_PARTY]
    missing = work[OWNER_MANAGER_PARTY]
    sent = []

    def authorize(user, capability):
        return lambda: resolve_staff_actor(user, practice_id=practice, capability=capability, for_update=True)

    def dispatch(notice, outcome, *, authorizer=None):
        def deliver(envelope):
            sent.append(envelope)
            return owner_notice_delivery.DeliveryResult(outcome, "synthetic-transport-receipt")

        return owner_notice_delivery.dispatch(
            practice, notice.name, authenticate=authorizer or authorize(OFFICE_REGISTRAR, OWNER_REVIEW),
            deliver=deliver, request_id="synthetic-owner-delivery",
        )

    try:
        dispatch(other, "delivered", authorizer=authorize(REGISTRAR, OWNER_WRITE))
    except Exception as error:
        from open_practice.registry.transport import ApiFault
        assert isinstance(error, ApiFault) and (error.status, error.code) == (404, "not_found")
        frappe.db.rollback()
    else:
        raise AssertionError("The proposer could access the decider's delivery.")
    assert sent == []

    checkpoint = audit._anchor_path(practice)
    withheld = checkpoint.with_name(checkpoint.name + ".notice-fixture-held")
    assert checkpoint.is_file() and not withheld.exists()
    checkpoint.rename(withheld)
    try:
        try:
            dispatch(other, "delivered")
        except audit.AuditUnavailable:
            assert sent == []
            assert frappe.db.get_value("Registry Owner Notice Work", other.name, "status") == "ready_for_delivery"
            frappe.db.rollback()
        else:
            raise AssertionError("Delivery proceeded without an anchored reservation.")
    finally:
        withheld.rename(checkpoint)

    original_policy, = privacy.project(practice, AUTHORITY_PARTY, "2025-01-31")[0]
    values = original_policy["values"]
    values["alternate_channels"]["postal_address"]["lines"] = ["Synthetic PO Box 678"]
    privacy.change({"practice_id": practice, "party_id": AUTHORITY_PARTY}, action="revise",
                   effective_on="2025-02-01", effective_through=None,
                   fact_id=original_policy["fact_id"], values=values)
    frappe.db.commit()
    authorizer = authorize(OFFICE_REGISTRAR, OWNER_REVIEW)
    reads = 0

    def change_destination_between_reservation_and_handoff():
        nonlocal reads
        actor = authorizer()
        reads += 1
        if reads == 2:
            values["alternate_channels"]["postal_address"]["lines"] = ["Synthetic PO Box 789"]
            privacy.change({"practice_id": practice, "party_id": AUTHORITY_PARTY}, action="revise",
                           effective_on="2025-03-01", effective_through=None,
                           fact_id=original_policy["fact_id"], values=values)
        return actor

    assert dispatch(other, "delivered", authorizer=change_destination_between_reservation_and_handoff)["status"] == "open"
    assert sent == []
    assert dispatch(other, "delivered")["status"] == "delivered"
    assert dispatch(other, "delivered")["status"] == "delivered"
    parcel, = sent
    assert parcel.template == "owner_link_corrected" and parcel.channel == "postal_mail"
    assert parcel.destination["lines"] == ["Synthetic PO Box 789"]
    assert parcel.work_id == other.name
    receipt = frappe.get_doc("Registry Owner Notice Work", other.name)
    evidence = audit.read_event_after(
        practice, receipt.dispatch_event, action="finish_owner_notice_delivery",
        subjects=[other.name, AUTHORITY_PARTY, review_id],
    )
    assert evidence["receipt_ref"] == "synthetic-transport-receipt"
    assert evidence["channel"] == "postal_mail" and evidence["attempt_id"] == parcel.attempt_id

    assert dispatch(missing, "delivered")["status"] == "open"
    assert sent == [parcel]
    privacy.change({"practice_id": practice, "party_id": OWNER_MANAGER_PARTY},
                   action="create", effective_on="2025-02-01", effective_through=None, fact_id=None,
                   values={"restrictions": ["alternate_channel_only"],
                           "alternate_channels": {"email": {"address": "synthetic-new-owner-channel@registry.test"}},
                           "source_ref": "synthetic-recorded-owner-channel"})
    frappe.db.commit()
    assert dispatch(missing, "undelivered")["status"] == "open"
    refused = sent[-1]
    assert refused.channel == "email" and refused.destination == {"address": "synthetic-new-owner-channel@registry.test"}
    assert dispatch(missing, "indeterminate")["status"] == "delivery_indeterminate"
    assert dispatch(missing, "delivered")["status"] == "delivery_indeterminate"
    assert len(sent) == 3 and sent[-1].attempt_id != refused.attempt_id
    audit.verify_practice(practice)


def assert_owner_notice_reconciliation(frappe, review_id):
    from open_practice.registry import audit, owner_notice_delivery
    from open_practice.registry.frappe_context import resolve_staff_actor

    practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
    work_id = frappe.db.get_value(
        "Registry Owner Notice Work",
        {"practice": practice, "review": review_id, "recipient_party": OWNER_MANAGER_PARTY}, "name",
    )
    frappe.db.rollback()
    lookups = []

    def authenticate():
        return resolve_staff_actor(OFFICE_REGISTRAR, practice_id=practice, capability=OWNER_REVIEW, for_update=True)

    def lookup(attempt):
        lookups.append(attempt)
        if len(lookups) == 1:
            return None
        return owner_notice_delivery.DeliveryResult("delivered", "synthetic-reconciled-receipt")

    def reconcile():
        return owner_notice_delivery.reconcile(
            practice, work_id, authenticate=authenticate, lookup=lookup, request_id="synthetic-notice-reconciliation",
        )

    assert reconcile()["status"] == "delivery_indeterminate"
    assert reconcile()["status"] == "delivered"
    assert reconcile()["status"] == "delivered"
    receipt = frappe.get_doc("Registry Owner Notice Work", work_id)
    assert lookups == [receipt.attempt_id, receipt.attempt_id]
    evidence = audit.read_event_after(
        practice, receipt.dispatch_event, action="finish_owner_notice_delivery",
        subjects=[receipt.name, OWNER_MANAGER_PARTY, review_id],
    )
    assert evidence["attempt_id"] == receipt.attempt_id and evidence["receipt_source"] == "reconciliation"
    assert evidence["receipt_ref"] == "synthetic-reconciled-receipt"
    audit.verify_practice(practice)


def verify_distinct_registration_audit(frappe, audit, patient_id, *, inactive_id=None):
    from open_practice.registry import same_person

    practice = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP}, "name")
    events = [json.loads(row.metadata) if isinstance(row.metadata, str) else row.metadata
              for row in frappe.get_all("Registry Audit Event", filters={"practice": practice},
                                        fields=["metadata"])]
    event, = [e for e in events if e["action"] == "register_patient" and patient_id in e["subjects"]]
    assert event["actor_id"] == "synthetic-registered-practice-roster"
    assert event["reason_code"] == "verified_distinct"
    if inactive_id is not None:
        original = frappe.get_doc("Registry Patient Role", inactive_id)
        created = frappe.get_doc("Registry Patient Role", patient_id)
        assert original.practice == created.practice == practice and original.party != created.party
        assert not original.active and created.active
        for role in (original, created):
            assert same_person.members(practice, role.party) == {role.party}
        original_events = [e for e in events if inactive_id in e["subjects"]]
        held, = [e for e in original_events if e["action"] == "hold_hard_delete"]
        deactivated, = [e for e in original_events if e["action"] == "deactivate_patient"]
        assert held["actor_id"] == deactivated["actor_id"] == event["actor_id"]
        assert held["sequence"] < deactivated["sequence"] < event["sequence"]
        assert held["reason_code"] == "linked_activity"
        assert deactivated["reason_code"] == "no_longer_a_patient"
        assert not frappe.db.exists("Registry Retirement Evidence", {"practice": practice, "patient": patient_id})
        prior = frappe.db.get_value("Registry Retirement Evidence", {"practice": practice, "patient": inactive_id},
                                    "lifetime_activity_json")
        report = json.loads(prior) if isinstance(prior, str) else prior
        assert report["ehr_historical_link"] == "present"
    audit.verify_practice(practice)


def seed_hard_delete_evidence(frappe, audit, action, patient_id):
    from open_practice.registry import hard_delete_policy
    from open_practice.registry.frappe_context import resolve_staff_actor

    bound = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP},
                                ["name", "primary_office"], as_dict=True, for_update=True)
    assert bound
    practice, office = bound.name, bound.primary_office
    proposer, confirmer = "synthetic-registered-practice-roster", "synthetic-registered-practice-reader"
    if action == "seed-hard-delete-grants":
        for roster in (proposer, confirmer):
            insert_fixture(frappe, "Registry Staff Grant", roster + "-hard-delete", roster_binding=roster,
                           capability="patient.identity.delete", role="registry_reviewer", office=office, active=1)
        return
    party = frappe.db.get_value("Registry Patient Role", {"practice": practice, "name": patient_id}, "party")
    assert party
    if action == "seed-historical-edge":
        insert_fixture(frappe, "Registry Same Person Edge", patient_id + "-prior-edge", practice=practice,
                       party_a=min(party, OWNER_MANAGER_PARTY), party_b=max(party, OWNER_MANAGER_PARTY),
                       opened_at=datetime(2024, 1, 1), ended_at=datetime(2024, 2, 1), signer=confirmer,
                       evidence_ref="synthetic-ended-edge")
    elif action == "close-fixture-identity-review":
        frappe.db.set_value("Registry Person Link Review", patient_id + "-pending-link", "state", "rejected")
    elif action == "seed-open-identity-review":
        actor = resolve_staff_actor(REGISTRAR, practice_id=practice, office_id=office,
                                    capability="patient.identity.delete", for_update=True)
        event = audit.record_event(actor, action="synthetic_pending_identity_review", request_id=action,
                                   subjects=[party, OWNER_MANAGER_PARTY])
        insert_fixture(frappe, "Registry Person Link Review", patient_id + "-pending-link", practice=practice,
                       kind="same_person_link", party_a=min(party, OWNER_MANAGER_PARTY),
                       party_b=max(party, OWNER_MANAGER_PARTY), proposer_roster=proposer, owner_roster=confirmer,
                       proposal_event=event, intent_digest="a" * 64, revision="b" * 32, due_at=datetime(2099, 1, 1),
                       state="pending", route="independent")
        audit.commit_and_anchor(practice)
    else:
        report = dict.fromkeys(hard_delete_policy.LIFETIME_SOURCES, "absent")
        report.update(FIXTURES["dependencies"]["lifetime_overrides"].get(action, {}))
        expiry = "expired_evidence" if action == "seed-expired-lifetime" else "valid_evidence"
        fields = {
            "source_ref": action, "valid_until": datetime.fromisoformat(FIXTURES["dates"][expiry]),
            "lifetime_activity_json": json.dumps(report), "claim_in_flight": int(action == "seed-conflicting-ledger"),
        }
        name = patient_id + "-delete-evidence"
        if frappe.db.exists("Registry Retirement Evidence", name):
            frappe.db.set_value("Registry Retirement Evidence", name, fields)
        else:
            insert_fixture(frappe, "Registry Retirement Evidence", name,
                           practice=practice, patient=patient_id, ehr_state="none", **fields)


def guarded_removal_fixture(frappe, audit, action, patient_id):
    from open_practice.registry.frappe_context import resolve_staff_actor

    bound = frappe.db.get_value("Registry Practice", {"setup_source": LEGACY_SETUP},
                               ["name", "primary_office"], as_dict=True, for_update=True)
    practice, office = bound.name, bound.primary_office
    kind, argument = action.split(":", 1)
    if kind == "seed-independent-guarantor":
        party = frappe.db.get_value("Registry Patient Role", {"practice": practice, "name": patient_id}, "party")
        child = frappe.db.get_value("Registry Patient Role", {"practice": practice, "name": argument}, "name")
        assert party and child and child != patient_id
        account = frappe.db.get_value("Registry Guarantor Account", {"practice": practice, "party": party},
                                      "name", for_update=True)
        contact = "synthetic-independent@registry.test"
        assert account
        frappe.db.set_value("Registry Guarantor Account", account, {"contact_kind": "email", "contact_value": contact})
        insert_fixture(frappe, "Registry Guarantor Assignment", patient_id + "-independent-assignment",
                       practice=practice, patient=child, guarantor_party=party, account_ref=account,
                       relationship="parent", effective_on="2025-01-01")
        actor = resolve_staff_actor(REGISTRAR, practice_id=practice, office_id=office,
                                    capability="patient.read", for_update=True)
        audit.record_event(actor, action="synthetic_independent_account", request_id="synthetic-removal-seed",
                           subjects=[account, party], after={"address": contact}, value_owner=account)
        audit.commit_and_anchor(practice)
        return

    party = argument
    assert not frappe.db.exists("Registry Patient Role", patient_id)
    assert not frappe.db.exists("Registry Contact Version", {"patient": patient_id})
    assert not frappe.db.exists("Registry Coverage Version", {"patient": patient_id})
    assert not frappe.db.exists("Registry Coverage Event", {"patient": patient_id})
    assert not frappe.db.exists("Registry Guarantor Assignment", {"patient": patient_id})
    assert not frappe.db.exists("Registry Retirement Evidence", {"patient": patient_id})
    account = frappe.db.get_value("Registry Guarantor Account", {"practice": practice, "party": party}, "name")
    assert bool(frappe.db.exists("Registry Party", party)) == bool(account)
    events = [json.loads(row.metadata) for row in frappe.get_all(
        "Registry Audit Event", filters={"practice": practice}, fields=["metadata"],
    )]
    tombstone, = [event for event in events if event["action"] == "tombstone_patient" and patient_id in event["subjects"]]
    redaction, = [event for event in events if event["event_id"] == tombstone["redaction_id"]]
    assert redaction["redactions"]
    for ref in redaction["redactions"]:
        assert not frappe.db.exists("Registry Audit Value", ref["value_id"])
        assert not frappe.db.exists("Registry Audit Key", ref["value_id"])
    if account:
        retained, = [event for event in events if account in event["subjects"]
                     and event["action"] == "synthetic_independent_account"]
        assert audit._decrypt_value(practice, retained["values"]["after"]) == {
            "address": "synthetic-independent@registry.test",
        }
    restored = audit.removal_record(practice, tombstone["event_id"])
    assert restored["tombstone"]["event_id"] == tombstone["event_id"]
    assert [row["event_id"] for row in restored["events"]] == [redaction["event_id"], tombstone["event_id"]]
    assert "synthetic-patient-only@registry.test" not in json.dumps(restored)
    audit.verify_practice(practice)


def assert_sanctioned_redaction(frappe, audit):
    from open_practice.registry import patients
    from open_practice.registry.frappe_context import resolve_staff_actor

    practice = PRACTICE_A
    actor = resolve_staff_actor(REGISTRAR, practice_id=practice, office_id=OFFICE_A,
                                capability="patient.read", for_update=True)
    patient = patients.create_patient(practice, OFFICE_A, patients.parse_registration({
        "legal_name": {"single": "Synthetic Audit Redaction Patient"},
        "birth_date": SYNTHETIC_DOB, "administrative_sex": "unknown",
    }))
    patient_id, party = patient["patient_id"], patient["party_id"]
    contact = "synthetic-surviving-guarantor@registry.test"
    account = insert_fixture(frappe, "Registry Guarantor Account", "synthetic-redaction-guarantor-account",
                             practice=practice, party=party, contact_kind="email", contact_value=contact)
    patient_event = audit.record_event(actor, action="synthetic_patient_evidence", request_id="synthetic-redaction-seed",
                                       subjects=[patient_id, party], after={"patient_value": "synthetic to erase"},
                                       value_owner=patient_id)
    role_event = audit.record_event(actor, action="synthetic_guarantor_evidence", request_id="synthetic-redaction-seed",
                                    subjects=[account.name, party], after={"address": contact}, value_owner=account.name)
    audit.commit_and_anchor(practice)
    original_head = audit.verify_practice(practice)
    original_event = frappe.db.get_value("Registry Audit Event", patient_event, "metadata")
    patient_ref = json.loads(original_event)["values"]["after"]
    role_ref = json.loads(frappe.db.get_value("Registry Audit Event", role_event, "metadata"))["values"]["after"]
    payload_id = patient_ref["value_id"]
    original_cipher = frappe.db.get_value("Registry Audit Value", payload_id, "ciphertext")

    def remove_fixture():
        frappe.db.delete("Registry Patient Role", {"practice": practice, "name": patient_id})
        return audit.redact_removed_patient(
            actor, patient_id, expected_values=[payload_id], request_id="synthetic-audited-removal",
        )

    frappe.db.savepoint("redaction_rollback")
    remove_fixture()
    assert not frappe.db.exists("Registry Patient Role", patient_id)
    assert not frappe.db.exists("Registry Audit Value", payload_id)
    assert not frappe.db.exists("Registry Audit Key", payload_id)
    frappe.db.rollback(save_point="redaction_rollback")
    assert frappe.db.exists("Registry Patient Role", patient_id)
    assert audit._decrypt_value(practice, patient_ref) == {"patient_value": "synthetic to erase"}
    assert audit.verify_practice(practice) == original_head

    receipt = remove_fixture()
    audit.commit_and_anchor(practice)
    assert audit.verify_practice(practice) == original_head + 2
    assert frappe.db.get_value("Registry Audit Event", patient_event, "metadata") == original_event
    assert frappe.db.get_value("Registry Guarantor Account", account.name, "party") == party
    assert audit._decrypt_value(practice, role_ref) == {"address": contact}
    tombstone = json.loads(frappe.db.get_value("Registry Audit Event", receipt["tombstone_id"], "metadata"))
    assert (tombstone["subjects"], tombstone["actor_id"], tombstone["reason_code"]) == (
        [patient_id], actor.roster_id, "recorded_in_error",
    )
    assert tombstone["values"] == {} and tombstone["backup_copies"] == "age_out_on_backup_schedule"
    assert contact not in json.dumps(tombstone)
    redaction = json.loads(frappe.db.get_value("Registry Audit Event", receipt["redaction_id"], "metadata"))
    assert redaction["actor_id"] == actor.roster_id and redaction["reason_code"] == "recorded_in_error"
    assert datetime.fromisoformat(redaction["occurred_at"].replace("Z", "+00:00")).utcoffset() == timedelta(0)
    assert redaction["redactions"] == [{
        "event_id": patient_event, "label": "after", "value_id": payload_id,
        "commitment": patient_ref["commitment"],
    }]
    assert tombstone["redaction_id"] == redaction["event_id"] and not redaction["values"]

    frappe.db.savepoint("redaction_restore")
    insert_fixture(frappe, "Registry Audit Value", payload_id, practice=practice, ciphertext=original_cipher)
    try:
        audit.verify_practice(practice)
    except audit.AuditUnavailable:
        pass
    else:
        raise AssertionError("The audit verifier accepted a restored patient ciphertext.")
    finally:
        frappe.db.rollback(save_point="redaction_restore")
    assert audit.verify_practice(practice) == original_head + 2


def run_audit_fixture(manager, action, *, patient_id=None):
    fixture_path = f"/api/method/{PROBE_MODULE}.audit_fixture"
    status, body = manager.request(
        "POST", fixture_path, {"action": action, "patient_id": patient_id}, csrf=manager.csrf,
    )
    check_status(f"disposable audit fixture {action}", status, 200)
    assert body.get("message", {}).get("passed") is True
    if action == "configure-browser-flu-billing":
        wait_for_billing_config()
    return body["message"]


def check_audit_boundary(registrar, manager, selection, updated):
    fixture_path = f"/api/method/{PROBE_MODULE}.audit_fixture"

    inspection = run_audit_fixture(manager, "inspect", patient_id=selection["patient_id"])
    assert inspection.get("inspected") is True
    status, _ = registrar.request(
        "POST", fixture_path, {"action": "inspect", "patient_id": selection["patient_id"]},
        csrf=registrar.csrf,
    )
    check_status("registrar cannot invoke audit inspector", status, 403)

    run_audit_fixture(manager, "pause")
    try:
        api_error(
            registrar, "read_patient", selection, status=503, code="temporarily_unavailable",
        )
        api_error(
            registrar,
            "update_patient",
            {
                **selection,
                "expected_revision": updated["revision"],
                "changes": {"birth_date": "1990-01-17"},
                "reason_code": "verified_correction",
            },
            status=503,
            code="temporarily_unavailable",
            key="synthetic-registry-audit-outage",
        )
    finally:
        run_audit_fixture(manager, "restore")

    after = api_ok(registrar, "read_patient", selection)
    assert after["revision"] == updated["revision"], "Audit outage committed a revision."
    assert after["birth_date"] == updated["birth_date"], "Audit outage committed a value."
    inspection = run_audit_fixture(manager, "inspect", patient_id=selection["patient_id"])
    assert inspection.get("inspected") is True
    print("PASS: The disposable inspector confirmed both requested audit checks")
    print("PASS: Attributable encrypted audit evidence, tamper detection and fail-closed API")

def check_audit_publication_retry(registrar, password, sites_path):
    """Exercise the committed but unconfirmed write through Frappe and MariaDB."""
    import frappe
    from frappe import app
    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    from open_practice.registry import audit, receipts

    old_name = FIXTURES["audit"]["before_preferred_name"]
    new_name = FIXTURES["audit"]["after_preferred_name"]
    identity = {
        "practice_id": PRACTICE_A, "legal_name": {"single": FIXTURES["audit"]["patient_name"]},
        "birth_date": SYNTHETIC_DOB,
    }
    match = api_ok(registrar, "search_candidates", identity)
    patient = api_ok(registrar, "register_patient", {
        **identity, "office_id": OFFICE_A, "match_check": match["match_check"],
        "registration_mode": "new_party", "administrative_sex": "unknown", "preferred_name": old_name,
    }, key="synthetic-register-audit-publication")
    patient_id = patient["patient_id"]
    sites_path = str(Path(sites_path).resolve())

    def saved_state():
        frappe.init(site=registrar.site, sites_path=sites_path)
        frappe.connect()
        try:
            require_disposable_site(frappe)
            _, events = audit_fixture_events(frappe)
            updates = []
            replays = []
            for event in events:
                if patient_id not in event["subjects"]:
                    continue
                if event["action"] == "update_patient":
                    before = audit._decrypt_value(PRACTICE_A, event["values"]["before"])
                    after = audit._decrypt_value(PRACTICE_A, event["values"]["after"])
                    updates.append((event["request_id"], event["actor_id"],
                                    before["preferred_name"], after["preferred_name"]))
                elif event["action"] == "replay_update_patient":
                    replays.append(event["actor_id"])
            try:
                head = audit.verify_practice(PRACTICE_A)
            except audit.AuditUnavailable as exc:
                assert str(exc) == "Registry audit trail differs from the independent anchor."
                head = None
            return {
                "patient": frappe.db.get_value("Registry Patient Role", patient_id,
                                               ["preferred_name", "revision_token"]),
                "receipts": frappe.get_all(receipts.TYPE, filters={"patient_id": patient_id},
                                           pluck="name", order_by="name"),
                "updates": updates, "replays": replays, "head": head,
                "anchor": audit._anchor_path(PRACTICE_A).read_bytes(),
            }
        finally:
            frappe.destroy()

    before = saved_state()
    assert before["head"] is not None and before["patient"] == (old_name, patient["revision"])
    assert len(before["receipts"]) == 1 and not before["updates"] and not before["replays"]
    command = {
        "practice_id": PRACTICE_A, "patient_id": patient_id, "expected_revision": patient["revision"],
        "changes": {"preferred_name": new_name},
    }
    key = "synthetic-update-audit-publication"
    # Use the real WSGI handler with the fault scoped to this process and one request.
    with patch.object(app, "_sites_path", sites_path), patch.object(app, "_site", None):
        interrupted = HttpSession(registrar.base_url, registrar.site, wsgi_client=Client(app.application, Response))
        interrupted.login(REGISTRAR, password)
        with patch.object(audit, "_append_checkpoint", side_effect=OSError("synthetic checkpoint publication")) as fault:
            status, response = interrupted.request(
                "POST", f"{REGISTRY_API}.update_patient", {"request": command},
                csrf=interrupted.csrf, idempotency_key=key,
            )
        fault.assert_called_once()
    check_status("unconfirmed registry write", status, 503)
    assert "no-store" in interrupted.last_headers.get("Cache-Control", "").lower()
    assert set(response) == {"message"}
    message = response["message"]
    assert message["request_id"] and message == {
        "status": "error", "code": "outcome_indeterminate", "request_id": message["request_id"],
    }

    pending = saved_state()
    assert pending["head"] is None and pending["anchor"] == before["anchor"]
    preferred_name, revision = pending["patient"]
    assert preferred_name == new_name and revision != patient["revision"]
    assert len(set(pending["receipts"]) - set(before["receipts"])) == 1
    assert pending["updates"] == [(message["request_id"], BINDING_A, old_name, new_name)]
    assert not pending["replays"]

    # The retry uses the running HTTPS service and the original authenticated actor.
    resumed = HttpSession(registrar.base_url, registrar.site)
    resumed.login(REGISTRAR, password)
    assert api_ok(resumed, "update_patient", command, key=key) == {"patient_id": patient_id, "revision": revision}
    api_error(resumed, "update_patient", {**command, "changes": {"preferred_name": old_name}},
              status=409, code="idempotency_conflict", key=key)
    reconciled = saved_state()
    assert reconciled["patient"] == pending["patient"] and reconciled["receipts"] == pending["receipts"]
    assert reconciled["updates"] == pending["updates"] and reconciled["replays"] == [BINDING_A]
    assert reconciled["head"] == before["head"] + 2 and reconciled["anchor"].startswith(before["anchor"])
    print("PASS: An unconfirmed audit write returned 503 and a same-key HTTPS retry anchored the original mutation once")
    return resumed


# Unlike generated numbers, named fixture accounts are recognizable after row removal.
FIXTURE_ACCOUNT_PREFIXES = (
    GUARANTOR_ACCOUNT, AUTHORITY_DEPENDENT + "-account", SAFE_GUARANTOR + "-account",
    BROWSER_REVIEW_GUARANTOR + "-account", LINK_RACE_PARTY + "-account", LINKED_GUARANTOR + "-account",
    "synthetic-paged-account-", "synthetic-staff-parent-account", "synthetic-redaction-guarantor-account",
)


def _account_digest(number):
    return hashlib.sha256(number.casefold().encode("ascii")).hexdigest()


def _registered_self_account(frappe, patient_id):
    # The primary browser registration explicitly accepted self after a parent.
    role = frappe.db.get_value("Registry Patient Role", patient_id, ["practice", "party", "self_account_ref"])
    if not role or not all(role) or not re.fullmatch(r"[0-9a-f]{32}", role[2]):
        raise AssertionError("Missing diagnostic self account reservation")
    practice, party, number = role
    issued = {"practice": practice, "party": party, "name": number}
    assigned = {
        "practice": practice, "patient": patient_id, "guarantor_party": party,
        "relationship": "self", "account_ref": number,
    }
    if not (frappe.db.exists("Registry Guarantor Account", issued)
            and frappe.db.exists("Registry Guarantor Assignment", assigned)):
        raise AssertionError("Missing diagnostic self account history")
    return practice, number


def _removed_accounts(audit, practice):
    # The standalone removal test deletes all three live rows before the log scan.
    # Use only account names from verified removal frames. Never decrypt audit values.
    with audit._open_anchor(audit._anchor_path(practice)) as stream:
        removals = audit._independent_frames(stream, practice)["removals"]
    numbers = {
        name for frame in removals.values() for doctype, name in frame["tombstone"]["removed_rows"]
        if doctype == "Registry Guarantor Account"
    }
    if not numbers:
        raise AssertionError("Missing diagnostic standalone account removal")
    return numbers


def diagnostic_account_digests(frappe, audit, patient_id):
    """Fingerprint the disposable site's reserved, issued and historical numbers off-browser."""
    require_disposable_site(frappe)
    if not isinstance(patient_id, str) or not patient_id:
        raise AssertionError("Missing diagnostic registration")
    practice, primary = _registered_self_account(frappe, patient_id)
    removed = _removed_accounts(audit, practice)
    reserved = frappe.get_all("Registry Patient Role", pluck="self_account_ref")
    issued = frappe.get_all("Registry Guarantor Account", pluck="name")
    assigned = frappe.get_all("Registry Guarantor Assignment", pluck="account_ref")
    if primary not in reserved or primary not in issued or primary not in assigned:
        raise AssertionError("Missing diagnostic self account history")

    digests = set()
    # Some legacy patient fixtures have no reservation. Issued and assigned numbers are mandatory.
    for number in {*filter(None, reserved), *issued, *assigned, *removed}:
        if isinstance(number, str) and number.casefold().startswith(FIXTURE_ACCOUNT_PREFIXES):
            continue
        if not isinstance(number, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", number):
            raise AssertionError("Unrecognized diagnostic account format")
        digests.add(_account_digest(number))
    return sorted(digests)


def require_account_digests(values):
    if not isinstance(values, list) or not values or any(
        not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value) for value in values
    ):
        raise AssertionError("Invalid diagnostic account fingerprints")
    return frozenset(values)


def _contains_account(folded, digests):
    if any(prefix in folded for prefix in FIXTURE_ACCOUNT_PREFIXES):
        return True
    # Check overlapping windows too, including tokens next to other hexadecimal text.
    return bool(digests) and any(
        _account_digest(match[1]) in digests for match in re.finditer(r"(?=([0-9a-f]{32}))", folded)
    )


class DiagnosticBrowser:
    """Observe every staff context, including Desk and pages opened after registration."""

    def __init__(self, browser):
        self.browser = browser
        self.messages = []
        self.urls = []
        self.unreadable = 0

    def new_context(self, **options):
        context = self.browser.new_context(**options)
        context.on("console", self._console)
        context.on("weberror", self._error)
        context.on("request", lambda request: self.urls.append(request.url))
        context.on("page", lambda page: page.on("framenavigated", lambda frame: self.urls.append(frame.url)))
        return context

    def _console(self, message):
        self.messages.append(message.text)
        for argument in message.args:
            try:
                self.messages.append(json.dumps(argument.json_value()))
            except Exception:
                # A discarded handle or circular object would otherwise leave a silent hole.
                self.unreadable += 1

    def _error(self, event):
        self.messages.extend([str(event.error), event.error.stack or ""])

    def check(self, patient_ids, *, account_digests):
        digests = require_account_digests(account_digests)
        check_diagnostic_text("Chromium console and page errors", "\n".join(self.messages), patient_ids,
                              account_digests=digests)
        check_diagnostic_text("Chromium request and navigation URLs", "\n".join(self.urls), patient_ids,
                              account_digests=digests)
        assert not self.unreadable, "Chromium emitted unreadable console arguments."


def require_browser_patient_ids(refs):
    """Expect registration plus the held, removed, dependent and distinct lifecycle roles."""
    if (len(refs) != 5 or any(not ref or ref.strip() != ref or len(ref.splitlines()) != 1 for ref in refs)
            or len({ref.casefold() for ref in refs}) != 5):
        raise AssertionError("Expected five distinct synthetic patient references")


def check_diagnostic_text(surface, content, patient_ids, *, audit_key=None, account_digests=frozenset()):
    if isinstance(patient_ids, str):
        patient_ids = (patient_ids,)
    assert patient_ids and all(ref.strip() for ref in patient_ids), "Missing diagnostic test patient ID"
    markers = {
        "seeded user surname": SEED_USER_FAMILY,
        "given name": BROWSER_PATIENT_GIVEN,
        "family name": BROWSER_PATIENT_FAMILY,
        "preferred name": BROWSER_PATIENT_PREFERRED,
        "birth date": BROWSER_PATIENT_BIRTH_DATE,
        "email address": BROWSER_PATIENT_EMAIL,
        "revised email address": BROWSER_PATIENT_REVISED_EMAIL,
        "original member ID": BROWSER_PATIENT_ORIGINAL_MEMBER_ID,
        "member ID": BROWSER_PATIENT_MEMBER_ID,
        "overlapping member ID": BROWSER_PATIENT_CONFLICT_MEMBER_ID,
        "scheduled member ID": BROWSER_PATIENT_SCHEDULED_MEMBER_ID,
        "future member ID": BROWSER_PATIENT_FUTURE_MEMBER_ID,
        "guarantor name": "Synthetic Browser Guarantor",
        "parent name": "Synthetic Browser Parent",
        "parent email": "synthetic-parent@registry.test",
        "guarantor email": "synthetic.guarantor-approved@registry.test",
        "revised guarantor email": "synthetic.guarantor-updated@registry.test",
        "alternate phone": "202-555-0130",
        "revised alternate phone": "202-555-0131",
        "subscriber name": "Synthetic Browser Subscriber",
        "subscriber member ID": "SYNTHETIC-NONSELF-BROWSER",
        "own member ID": "SYNTHETIC-OWN-FOR-BROWSER",
        "proposed member ID": "SYNTHETIC-STAFF-REVIEW-1234",
        "gender identity": "SYNTHETIC-STAFF-IDENTITY",
        "pronouns": "SYNTHETIC-STAFF-PRONOUNS",
        "roster preferred name": "Synthetic Staff Alias",
        "identity review name": BROWSER_REVIEW_NAME["single"],
        "duplicate patient name": BROWSER_DUPLICATE_NAME,
        "staying patient name": BROWSER_STAYING_NAME,
        "roster surname": "ROSTERTEST",
        "rehearsal surname": "DEMO-PATIENT",
        "coverage version surname": "VERSIONTEST",
        "guarantor surname": "FAMILYTEST",
        "survivor surname": "SURVIVORTEST",
        "revised roster surname": "REVISEDTEST",
        "vaccination roster surname": "VAXTEST",
        "roster address": "20 EXAMPLE AVE",
        "vaccination roster address": "25 QA AVENUE",
        "roster birth date": "1950-01-01",
        "837P roster birth date": "19500101",
        "guarantor roster birth date": "1985-02-14",
        "837P guarantor birth date": "19850214",
        "roster member ID": SYNTHETIC_ROSTER_MBI,
        "corrected roster member ID": SYNTHETIC_CORRECTED_MBI,
        "duplicate patient ID": BROWSER_DUPLICATE_RECORD,
        "staying patient ID": BROWSER_STAYING_RECORD,
        "booked duplicate name": BOOKED_DUPLICATE_NAME,
        "booked staying name": BOOKED_STAYING_NAME,
        "visit duplicate ID": VISIT_DUPLICATE,
        "visit staying ID": VISIT_STAYING,
        "visit duplicate name": "Synthetic Visit Duplicate",
        "visit staying name": "Synthetic Visit Staying",
        "booked duplicate ID": BOOKED_DUPLICATE,
        "booked staying ID": BOOKED_STAYING,
        "identity review patient ID": BROWSER_REVIEW_PATIENT,
        "lifecycle patient name": BROWSER_LIFECYCLE_PREFIX,
        "test password": os.environ.get("REGISTRY_TEST_PASSWORD"),
        "database root password": os.environ.get("REGISTRY_DB_ROOT_PASSWORD"),
        "audit key": audit_key,
    }
    # Check the raw text too. Form decoding turns an unescaped plus into a space.
    for _ in range(3):
        folded = content.casefold()
        # Cover the generated Colorado rows and local rehearsal IDs on every decoding pass.
        if re.search(r"9aa0aa0aa[0-9]{2}|synth[0-9]{5,6}", folded):
            raise AssertionError(f"{surface} exposed a synthetic generated member ID")
        if _contains_account(folded, account_digests):
            raise AssertionError(f"{surface} exposed a synthetic guarantor account")
        if any(ref.casefold() in folded for ref in patient_ids):
            raise AssertionError(f"{surface} exposed a synthetic patient ID")
        for label, marker in markers.items():
            if marker and marker.casefold() in folded:
                raise AssertionError(f"{surface} exposed a synthetic {label}")
        decoded = re.sub(r"\\(?:u00|x)([0-9a-fA-F]{2})", lambda m: chr(int(m[1], 16)), unquote_plus(content))
        if decoded == content:
            break
        content = decoded


def scan_diagnostics(sites_path, site, patient_ids, audit_key, http, proxy, records, *, account_digests):
    """Return counts of nonempty sources. A quiet error channel provides no sample."""
    digests = require_account_digests(account_digests)

    def checked(surface, content):
        check_diagnostic_text(surface, content, patient_ids, audit_key=audit_key, account_digests=digests)
        return int(bool(content.strip()))

    assert "/api/method/open_practice.registry.api.v1.register_patient" in http, (
        "Frappe HTTP log did not contain registration traffic"
    )
    samples = {"http": checked("Frappe HTTP log", http), "proxy": checked("Nginx error output", proxy)}
    for kind, root in (("bench_logs", sites_path.parent / "logs"), ("site_logs", sites_path / site / "logs")):
        samples[kind] = 0
        for log in root.glob("*.log*"):
            if re.fullmatch(r".+\.log(?:\.\d+)?", log.name):
                samples[kind] += checked("Frappe log", log.read_text(encoding="utf-8", errors="replace"))
    samples["error_records"] = 0
    for entry in records:
        method = checked("Frappe Error Log method", entry["method"] or "")
        error = checked("Frappe Error Log error", entry["error"] or "")
        samples["error_records"] += int(bool(method or error))
    return samples


def inspect_diagnostics(site, sites_path, patient_ref_file):
    import frappe
    from open_practice.registry import audit

    frappe.init(site=site, sites_path=sites_path)
    frappe.connect()
    try:
        require_disposable_site(frappe)
        assert audit.verify_audit_configuration() == {
            "key_source": "mounted_file", "anchor_access": "private_writable",
        }
        assert not frappe.conf.get("registry_audit_key")
        audit_key = audit._master_key().hex()
        patient_ids = Path(patient_ref_file).read_text(encoding="ascii").splitlines()
        require_browser_patient_ids(patient_ids)
        http_log = Path("/tmp/registry-http.log").read_text(encoding="utf-8", errors="replace")
        samples = scan_diagnostics(
            Path(sites_path), site, patient_ids, audit_key, http_log, sys.stdin.read(),
            frappe.get_all("Error Log", fields=["method", "error"]),
            account_digests=diagnostic_account_digests(frappe, audit, patient_ids[0]),
        )
    finally:
        frappe.destroy()
    print("PASS: Bench Frappe logs scan finished. Nonempty sources", json.dumps(samples, sort_keys=True))


def configure_audit(site, anchor_dir):
    import frappe
    from frappe.installer import update_site_config
    from open_practice.registry import audit

    frappe.init(site=site)
    try:
        if frappe.conf.get("registry_bench_acceptance") != 1:
            raise frappe.PermissionError("Registry acceptance fixture is disabled on this site.")
        key_file = Path(anchor_dir).with_suffix(".key")
        with os.fdopen(os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400), "w", encoding="ascii") as stream:
            stream.write(secrets.token_hex(32) + "\n")
        update_site_config("registry_audit_key_file", str(key_file))
        update_site_config("registry_audit_anchor_dir", anchor_dir)
        assert not frappe.conf.get("registry_audit_key")
        assert audit.verify_audit_configuration() == {
            "key_source": "mounted_file", "anchor_access": "private_writable",
        }
        print("PASS: The registry audit key resolves from a private file outside the bench sites directory")
    finally:
        frappe.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("lint-fixtures")
    seed_parser = modes.add_parser("seed")
    seed_parser.add_argument("--sites-path", required=True)
    seed_parser.add_argument("--idle-expiry", required=True)
    setup_parser = modes.add_parser("setup-binding")
    setup_parser.add_argument("--sites-path", required=True)
    http_parser = modes.add_parser("http")
    http_parser.add_argument("--base-url", required=True)
    http_parser.add_argument("--idle-expiry", required=True)
    http_parser.add_argument("--sites-path", required=True)
    diagnostics_parser = modes.add_parser("diagnostics")
    diagnostics_parser.add_argument("--sites-path", required=True)
    diagnostics_parser.add_argument("--patient-ref-file", required=True)
    create_parser = modes.add_parser("create-site")
    create_parser.add_argument("--site", choices=(SITE, RECOVERY_SITE, UPGRADE_SITE), required=True)
    restore_parser = modes.add_parser("restore-site")
    restore_parser.add_argument("--site", choices=(RECOVERY_SITE,), required=True)
    restore_parser.add_argument("--backup", required=True)
    audit_parser = modes.add_parser("configure-audit")
    audit_parser.add_argument("--site", choices=(SITE, UPGRADE_SITE), required=True)
    audit_parser.add_argument("--anchor-dir", required=True)
    for command in (seed_parser, setup_parser, http_parser, diagnostics_parser):
        command.add_argument("--site", choices=(SITE,), required=True)

    args = parser.parse_args()
    if args.mode == "lint-fixtures":
        print("PASS: Two-practice registry fixture manifest uses synthetic scopes, dates, audit and dependencies")
    elif args.mode == "seed":
        seed(args.site, args.sites_path, args.idle_expiry)
    elif args.mode == "setup-binding":
        verify_setup_binding(args.site, args.sites_path)
    elif args.mode == "diagnostics":
        inspect_diagnostics(args.site, args.sites_path, args.patient_ref_file)
    elif args.mode == "configure-audit":
        configure_audit(args.site, args.anchor_dir)
    elif args.mode in ("create-site", "restore-site"):
        # Invoke the pinned Frappe commands in process. The Bench wrapper logs CLI arguments.
        from frappe.utils.bench_helper import get_app_groups

        if args.mode == "create-site":
            command = ["new-site", args.site, "--mariadb-user-host-login-scope=%", "--admin-password", read_password()]
        else:
            command = ["--site", args.site, "restore", args.backup]
        command.extend(["--db-root-password", os.environ["REGISTRY_DB_ROOT_PASSWORD"]])
        get_app_groups()["frappe"].main(args=command, standalone_mode=False)
    else:
        check_http(args.base_url, args.site, args.sites_path, args.idle_expiry)


def check_protected_audit_documents(site, sites_path, patient_id):
    """PR-10-L132/L136/L140. Use the actual corrected patient on the disposable site."""
    import frappe
    from open_practice.registry import audit

    frappe.init(site=site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        require_disposable_site(frappe)
        checkpoint = audit.verified_checkpoint(PRACTICE_A)
        _, events = audit_fixture_events(frappe)
        change, = [
            event for event in events
            if event["action"] == "update_patient" and patient_id in event["subjects"]
            and "before" in event["values"]
        ]
        assert (change["actor_id"], change["office_id"], change["role"]) == (BINDING_A, OFFICE_A, ROLE)
        assert (change["source"], change["reason_code"]) == ("staff_api", "verified_correction")
        assert datetime.fromisoformat(change["occurred_at"].replace("Z", "+00:00")).utcoffset() == timedelta(0)
        before, after = (change["values"][label] for label in ("before", "after"))
        assert before["value_id"] != after["value_id"]
        assert audit._decrypt_value(PRACTICE_A, before)["birth_date"] == SYNTHETIC_DOB
        assert audit._decrypt_value(PRACTICE_A, after)["birth_date"] == SYNTHETIC_CORRECTED_DOB
        print("PASS: PR-10-L132 named correction, UTC time, staff channel, reason and two protected dates")

        documents = [
            ("Registry Audit Event", change["event_id"], "metadata"),
            ("Registry Audit Value", before["value_id"], "ciphertext"),
            ("Registry Audit Key", before["value_id"], "wrapped_key"),
        ]
        for user in (REGISTRAR, SYSTEM_MANAGER, "Administrator"):
            frappe.set_user(user)
            for doctype, name, field in documents:
                _assert_immutable_audit_document(frappe, doctype, name, field)
            assert audit.verified_checkpoint(PRACTICE_A) == checkpoint
        print("PASS: PR-10-L136 registrar, manager and Administrator refused audit event, value and key edits and deletes")

        for ref in (before, after):
            for doctype in ("Registry Audit Value", "Registry Audit Key"):
                _assert_missing_audit_material(frappe, audit, doctype, ref["value_id"], checkpoint)
        print("PASS: PR-10-L140 missing before or after ciphertext or key fails verification until rollback")
    finally:
        frappe.db.rollback()
        frappe.destroy()


def _assert_immutable_audit_document(frappe, doctype, name, field):
    from unittest import TestCase

    original = frappe.db.get_value(doctype, name, field)
    assert original
    for action in ("save", "delete"):
        doc = frappe.get_doc(doctype, name)
        if action == "save":
            doc.set(field, "synthetic-forbidden-edit")
        with TestCase().assertRaises(frappe.PermissionError) as denied:
            if action == "save":
                doc.save()
            else:
                doc.delete()
        # Administrator must reach the controller guard even with full document permissions.
        if frappe.session.user == "Administrator":
            assert str(denied.exception) == "Registry audit is append-only."
        assert frappe.db.get_value(doctype, name, field) == original
        frappe.db.rollback()


def _assert_missing_audit_material(frappe, audit, doctype, name, checkpoint):
    from unittest import TestCase

    # Emulate missing storage outside the command path. Never commit the staged deletion.
    try:
        assert frappe.db.exists(doctype, name)
        frappe.db.delete(doctype, {"practice": PRACTICE_A, "name": name})
        assert not frappe.db.exists(doctype, name)
        with TestCase().assertRaisesRegex(audit.AuditUnavailable, r"^Registry audit value failed verification\.$"):
            audit.verify_practice(PRACTICE_A)
    finally:
        frappe.db.rollback()
    assert frappe.db.exists(doctype, name)
    assert audit.verified_checkpoint(PRACTICE_A) == checkpoint


if __name__ == "__main__":
    main()
