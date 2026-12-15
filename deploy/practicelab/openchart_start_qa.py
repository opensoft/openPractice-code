"""Isolated native QA. See openchart-start.md for fixture and site requirements."""

import json
import os
from pathlib import Path
import secrets
import subprocess
from uuid import uuid4

import frappe
from frappe.utils.password import update_password
import requests
import ehr_site_qa as qa

OWNER = "qa-workspace-owner@registry.test"
OTHER = "qa-other-owner@registry.test"
BROWSER = Path(__file__).with_name("openchart_start_browser.py")


def passed(phase, **details):
    print("V16QA", json.dumps(dict(phase=phase, **details)), flush=True)


def api(token, method, denied=False, **payload):
    with requests.Session() as session:
        session.trust_env = False
        result = session.post(
            qa.ORIGIN + "/api/method/open_practice.openchart_setup." + method,
            headers={"Host": qa.HOST["practice"], "Authorization": "token " + token},
            json=payload, allow_redirects=False, timeout=25,
        )
    if denied:
        assert result.status_code >= 400 and result.json().get("exc_type") in (
            "PermissionError", "ValidationError", "Refused",
        ), (method, result.status_code)
        return
    assert result.status_code == 200, (method, result.status_code, result.json().get("exc_type"))
    return result.json()["message"]


def browser(password):
    env = dict(os.environ, QA_START_OWNER=OWNER, QA_START_PASSWORD=password)
    job = subprocess.run(["/bin/sh", "/opt/isolated-pw/launch", "-u", str(BROWSER)],
                         env=env, capture_output=True, text=True, timeout=65)
    if job.returncode:
        import re
        frames = re.findall(r'openchart_start_browser.py", line (\d+)', job.stderr)
        codes = re.findall(r"AssertionError: \('([a-z]+)', (\d{3})\)", job.stderr)
        diagnostics = re.findall(r"ERR_[A-Z_]+|ENOTFOUND|ECONNREFUSED|[a-zA-Z]+Error:", job.stderr)
        raise AssertionError(("browser", frames, codes, diagnostics[-4:]))
    passed("my-practice", **json.loads(job.stdout.strip().splitlines()[-1]))


def signup():
    from open_practice import frappe_practice_onboarding as onboarding

    password = "Aa!4" + secrets.token_hex(24)
    with qa.site("practice"):
        credentials = {email: qa.provision_user(email, onboarding.ROLE) for email in (OWNER, OTHER)}
        update_password(OWNER, password)
    practices = {}
    for email, title in ((OWNER, "Synthetic Office"), (OTHER, "Synthetic Other")):
        with qa.site("practice"):
            frappe.set_user(email)
            onboarding.save_setup(title, "1 Synthetic Ave", title + " LLC", "Group")
            practices[email] = frappe.db.get_value(onboarding.DOCTYPE, {"practice_admin": email})
            assert practices[email]
    return credentials, practices, password


def case(visit):
    return frappe.get_doc({
        "doctype": "OpenPractice Billing Case", "chart_encounter_ref": visit, "coverage_verified": 1,
        "charges": [{"procedure_code": "99213", "charge": "149.90", "units": 1, "diagnosis_pointers": "1"}],
    })


def qualify():
    from open_chart.api.v1 import register_external_identifier
    from open_chart.ehr_transport import config as chart_config, channel
    from open_practice.billing import billing_facts
    from open_practice.ehr_wire import Refused
    from open_practice.openchart_setup import start
    from open_practice.tests.test_billing import SETTINGS

    keys, users, integrations = qa.provision(synthetic_workspace=True)
    for phase in ("frozen", "drain", "retired"):
        proof = qa.next_record(phase, keys)
        qa.stage(proof)
        qa.publish(proof)
        qa.stage(proof)
    for role in qa.HOST:
        with qa.site(role):
            assert frappe.conf.ehr_exchange["links"] == {}
            assert not frappe.db.sql("SELECT 1 FROM ehr_workspace")
    credentials, practices, password = signup()
    practice = practices[OWNER]
    api(credentials[OTHER], "start", True, practice=practice)
    api(users["practice"], "start", True, practice=practice)
    api(users["practice"], "prepare_synthetic_visit", True, practice=practice)
    passed("empty-pair", owners=2, preconfigured_links=0, unauthorized_start_blocked=True)

    if os.environ.get("QA_START_RETRY") == "1":
        with qa.site("practice"):
            frappe.set_user(OWNER)
            assert start(practice)["connected"]
            frappe.db.rollback()  # local crash after the successful remote commit
        with qa.site("chart"):
            assert len(frappe.db.sql("SELECT 1 FROM ehr_workspace")) == 1
        passed("remote-committed-local-rollback")
    ui_error = None
    try:
        browser(password)
    except AssertionError as error:
        passed("browser-failed", details=str(error))
        ui_error = error
    assert api(credentials[OWNER], "start", practice=practice) == {"connected": True}
    api(credentials[OTHER], "start", True, practice=practices[OTHER])
    api(credentials[OWNER], "prepare_synthetic_visit", True, practice=practice)
    api(users["practice"], "prepare_synthetic_visit", True, practice=practice)
    bindings = []
    for role in qa.HOST:
        with qa.site(role):
            bindings.append(frappe.db.sql("SELECT practice_ref,workspace_id,started_by FROM ehr_workspace"))
    assert bindings[0] == bindings[1] and len(bindings[0]) == 1
    passed("connected", matching_workspace=True, duplicate_count=0, second_practice_refused=True,
           missing_patient_held=True, owner_cannot_link=True)

    with qa.site("practice"):
        settings = frappe.get_single("OpenPractice EDI Settings")
        settings.update({**SETTINGS, "first_interchange_control": 500001})
        settings.save()
    with qa.site("chart"):
        patient = frappe.get_doc({"doctype": "OC Patient", "patient_name": "Synthetic Alpha"}).insert()
        match = register_external_identifier(patient.name, "SYN-PRACTICE", "openpractice",
                                             "BILLING-TEST-000001", "Synthetic QA registrar")
        assert match["status"] == "active"
    sample = api(users["practice"], "prepare_synthetic_visit", practice=practice)
    assert api(users["practice"], "prepare_synthetic_visit", practice=practice) == sample
    visit = sample["encounter"]
    assert visit == "SYN-" + bindings[0][0][1]
    qa.request("practice", "review", users["practice"], encounter=visit, deny=True)
    with qa.site("practice"):
        frappe.set_user(qa.ACTOR["practice"])
        try:
            billing_facts(visit)
        except Refused as reason:
            assert str(reason) == "no_billable_facts"
        else:
            raise AssertionError("unsigned facts")
        try:
            case(visit).insert()
        except (frappe.ValidationError, Refused):
            pass
        else:
            raise AssertionError("unsigned billing case")
        assert not frappe.db.count("OpenPractice Billing Case")
    passed("unsigned", billing_held=True, cases=0)
    payload = qa.snapshot()
    payload["encounter"]["id"] = payload["conditions"][0]["encounter_ref"] = visit
    event = str(uuid4())
    args = dict(encounter=visit, snapshot=payload, event=event)
    qa.request("chart", "sign", integrations["chart"], deny=True, **args)
    mid = qa.request("chart", "sign", users["chart"], **args)
    assert qa.request("chart", "sign", users["chart"], **args) == mid
    with qa.site("chart"):
        cfg = chart_config("chart")
        uid, = cfg["links"]
        assert cfg["links"][uid]["patient"] == patient.name
        signed = qa.source._snapshot(channel(cfg, uid, "2.0").scope, visit)["documentation_final"]
        assert signed["final"] and signed["signer_ref"] == "SYN-OPERATOR"
    review = qa.request("practice", "review", users["practice"], encounter=visit)
    assert review["diagnosis_count"] == 1
    with qa.site("practice"):
        frappe.set_user(qa.ACTOR["practice"])
        doc = case(visit).insert()
        assert doc.chart_revision == review["revision"] and doc.subscriber_ref == "BILLING-TEST-000001"
        doc.submit()
    with qa.site("practice"):
        assert frappe.db.count("OpenPractice Billing Case") == 1
        assert frappe.get_doc("OpenPractice Billing Case", doc.name).docstatus == 1
        assert not frappe.db.count("OpenPractice Claim Batch")
    passed("signed", final=True, matched=True, clinician_only=True, diagnoses=1, submitted_cases=1,
           claim_batches=0, clinical_facts="2.0")
    if ui_error:
        raise ui_error


if __name__ == "__main__":
    qa.main(qualify)
