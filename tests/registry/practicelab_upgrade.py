"""Rehearse a source upgrade on a disposable PracticeLab site."""

import argparse
import json
from pathlib import Path
from unittest.mock import Mock, patch

import frappe
from open_practice import frappe_practice_onboarding as onboarding
from open_practice import qa_staffing_results as staffing


SITE = "practicelab.localhost"
OPERATOR = "synthetic.upgrade-admin@example.invalid"
COMPANY = "Synthetic PracticeLab Upgrade Company"
NPI = "S1992677330"
RUN_ID = "711cc237137e41e6935166c78bc2d77d"
RECEIPT = Path("/tmp/practicelab-registry-upgrade.json")


def setup_snapshot():
    fields = (
        "name", "modified", "request_id", "practice_admin", "office_name", "office_address",
        "legal_entity_name", "npi", "openhr_site", "openhr_company", "connection_status",
    )
    result = frappe.db.get_value(onboarding.DOCTYPE, {"practice_admin": OPERATOR}, fields, as_dict=True)
    assert result
    result["modified"] = str(result["modified"])
    return dict(result)


def seed_source():
    assert not frappe.db.exists("DocType", "Registry Practice")
    frappe.get_doc({
        "doctype": "User",
        "email": OPERATOR,
        "first_name": "Synthetic",
        "last_name": "Upgrade Operator",
        "send_welcome_email": 0,
        "roles": [{"role": onboarding.ROLE}],
    }).insert(ignore_permissions=True)
    frappe.set_user(OPERATOR)
    result = onboarding.lookup_npi(NPI)
    assert result["match"] == "synthetic"
    onboarding.save_setup(practice_type="Group", npi=NPI, **result["fields"])
    connector = Mock(site="synthetic-upgrade-openhr", **{"link.return_value": COMPANY})
    with patch.object(onboarding, "_connector", return_value=connector):
        connected = onboarding.connect_company("Link existing Company", COMPANY, confirmed=True)
    assert connected["connection_status"] == "Company connected"
    before = setup_snapshot()
    connector.link.assert_called_once_with(COMPANY, before["request_id"])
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
    print("PASS: Baseline source saved the synthetic practice and T-13 record before registry existed")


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("seed", "migrated", "replay"))
    parser.add_argument("--sites-path", required=True)
    args = parser.parse_args()

    frappe.init(site=SITE, sites_path=args.sites_path)
    frappe.connect()
    frappe.set_user("Administrator")
    try:
        if frappe.conf.get("registry_bench_acceptance") != 1:
            raise frappe.PermissionError("PracticeLab upgrade fixture requires the disposable bench.")
        if args.phase == "seed":
            seed_source()
        else:
            verify_target(args.phase == "replay")
    finally:
        frappe.destroy()


if __name__ == "__main__":
    main()
