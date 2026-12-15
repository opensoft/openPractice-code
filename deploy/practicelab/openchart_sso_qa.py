"""Synthetic provider proof. Never send account material to runner output."""

import json
import os
from pathlib import Path
import re
import subprocess

import frappe
import ehr_site_qa as qa
from openchart_start_qa import api, passed, OWNER


def exercise(owners, credentials, rows):
    from open_practice.frappe_account_signup import ACCESS, _new_website_user
    from open_practice.frappe_keycloak import _bind
    from open_practice.openchart_provider import available

    fixture = json.loads(Path("/workspace/qa-oidc.json").read_bytes())
    provider = fixture["provider"]
    offices = [dict(practice=o["practice"], title=o["title"], host=r.hostname)
               for o, r in zip(owners, rows, strict=True)]
    with qa.site("practice"):
        _new_website_user(provider, "/my-practices")
        _bind(provider, fixture["issuer"], fixture["subject"])
        for office in offices:
            frappe.get_doc(dict(doctype=ACCESS, member=provider, email=provider,
                                practice=office["practice"])).insert()
        frappe.set_user(OWNER)
        assert not available(offices[0]["practice"])
    passed("provider-fixture", memberships=2, owner_only_denied=True)
    env = dict(os.environ, QA_OFFICES=json.dumps(offices))
    with subprocess.Popen(["/bin/sh", "/opt/isolated-pw/launch", "-u",
                           str(Path(__file__).with_name("openchart_sso_browser.py"))],
                          env=env, text=True, stdin=subprocess.PIPE,
                          stderr=subprocess.PIPE, stdout=subprocess.PIPE) as browser:
        line = browser.stdout.readline().strip()
        if line == "REMOVE_FIRST":
            with qa.site("practice"):
                frappe.db.delete(ACCESS, {"practice": offices[0]["practice"], "member": provider})
            browser.stdin.write("REMOVED\n")
            browser.stdin.flush()
        out, err = browser.communicate(timeout=100)
        if browser.returncode or line != "REMOVE_FIRST":
            frames = re.findall(r'openchart_sso_browser.py", line (\d+)', err)
            errors = re.findall(r"ERR_[A-Z_]+|[a-zA-Z]+Error:|[A-Z_]+_FAILED", err)
            raise AssertionError(("clinician browser", frames, errors[-3:]))
        result = json.loads(out.strip().splitlines()[-1])
    for office in offices:
        qa.HOST["chart"] = office["host"]
        with qa.site("chart"):
            users = frappe.db.sql("SELECT local_user FROM ehr_clinician")
            assert len(users) == 1
            roles = set(frappe.get_roles(users[0][0]))
            assert "OpenChart Clinician" in roles
            assert not {"System Manager", "Synthetic chart", "OpenPractice Test Biller"} & roles
    passed("clinician-sso", **result, one_user_per_site=True, limited_role=True)
