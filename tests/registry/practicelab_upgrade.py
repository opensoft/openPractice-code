"""Rehearse a source upgrade on a disposable PracticeLab site."""

import argparse
from base64 import b64decode, b64encode
from contextlib import contextmanager
from datetime import timedelta
from functools import partial
from hashlib import sha256
from html import unescape
from inspect import signature
import json
import os
from pathlib import Path
import re
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import frappe
from frappe import app
from frappe.installer import update_site_config
from werkzeug.test import Client
from werkzeug.wrappers import Response

from open_practice import frappe_practice_onboarding as onboarding
from open_practice import qa_staffing_results as staffing

from registry_bench_acceptance import (
    REGISTRY_API, HttpSession, api_error, api_ok, check_status, insert_fixture, seed_user,
)


SITE = "practicelab.localhost"
ORIGIN = "http://127.0.0.1:8000"
OPERATOR = "synthetic.upgrade-admin@registry.test"
REGISTRAR = "synthetic.upgrade-registrar@registry.test"
APPROVER = "synthetic.upgrade-approver@registry.test"
PROPOSER = "synthetic.upgrade-proposer@registry.test"
REVIEWER = "synthetic.upgrade-reviewer@registry.test"
FOREIGN = "synthetic.upgrade-foreign@registry.test"
BILLER = "synthetic.upgrade-biller@registry.test"
BILLING_REVIEWER = "synthetic.upgrade-billing-reviewer@registry.test"
BATCH = "OpenPractice Claim Batch"
CLAIM_METHOD = "open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch"
COMPANY = "Synthetic PracticeLab Upgrade Company"
NPI = "S1992677330"
RUN_ID = "711cc237137e41e6935166c78bc2d77d"
RECEIPT = Path("/tmp/practicelab-registry-upgrade.json")
SIGNUP = "open_practice.frappe_account_signup"
ONBOARDING = "open_practice.frappe_practice_onboarding"
PROCEDURE = {
    "day": "2026-12-23", "time": "09:10", "visit_type": "procedure-rn-10",
    "location": "clinic", "location_kind": "clinic", "mode": "in-person",
}


def setup_snapshot():
    fields = (
        "name", "modified", "request_id", "practice_admin", "office_name", "office_address",
        "legal_entity_name", "npi", "openhr_site", "openhr_company", "connection_status",
    )
    result = frappe.db.get_value(onboarding.DOCTYPE, {"practice_admin": OPERATOR}, fields, as_dict=True)
    assert result
    result["modified"] = str(result["modified"])
    return dict(result)


def configure_source():
    assert not frappe.db.exists("DocType", "Registry Practice")
    assert not frappe.db.exists("User", OPERATOR)
    # Establish the site's policy before signup and backup. A migration must
    # preserve it without a repair step on the new version.
    from registry_bench_acceptance import set_disposable_idle_expiry

    set_disposable_idle_expiry(frappe, os.environ["REGISTRY_UPGRADE_IDLE_EXPIRY"])
    frappe.db.set_single_value("Website Settings", "disable_signup", 1)
    update_site_config("host_name", ORIGIN)
    update_site_config("open_practice_account_signup", 1)
    update_site_config("open_practice_novitas_test", 1)
    update_site_config("open_practice_novitas_roster_mode", "approved-synthetic")
    update_site_config("open_practice_novitas_roster_approval", "SYNTHETIC-UPGRADE-FIXTURE")
    frappe.db.commit()


def session():
    client = Client(app.application, Response)
    client.open = partial(client.open, buffered=True)
    return HttpSession(ORIGIN, SITE, wsgi_client=client)


def post(browser, method, **payload):
    status, response = browser.request("POST", f"/api/method/{method}", payload, csrf=browser.csrf)
    check_status(method, status, 200)
    return response.get("message")


def csrf_from(browser, path):
    page = browser.wsgi_client.get(path, headers={"X-Frappe-Site-Name": SITE, "Host": SITE})
    check_status(path, page.status_code, 200)
    match = re.search(r'<meta name="practicelab-csrf" content="([^"]+)"', page.get_data(as_text=True))
    assert match, "The PracticeLab page did not provide a CSRF token."
    browser.csrf = unescape(match[1])


def named_session(user, password, *, path="/home"):
    browser = session()
    post(browser, "login", usr=user, pwd=password)
    csrf_from(browser, path)
    return browser


def signup_and_setup(password):
    guest = session()
    csrf_from(guest, "/start")
    with patch.object(frappe, "sendmail") as mailbox:
        assert post(guest, f"{SIGNUP}.request_signup", email=OPERATOR) == {"accepted": True}
    message, = mailbox.call_args_list
    assert message.kwargs["recipients"] == [OPERATOR]
    link = re.search(r"/start#verify=([a-f0-9]{64})\.([a-f0-9]{64})", message.kwargs["message"])
    assert link, "The synthetic verification email did not contain a sign-up link."
    result = post(guest, f"{SIGNUP}.verify_signup", request_id=link[1], token=link[2])
    assert result["verified"]
    reset = urlsplit(result["next"])
    assert reset.path == "/update-password"
    key, = parse_qs(reset.query)["key"]
    post(guest, "frappe.core.doctype.user.user.update_password", new_password=password, key=key)

    owner = named_session(OPERATOR, password, path="/new-practice")
    npi_result = post(owner, f"{ONBOARDING}.lookup_npi", npi=NPI)
    assert npi_result["match"] == "synthetic"
    fields = {**npi_result["fields"], "legal_entity_name": COMPANY}
    saved = post(owner, f"{ONBOARDING}.save_setup", practice_type="Group", npi=NPI, **fields)
    assert saved["npi"] == NPI

    def create_company(request_id, legal_entity_name, *, submitted, mark_submitted):
        assert request_id and legal_entity_name == COMPANY and not submitted
        mark_submitted()
        return COMPANY

    connector = Mock(site="synthetic-upgrade-openhr", create_or_recover=Mock(side_effect=create_company))
    with patch.object(onboarding, "_connector", return_value=connector):
        # Seed both the published source and versions that require the saved entity.
        fields = {"legal_entity_name": COMPANY} if "legal_entity_name" in signature(onboarding.connect_company).parameters else {}
        connected = post(owner, f"{ONBOARDING}.connect_company", mode="Create Company", **fields)
    assert connected["connection_status"] == "Company connected"
    connector.create_or_recover.assert_called_once()
    return connector.create_or_recover.call_args.args[0]


def roster_path():
    return Path(frappe.get_site_path("private", "openpractice-novitas-synthetic-roster.csv"))


def freeze_source_claim(password):
    from open_practice.tests.test_billing import FLU_SETTINGS, SYNTHETIC_ALF, SYNTHETIC_ROSTER_CSV, sample_flu_case

    roster_path().touch(mode=0o600, exist_ok=False)
    roster_path().write_text(SYNTHETIC_ROSTER_CSV, encoding="utf-8")
    settings = frappe.get_single("OpenPractice EDI Settings")
    settings.update({**FLU_SETTINGS, "first_interchange_control": 740_001})
    settings.save()

    seed_user(frappe, BILLER, password, role="OpenPractice Test Biller")
    frappe.get_doc("User", BILLER).add_roles("OpenPractice Billing Evidence")
    seed_user(frappe, BILLING_REVIEWER, password, role="OpenPractice Test Biller")
    frappe.set_user(BILLER)
    values = {**sample_flu_case("60"), **SYNTHETIC_ALF}
    for field in ("name", "subscriber_ref", "chart_revision"):
        values.pop(field)
    case = frappe.get_doc(doctype="OpenPractice Billing Case", **values).insert().submit()
    batch = frappe.get_doc(doctype=BATCH, billing_cases=[{"billing_case": case.name}]).insert().submit()
    batch.portal_reference = "SYNTHETIC-UPGRADE-TRANSMISSION"
    batch.file_ack = batch.claim_ack = "Accepted"
    batch.save()
    assert batch.portal_result == "Accepted"
    frappe.db.commit()
    return {field: batch.get(field) for field in (
        "name", "phi_snapshot_ref", "file_sha256", "interchange_control", "portal_reference",
    )}


def download_claim(browser, batch, expected=200):
    response = browser.wsgi_client.post(
        f"/api/method/{CLAIM_METHOD}.download_837p",
        headers={"X-Frappe-Site-Name": SITE, "Host": SITE, "X-Frappe-CSRF-Token": browser.csrf},
        json={"name": batch},
    )
    try:
        check_status("historical test 837P download", response.status_code, expected)
        if expected == 200:
            assert f"{batch}-TEST.837" in response.headers["Content-Disposition"]
            return response.get_data()
    finally:
        response.close()


def capture_source(request_id, claim, outbound):
    from open_practice import frappe_session_desk as desk

    desk._book(dict(PROCEDURE, patient="demo-01"))
    verify_upgrade_expiry()
    before = setup_snapshot()
    assert before["request_id"] == request_id and before["openhr_company"] == COMPANY
    frappe.set_user(OPERATOR)
    staffing.save_completed("T-13", {
        "id": RUN_ID,
        "company": COMPANY,
        "status": "Passed",
        "updated": 1796551200,
        "bookings": [
            {"name": name, "day": "2026-12-03", "slot": "09:10",
             "location": "clinic", "visit_type": "procedure-rn-10"}
            for name in ("synthetic-upgrade-procedure-a", "synthetic-upgrade-procedure-b")
        ],
        "events": [{"stage": "confirmed_published_float", "planned_shortfall_rn_minutes": 0}],
        "outcome": {"arrival": "09:12", "actual_rn_minutes_short": 2},
    })
    run = staffing.latest_completed("T-13", COMPANY)
    assert run["id"] == RUN_ID and run["status"] == "Passed"
    frappe.db.commit()
    assert sha256(outbound).hexdigest() == claim["file_sha256"]
    assert b"ROSTERTEST" in outbound and b"HI*ABK:Z23~" in outbound and b"SV1*HC:G0008*" in outbound
    RECEIPT.touch(mode=0o600, exist_ok=False)
    claim["outbound"] = b64encode(outbound).decode("ascii")
    RECEIPT.write_text(json.dumps({"setup": before, "run": run, "claim": claim}), encoding="utf-8")
    print("PASS: Baseline signup verified a work email and saved the synthetic setup, Company and T-13 record")
    print("PASS: Source release froze a synthetic G0008/Z23 claim and recorded its original bytes and digest")


def verify_target(replay):
    from open_practice.registry.context import RegistryAccessDenied
    from open_practice.registry.frappe_context import resolve_staff_actor
    from open_practice.registry.sessions import _location_rows

    receipt = json.loads(RECEIPT.read_text(encoding="utf-8"))
    before = receipt["setup"]
    assert setup_snapshot() == before
    filters = {"setup_source": before["name"]}
    assert frappe.db.count("Registry Practice", filters) == 1
    scope = dict(frappe.db.get_value(
        "Registry Practice", filters,
        ["name", "primary_office", "organization_party", "setup_source_revision"], as_dict=True,
    ))
    assert scope["setup_source_revision"] == before["modified"]
    assert frappe.db.get_value("Registry Office", scope["primary_office"], "practice") == scope["name"]
    assert frappe.db.get_value("Registry Party", scope["organization_party"], "practice") == scope["name"]
    clinic, = _location_rows(scope["primary_office"])
    assert clinic.kind == "clinic" and clinic.label == before["office_name"]
    assert clinic.location_id and clinic.location_id != "clinic"
    scope["primary_clinic"] = clinic.location_id
    assert frappe.db.count("Registry Roster Binding", {"practice": scope["name"]}) == 0
    try:
        resolve_staff_actor(
            OPERATOR, practice_id=scope["name"], office_id=scope["primary_office"], capability="patient.read",
        )
    except RegistryAccessDenied:
        pass
    else:
        raise AssertionError("Setup-only access crossed the registry authorization boundary.")
    frappe.set_user(OPERATOR)
    assert staffing.latest_completed("T-13", COMPANY) == receipt["run"]
    if replay:
        assert receipt["scope"] == scope
        print("PASS: Second migration kept the registry identifiers, primary clinic and original T-13 record")
    else:
        receipt["scope"] = scope
        RECEIPT.write_text(json.dumps(receipt), encoding="utf-8")
        print("PASS: Registry migration kept the setup, Company and T-13 record and registered the primary clinic")
        print("PASS: The migrated setup did not grant patient access")


def verify_upgrade_expiry():
    from frappe.sessions import get_expiry_period

    policy = os.environ["REGISTRY_UPGRADE_IDLE_EXPIRY"]
    stored = frappe.db.get_single_value("System Settings", "session_expiry", cache=False)
    assert stored == policy, "Stored session policy changed"
    assert get_expiry_period() == policy + ":00", "Effective session policy changed"
    print(f"PASS: Site retained the pinned session policy {policy}")


def verify_saved_windows(ids=None):
    # Check the stored rows before any idempotent retry can recreate them.
    from open_practice.frappe_session_desk import APPOINTMENT

    receipt = json.loads(RECEIPT.read_text(encoding="utf-8"))
    fields = ("creation", "staffing_windows", "staffing_first_day", "staffing_last_day")
    rows = {}
    for key in ids if ids is not None else receipt["bookings"]:
        row = frappe.db.get_value(APPOINTMENT, key, fields, as_dict=True)
        assert row, "Migration replay lost a saved appointment"
        rows[key] = [str(row[field]) for field in fields]
    assert len(rows) == 4
    if ids is None:
        assert rows == receipt["bookings"], "Migration replay changed saved staffing windows"
    else:
        receipt["bookings"] = rows
        RECEIPT.write_text(json.dumps(receipt), encoding="utf-8")


def verify_booked_staffing_windows(replay):
    from open_practice import frappe_session_desk as desk
    from open_practice.session_desk_staffing import PROCEDURE_VISIT, VISIT_REQUIREMENTS
    from open_practice.staffing_demand import StaffingWindow

    original = desk._book(dict(PROCEDURE, patient="demo-02"))
    legacy = desk._book(dict(PROCEDURE, patient="demo-01"))
    assert not frappe.db.get_value(desk.APPOINTMENT, legacy["id"], "staffing_windows")
    assert frappe.db.get_value(desk.APPOINTMENT, original["id"], "staffing_windows")
    revised = (StaffingWindow("RN", "procedure-qualified", -timedelta(minutes=5), timedelta(minutes=15)),)
    with patch.dict(VISIT_REQUIREMENTS, {PROCEDURE_VISIT: revised}):
        retried = desk._book(dict(PROCEDURE, patient="demo-02"))
        assert retried["id"] == original["id"]
        new = desk._book(dict(PROCEDURE, patient="demo-03", time="10:10"))
        report, = desk._read(f"/api/staffing/{PROCEDURE['day']}")
    prior_window, new_window = report["demand"]
    assert set(prior_window["booking_ids"]) == {original["id"], legacy["id"]}
    assert (prior_window["starts_at"][11:16], prior_window["ends_at"][11:16],
            prior_window["headcount"], prior_window["staff_minutes"]) == ("09:10", "09:20", 2, 20)
    assert new_window["booking_ids"] == [new["id"]]
    assert (new_window["starts_at"][11:16], new_window["ends_at"][11:16],
            new_window["staff_minutes"]) == ("10:05", "10:25", 20)
    frappe.db.commit()
    phase = "migration replay" if replay else "first migration"
    print(f"PASS: Booked and legacy AP-10 staffing windows survived a visit definition change after {phase}")
    return original["id"], legacy["id"], new["id"]


def verify_staffing_across_midnight(replay):
    from open_practice import frappe_session_desk as desk
    from open_practice.session_desk_staffing import PROCEDURE_VISIT, VISIT_REQUIREMENTS
    from open_practice.staffing_demand import StaffingWindow

    overnight = (StaffingWindow("RN", "procedure-qualified", -timedelta(minutes=5), timedelta(minutes=5)),)
    with patch.dict(VISIT_REQUIREMENTS, {PROCEDURE_VISIT: overnight}):
        appointment = desk._book(dict(PROCEDURE, patient="demo-04", day="2026-12-25", time="00:03"))
    reference = appointment["id"]
    fields = ("staffing_first_day", "staffing_last_day")
    dates = frappe.db.get_value(desk.APPOINTMENT, reference, fields, as_dict=True)
    assert tuple(str(dates[field]) for field in fields) == ("2026-12-24", "2026-12-25")

    def check_report(day, starts, ends, minutes):
        report, = desk._read(f"/api/staffing/{day}")
        interval, = report["demand"]
        assert interval["booking_ids"] == [reference]
        assert (interval["starts_at"][11:16], interval["ends_at"][11:16],
                interval["staff_minutes"]) == (starts, ends, minutes)

    check_report("2026-12-24", "23:58", "00:00", 2)
    check_report("2026-12-25", "00:00", "00:08", 8)
    frappe.db.set_value(desk.APPOINTMENT, reference, dict.fromkeys(fields), update_modified=False)
    try:
        check_report("2026-12-24", "23:58", "00:00", 2)
    finally:
        frappe.db.set_value(desk.APPOINTMENT, reference, dates, update_modified=False)
    frappe.db.commit()
    phase = "migration replay" if replay else "first migration"
    print(f"PASS: Staffing split 2 and 8 RN-minutes at local midnight after {phase}")
    return reference


def migrated_frozen_claim(replay):
    claim = json.loads(RECEIPT.read_text(encoding="utf-8"))["claim"]
    batch = frappe.get_doc(BATCH, claim["name"])
    for field in ("phi_snapshot_ref", "file_sha256", "interchange_control", "portal_reference"):
        assert batch.get(field) == claim[field]
    assert batch.upload_file_sha256 == claim["file_sha256"]
    assert frappe.db.get_value("OpenPractice Claim PHI Snapshot", claim["phi_snapshot_ref"], "submission") == batch.name
    assert (batch.file_ack, batch.claim_ack, batch.portal_result) == (
        "Pending", "Pending", "Awaiting acknowledgments",
    )
    assert json.loads(batch.legacy_ack_status) == {
        "file_ack": "Accepted", "claim_ack": "Accepted", "portal_result": "Accepted",
    }
    assert not frappe.db.exists("OpenPractice Claim Acknowledgment", {"submission": batch.name})
    if not replay:
        roster = roster_path()
        before = roster.read_text(encoding="utf-8")
        assert "ROSTERTEST" in before
        roster.write_text(before.replace("ROSTERTEST", "REVISEDTEST"), encoding="utf-8")
    return claim


def verify_frozen_claim(password, claim, replay, sites_path):
    biller = named_session(BILLER, password)
    outbound = download_claim(biller, claim["name"])
    assert outbound == b64decode(claim["outbound"], validate=True)
    assert sha256(outbound).hexdigest() == claim["file_sha256"]
    assert b"ROSTERTEST" in outbound and b"REVISEDTEST" not in outbound
    if not replay:
        print("PASS: The upgraded exporter reconstructed the exact historical 837P after a live roster edit")
        return

    from open_practice.tests.test_novitas_ack import response_277, response_999

    download_claim(named_session(BILLING_REVIEWER, password), claim["name"], expected=403)
    for report, kind, result in (
        (response_999(outbound), "999", "Awaiting acknowledgments"),
        (response_277(outbound), "277CA", "Accepted"),
    ):
        saved = post(
            biller, f"{CLAIM_METHOD}.record_novitas_acknowledgment",
            name=claim["name"], report_base64=b64encode(report).decode("ascii"),
        )
        assert (saved["kind"], saved["status"], saved["portal_result"], saved["report_sha256"]) == (
            kind, "Accepted", result, sha256(report).hexdigest(),
        )
    with site_context(sites_path):
        reports = frappe.get_all(
            "OpenPractice Claim Acknowledgment",
            filters={"submission": claim["name"], "portal_reference": claim["portal_reference"],
                     "outbound_sha256": claim["file_sha256"], "recorded_by": BILLER},
            pluck="report_type",
        )
        assert sorted(reports) == ["277CA", "999"]
        assert frappe.db.count("OpenPractice Reconstruction Event", {
            "submission": claim["name"], "file_sha256": claim["file_sha256"], "performed_by": BILLER,
        }) == 3
        assert not frappe.db.exists("OpenPractice Reconstruction Event", {
            "submission": claim["name"], "performed_by": BILLING_REVIEWER,
        })
    print("PASS: Migration replay retained audited downloads and correlated synthetic 999 and 277CA for the original claim")


def provision_target(password):
    from open_practice.registry import audit
    from open_practice.registry.patients import parse_party_name
    from open_practice.registry.registrar_provisioning import provision_registrar

    receipt = json.loads(RECEIPT.read_text(encoding="utf-8"))
    practice = receipt["scope"]["name"]
    office = receipt["scope"]["primary_office"]
    other = "synthetic-upgrade-other-practice"
    other_office = "synthetic-upgrade-other-office"
    insert_fixture(frappe, "Registry Practice", other, active=1)
    insert_fixture(frappe, "Registry Office", other_office, practice=other, active=1)

    for role, user, owner in (
        ("approver", APPROVER, practice), ("registrar", REGISTRAR, practice), ("foreign", FOREIGN, other),
        ("proposer", PROPOSER, practice), ("reviewer", REVIEWER, practice),
    ):
        seed_user(frappe, user, password)
        name = parse_party_name({"single": f"Synthetic {role}"})
        party = insert_fixture(frappe, "Registry Party", f"synthetic-upgrade-{role}-party",
                               practice=owner, kind="person", legal_name_json=json.dumps(name["legal_name"]),
                               legal_name_key=name["match_key"])
        insert_fixture(frappe, "Registry Roster Binding", f"synthetic-upgrade-{role}-roster",
                       user=user, practice=owner, party_id=party.name, actor_kind="human", active=1)
    insert_fixture(frappe, "Registry Staff Grant", "synthetic-upgrade-foreign-search",
                   roster_binding="synthetic-upgrade-foreign-roster", role="registrar",
                   capability="patient.search", active=1)
    for role, location in (("proposer", office), ("reviewer", office), ("foreign", other_office)):
        roster = f"synthetic-upgrade-{role}-roster"
        insert_fixture(frappe, "Registry Staff Grant", f"{roster}-identity-link",
                       roster_binding=roster, role="identity_reviewer", capability="patient.identity.link", active=1)
        insert_fixture(frappe, "Registry Staff Grant", f"{roster}-read",
                       roster_binding=roster, role="identity_reviewer", capability="patient.read", office=location, active=1)
    frappe.db.commit()
    audit.initialize_practice_anchor(practice)
    audit.initialize_practice_anchor(other)
    frappe.db.commit()
    provision = provision_registrar(
        practice, "synthetic-upgrade-registrar-roster", operator_roster="synthetic-upgrade-approver-roster",
        approval_ref="synthetic-upgrade-approval",
    )
    assert "patient.register" in provision["grant_ids"]
    return practice, office, other


def verify_hidden_case(session, operation, payload, status):
    # Compare the entire JSON body. Extra fields outside message can disclose case details too.
    actual, body = session.request("POST", f"{REGISTRY_API}.{operation}", {"request": payload}, csrf=session.csrf)
    check_status(operation, actual, status)
    assert "no-store" in session.last_headers.get("Cache-Control", "").lower()
    request_id = body["message"]["request_id"]
    assert re.fullmatch(r"[0-9a-f]{32}", request_id)
    if status == 200:
        expected = {"status": "ok", "result": {"items": [], "next_cursor": None}}
    else:
        expected = {"status": "error", "code": {403: "permission_denied", 404: "not_found"}[status]}
    assert body == {"message": {**expected, "request_id": request_id}}, "Unexpected case response fields."


def verify_review_isolation(password, scope, patient, registrar, owner, foreign, other):
    """Compare an actual pending case with denied list and detail responses."""
    practice = {"practice_id": scope["practice_id"]}
    identity = {**practice, "legal_name": {"single": "Synthetic Upgrade Comparison"}, "birth_date": "1991-08-12"}
    search = api_ok(registrar, "search_candidates", identity)
    assert search["items"] == []
    second = api_ok(registrar, "register_patient", {
        **scope, **identity, "administrative_sex": "unknown", "registration_mode": "new_party",
        "match_check": search["match_check"],
    }, key="synthetic-upgrade-comparison")
    parties = [patient["party_id"], second["party_id"]]
    assert parties[0] != parties[1]

    proposer = named_session(PROPOSER, password)
    reviewer = named_session(REVIEWER, password)
    kind = "same_person_link"
    case = api_ok(proposer, "open_review", {
        **practice, "kind": kind, "proposed_action": {
            "party_ids": parties, "source_ref": "synthetic-upgrade-review",
        },
    }, key="synthetic-upgrade-review")
    target = {**practice, "kind": kind, "review_id": case["review_id"]}
    listed = api_ok(reviewer, "list_identity_reviews", practice)["items"]
    assert any(row["review_id"] == case["review_id"] and row["kind"] == kind for row in listed)
    detail = api_ok(reviewer, "read_review", target)
    assert detail["status"] == "pending" and detail["can_decide"] is True
    assert {side["party_id"] for side in detail["parties"]} == set(parties)
    for denied in (owner, foreign):
        verify_hidden_case(denied, "list_identity_reviews", practice, 403)
        verify_hidden_case(denied, "read_review", target, 403)
    # This registrar has review access in the second practice only.
    verify_hidden_case(foreign, "list_identity_reviews", {"practice_id": other}, 200)
    verify_hidden_case(foreign, "read_review", {**target, "practice_id": other}, 404)
    assert api_ok(reviewer, "read_review", target)["review_revision"] == detail["review_revision"]
    print("PASS: The assigned reviewer alone saw the pending case among the three readers")
    print("PASS: Setup-only and foreign case list and detail denied, foreign scope hid the case")


def verify_handoff(password, practice, office, other):
    scope = {"practice_id": practice, "office_id": office}
    identity = {"practice_id": practice, "legal_name": {"single": "Synthetic Upgraded Patient"},
                "birth_date": "1990-01-15"}
    owner = named_session(OPERATOR, password)
    api_error(owner, "search_candidates", identity, status=403, code="permission_denied")
    foreign = named_session(FOREIGN, password)
    assert api_ok(foreign, "search_candidates", {**identity, "practice_id": other})["items"] == []
    api_error(foreign, "search_candidates", identity, status=403, code="permission_denied")

    registrar = named_session(REGISTRAR, password)
    contexts = api_ok(registrar, "staff_contexts", {})["contexts"]
    context, = contexts
    assert (context["practice_id"], context["office_id"], context["can_register"]) == (practice, office, True)
    matches = api_ok(registrar, "search_candidates", identity)
    assert matches["items"] == []
    patient = api_ok(registrar, "register_patient", {
        **scope, **identity, "administrative_sex": "unknown", "registration_mode": "new_party",
        "match_check": matches["match_check"],
    }, key="synthetic-upgrade-registration")
    assert patient["office_id"] == office and patient["practice_id"] == practice
    selected = {"practice_id": practice, "patient_id": patient["patient_id"]}
    assert api_ok(registrar, "read_patient", selected)["legal_name"] == identity["legal_name"]
    for denied in (owner, foreign):
        api_error(denied, "read_patient", selected, status=403, code="permission_denied")
    print("PASS: An independently granted registrar registered a patient in the migrated signup practice")
    print("PASS: The signup owner and other-practice registrar could not read that patient")
    verify_review_isolation(password, scope, patient, registrar, owner, foreign, other)


@contextmanager
def site_context(sites_path):
    frappe.init(site=SITE, sites_path=sites_path)
    frappe.connect()
    frappe.set_user("Administrator")
    try:
        if frappe.conf.get("registry_bench_acceptance") != 1:
            raise frappe.PermissionError("PracticeLab upgrade fixture requires the disposable bench.")
        yield
    finally:
        frappe.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("seed", "migrated", "replay", "handoff"))
    parser.add_argument("--sites-path", required=True)
    args = parser.parse_args()

    with patch.object(app, "_sites_path", args.sites_path):
        if args.phase == "seed":
            with site_context(args.sites_path):
                configure_source()
            password = os.environ["REGISTRY_TEST_PASSWORD"]
            request_id = signup_and_setup(password)
            with site_context(args.sites_path):
                claim = freeze_source_claim(password)
            outbound = download_claim(named_session(BILLER, password), claim["name"])
            with site_context(args.sites_path):
                capture_source(request_id, claim, outbound)
        elif args.phase == "handoff":
            password = os.environ["REGISTRY_TEST_PASSWORD"]
            with site_context(args.sites_path):
                verify_upgrade_expiry()
                scope = provision_target(password)
            verify_handoff(password, *scope)
            with site_context(args.sites_path):
                from open_practice.registry import audit

                audit.verify_practice(scope[0])
        else:
            replay = args.phase == "replay"
            with site_context(args.sites_path):
                verify_upgrade_expiry()
                verify_target(replay)
                if replay:
                    verify_saved_windows()
                booked = verify_booked_staffing_windows(replay)
                overnight = verify_staffing_across_midnight(replay)
                if not replay:
                    verify_saved_windows((*booked, overnight))
                claim = migrated_frozen_claim(replay)
            verify_frozen_claim(os.environ["REGISTRY_TEST_PASSWORD"], claim, replay, args.sites_path)


if __name__ == "__main__":
    main()
