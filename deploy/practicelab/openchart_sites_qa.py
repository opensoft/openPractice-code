"""Feature 004. Start with just the practice site. All data and actors are synthetic."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

import frappe
from frappe.utils.password import update_password

import ehr_site_qa as qa
from openchart_start_qa import OTHER, OWNER, api, passed, signup

HERE = Path(__file__).parent


def check_browser(owners, password):
    env = dict(os.environ, QA_OWNERS=json.dumps(owners), QA_START_PASSWORD=password)
    worker = subprocess.Popen([sys.executable, "-B", str(HERE / "openchart_provision.py"), "--jobs", "2"])
    try:
        with subprocess.Popen(["/bin/sh", "/opt/isolated-pw/launch", "-u",
                               str(HERE / "openchart_sites_browser.py")],
                              env=env, text=True, stderr=subprocess.PIPE, stdout=subprocess.PIPE) as browser:
            for _ in range(1000):
                if worker.poll() not in (None, 0):
                    browser.terminate()
                    raise AssertionError("provisioner failed")
                try:
                    out, err = browser.communicate(timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    continue
            else:
                browser.kill()
                raise AssertionError("browser timeout")
            if browser.returncode:
                frames = re.findall(r'openchart_sites_browser.py", line (\d+)', err)
                kinds = re.findall(r"ERR_[A-Z_]+|[a-zA-Z]+Error:", err)
                raise AssertionError(("browser", frames, kinds[-4:]))
            passed("two-owner-browser", **json.loads(out.strip().splitlines()[-1]))
        assert worker.wait(timeout=25) == 0
    finally:
        if worker.poll() is None:
            worker.terminate()
            worker.wait(timeout=20)


def inspect_sites(owners, credentials):
    from open_practice.openchart_sites import reference

    allocations = []
    with qa.site("practice"):
        rows = frappe.db.sql("SELECT * FROM ehr_chart_site", as_dict=True)
        assert len(rows) == 2 and all(row.state == "connected" for row in rows)
        assert len({r.hostname for r in rows}) == len({r.pair for r in rows}) == 2
        assert len({r.integration_user for r in rows}) == len({r.operator for r in rows}) == 2
        assert len(frappe.db.sql("SELECT 1 FROM ehr_workspace")) == 2
        for owner in owners:
            doc = frappe.get_doc("OpenPractice Practice Setup", owner["practice"])
            row, = [r for r in rows if r.request_ref == reference(doc)]
            workspace, = frappe.db.sql("SELECT workspace_id FROM ehr_workspace WHERE pair=%s", (row.pair,))
            allocations.append((row, workspace[0]))
    assert allocations[0][1] != allocations[1][1]
    assert set(item.name for item in qa.SITES.glob("oc-*.localhost")) == {r.hostname for r in rows}
    databases = set()
    for owner, (row, workspace) in zip(owners, allocations, strict=True):
        retry = api(credentials[owner["login"]], "start", practice=owner["practice"])
        assert retry == {"connected": True, "state": "connected"}
        qa.HOST["chart"] = row.hostname
        with qa.site("chart"):
            assert "open_chart" in frappe.get_installed_apps()
            database = frappe.db.sql("SELECT DATABASE()")[0][0]
            assert database == frappe.conf.db_name
            databases.add(database)
            assert frappe.conf.ehr_exchange["peer_site"] == qa.HOST["practice"]
            assert not frappe.db.count("OC Patient")
            binding, = frappe.db.sql("SELECT pair,workspace_id FROM ehr_workspace")
            assert tuple(binding) == (row.pair, workspace)
    assert len(databases) == 2
    with qa.site("practice"):
        assert frappe.conf.db_name not in databases
        assert len(frappe.db.sql("SELECT 1 FROM ehr_chart_site")) == 2
        assert len(frappe.db.sql("SELECT 1 FROM ehr_control")) == 2
    passed("isolated-sites", chart_sites=2, chart_databases=2, matching_workspaces=2,
           separate_integration_users=True, duplicate_sites=0)
    return [row for row, _ in allocations]


def clinical_check(owners, rows):
    from open_chart.api.v1 import register_external_identifier
    from open_practice.openchart_setup import prepare_synthetic_visit
    from open_practice.ehr_site import review
    from open_practice.ehr_wire import Refused

    def held(visit):
        try:
            review(visit)
        except Refused as error:
            return str(error)
        raise AssertionError("unexpected billing release")

    visits = []
    for index, (owner, row) in enumerate(zip(owners, rows, strict=True)):
        qa.HOST["chart"] = row.hostname
        with qa.site("chart"):
            office = "Synthetic Site " + str(index)
            patient = frappe.get_doc({"doctype": "OC Patient", "patient_name": office}).insert()
            receipt = register_external_identifier(patient.name, frappe.conf.ehr_exchange["practice"],
                                                   "openpractice", "BILLING-TEST-000001", "QA registrar")
            assert receipt["status"] == "active"
        with qa.site("practice"):
            frappe.set_user(row.operator)
            qa.refuse(lambda: prepare_synthetic_visit(owners[1 - index]["practice"]))
            visits.append(prepare_synthetic_visit(owner["practice"])["encounter"])
        with qa.site("practice"):
            frappe.set_user(row.operator)
            assert held(visits[index]) == "no_billable_facts"
    assert visits[0] != visits[1]
    for i, row in enumerate(rows):
        qa.HOST["chart"] = row.hostname
        with qa.site("chart"):
            assert frappe.get_all("OC Patient", pluck="patient_name") == ["Synthetic Site " + str(i)]
            frappe.set_user(qa.ACTOR["chart"])
            visit = visits[i]
            payload = qa.snapshot()
            payload["encounter"]["id"] = payload["conditions"][0]["encounter_ref"] = visit
            assert qa.source.sign(visit, str(uuid4()), payload)
        for idx, current in enumerate(rows):
            with qa.site("practice"):
                frappe.set_user(current.operator)
                assert held(visits[1 - idx]) == "binding_required"
                if idx <= i:
                    assert review(visits[idx])["diagnosis_count"] == 1
                else:
                    assert held(visits[idx]) == "no_billable_facts"
    with qa.site("practice"):
        assert not frappe.db.count("OpenPractice Claim Batch")
    passed("clinical-isolation", same_local_subscriber=True, separate_patient_records=True,
           wrong_practice_blocked=True, cross_reads_refused=True, first_signature_released_only_first=True,
           independent_signatures=2, claim_batches=0)


def qualify():
    from open_practice.frappe_account_signup import ACCESS

    assert not list(qa.SITES.glob("oc-*.localhost"))
    credentials, practices, password = signup()
    owners = [dict(login=user, practice=practices[user], title=title)
              for user, title in [(OWNER, "Synthetic Office LLC"), (OTHER, "Synthetic Other LLC")]]
    with qa.site("practice"):
        update_password(OTHER, password)
        frappe.get_doc(dict(doctype=ACCESS, practice=practices[OTHER], member=OWNER, email=OWNER)).insert()
        assert not frappe.db.sql("SELECT 1 FROM ehr_chart_site")
    for method in ("start", "status"):
        api(credentials[OWNER], method, True, practice=practices[OTHER])
    passed("before-start", chart_sites=0, practices=2, provider_start_and_status_refused=True)
    check_browser(owners, password)
    rows = inspect_sites(owners, credentials)
    clinical_check(owners, rows)
    if os.environ.get("QA_CLINICIAN_SSO") == "1":
        from openchart_sso_qa import exercise

        exercise(owners, credentials, rows)


if __name__ == "__main__":
    qa.main(qualify, sites_only=True)
