"""Rehearse a source upgrade on a disposable PracticeLab site."""

import argparse
from contextlib import contextmanager
from functools import partial
from html import unescape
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

from registry_bench_acceptance import HttpSession, api_error, api_ok, check_status, insert_fixture, seed_user


SITE = "practicelab.localhost"
ORIGIN = "http://127.0.0.1:8000"
OPERATOR = "synthetic.upgrade-admin@example.invalid"
REGISTRAR = "synthetic.upgrade-registrar@example.invalid"
APPROVER = "synthetic.upgrade-approver@example.invalid"
FOREIGN = "synthetic.upgrade-foreign@example.invalid"
COMPANY = "Synthetic PracticeLab Upgrade Company"
NPI = "S1992677330"
RUN_ID = "711cc237137e41e6935166c78bc2d77d"
RECEIPT = Path("/tmp/practicelab-registry-upgrade.json")
SIGNUP = "open_practice.frappe_account_signup"
ONBOARDING = "open_practice.frappe_practice_onboarding"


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
    frappe.db.set_single_value("Website Settings", "disable_signup", 1)
    update_site_config("host_name", ORIGIN)
    update_site_config("open_practice_account_signup", 1)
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
        connected = post(owner, f"{ONBOARDING}.connect_company", mode="Create Company")
    assert connected["connection_status"] == "Company connected"
    connector.create_or_recover.assert_called_once()
    return connector.create_or_recover.call_args.args[0]


def capture_source(request_id):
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
    RECEIPT.write_text(json.dumps({"setup": before, "run": run}), encoding="utf-8")
    print("PASS: Baseline signup verified a work email and saved the synthetic setup, Company and T-13 record")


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
            request_id = signup_and_setup(os.environ["REGISTRY_TEST_PASSWORD"])
            with site_context(args.sites_path):
                capture_source(request_id)
        elif args.phase == "handoff":
            password = os.environ["REGISTRY_TEST_PASSWORD"]
            with site_context(args.sites_path):
                scope = provision_target(password)
            verify_handoff(password, *scope)
            with site_context(args.sites_path):
                from open_practice.registry import audit

                audit.verify_practice(scope[0])
        else:
            with site_context(args.sites_path):
                verify_target(args.phase == "replay")


if __name__ == "__main__":
    main()
