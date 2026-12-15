"""Feature 004. Standalone worker for the disposable, synthetic QA bench only.

No HTTP entry point. Never enroll a shared site or accept operator-supplied hosts.
Run from the bench's sites directory as its unprivileged bench user.
"""

import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
import traceback

import frappe
from frappe.utils.password import encrypt

import ehr_site_qa as qa
from open_practice import ehr_store, openchart_setup, openchart_sites
from open_practice.ehr_history import fingerprint
from open_practice.ehr_wire import encode
from open_practice.frappe_practice_onboarding import DOCTYPE
from open_practice.openchart_reservation import destination, reference


def progress(phase, **details):
    print("V16QA", json.dumps(dict(phase=phase, **details)), flush=True)


def save_config(host, additions):
    path = qa.SITES / host / "site_config.json"
    qa.guard(not path.is_symlink() and path.is_file() and path.resolve() == path)
    values = json.loads(path.read_bytes())
    qa.guard("ehr_exchange" not in values)
    tmp = path.with_suffix(".workspace-new")
    with tmp.open("x") as output:
        json.dump(dict(values, **additions), output)
    tmp.replace(path)
    from frappe.config import clear_site_config_cache
    clear_site_config_cache()


def bootstrap_hub():
    """One platform opt-in. No chart site, user, link or practice is preallocated."""
    qa.opt_in()
    qa.guard(qa.RUN.is_dir() and not qa.RUN.is_symlink() and not list(qa.SITES.glob("oc-*.localhost")))
    with qa.site("practice"):
        qa.guard("ehr_exchange" not in frappe.conf and not frappe.db.count(DOCTYPE))
        ehr_store.create_tables()
        for table in ("control", "workspace", "chart_site", "audit", "receipts", "fact_history"):
            qa.guard(not frappe.db.sql(f"SELECT 1 FROM ehr_{table} LIMIT 1"))
    extra = {}
    if os.environ.get("QA_CLINICIAN_SSO") == "1":
        from openchart_registration import practice_settings

        extra = practice_settings()
    save_config(qa.HOST["practice"], dict(**extra,
        open_practice_practicelab=1, open_practice_novitas_test=1,
        ehr_exchange={"workspace_mode": openchart_sites.MODE},
    ))


def take():
    with qa.site("practice"):
        qa.guard(openchart_sites.enabled())
        rows = frappe.db.sql(
            """SELECT request_ref,hostname,setup_name,started_by FROM ehr_chart_site WHERE state='queued'
               ORDER BY created_at,request_ref LIMIT 1 FOR UPDATE""", as_dict=True,
        )
        if not rows:
            return None
        job = rows[0]
        qa.guard(job.hostname == destination(job.request_ref)[0])
        frappe.db.sql("UPDATE ehr_chart_site SET state='provisioning' WHERE request_ref=%s",
                      (job.request_ref,))
        return job


def create_site(ref):
    """Run Frappe's new-site command in a fresh process. No secret in process arguments."""
    from frappe.utils.bench_helper import get_app_groups

    qa.opt_in()
    host, database = destination(ref)
    qa.guard(Path.cwd() == qa.SITES and not (qa.SITES / host).exists())
    get_app_groups()["frappe"].main(args=[
        "new-site", host, "--db-name", database, "--mariadb-user-host-login-scope=%",
        "--admin-password", "Aa1!" + secrets.token_hex(24),
        "--db-root-password", os.environ["REGISTRY_DB_ROOT_PASSWORD"],
    ], standalone_mode=False)


def install_site(job):
    from open_chart import ehr_store as chart_store

    host, database = destination(job.request_ref)
    qa.guard(host == job.hostname and not os.path.lexists(qa.SITES / host))
    for stage, args in (
        ("new-site", [sys.executable, "-B", __file__, "--create", job.request_ref]),
        ("install-chart", ["bench", "--site", host, "install-app", "open_chart"]),
    ):
        progress(stage)
        result = subprocess.run(args, cwd=qa.SITES, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=600)
        if result.returncode:
            raise RuntimeError(stage)
    qa.HOST["chart"] = host
    with qa.site("chart"):
        qa.guard(frappe.db.sql("SELECT DATABASE()")[0][0] == database and "ehr_exchange" not in frappe.conf)
        chart_store.create_tables()
        if os.environ.get("QA_CLINICIAN_SSO") == "1":
            frappe.get_doc(dict(doctype="Role", role_name="OpenChart Clinician", desk_access=0)).insert()
        qa.guard(not frappe.db.count("OC Patient"))


def enroll(job):
    """Use a separate integration principal, biller and pair proof for each reservation."""
    ref = job.request_ref
    accounts = {"practice": f"service-{ref[:18]}@registry.test", "chart": qa.INTEGRATION}
    operators = {"practice": f"biller-{ref[:18]}@registry.test", "chart": qa.ACTOR["chart"]}
    tokens, keys = {}, {}
    for role in ("practice", "chart"):
        with qa.site(role):
            qa.guard(not frappe.db.exists("User", accounts[role]) and not frappe.db.exists("User", operators[role]))
            tokens[role] = qa.provision_user(accounts[role])
            qa.provision_user(operators[role], "Synthetic " + role)
            if role == "practice":
                frappe.get_doc("User", operators[role]).add_roles("OpenPractice Test Biller", "OpenPractice Billing Evidence")
        keys[role] = qa.Ed25519PrivateKey.generate()
    qa.CURRENT = qa.RUN / (job.hostname + ".json")
    qa.guard(not qa.CURRENT.exists())
    shared = dict(
        tenant="SYN-" + ref, practice="SYN-PRACTICE-" + ref, chart="SYN-CHART-" + ref,
        current_record=str(qa.CURRENT), transport_key=secrets.token_hex(32), link_key=secrets.token_hex(32),
        links={}, workspace_mode="synthetic-qa", patient_link_pin=qa.clinks.PIN,
        approvers={name: qa.b64(key.public_key().public_bytes(qa.Encoding.Raw, qa.PublicFormat.Raw))
                   for name, key in keys.items()},
    )

    def peer(role, other):
        return dict(shared, role=role, local_site=qa.HOST[role], peer_site=qa.HOST[other],
                    integration_user=accounts[role], peer_token=tokens[other], origin=qa.ORIGIN,
                    link_operators=[operators[role]], operators={operators[role]: "SYN-OPERATOR"},
                    operator_role="Synthetic " + role)

    cfg = peer("practice", "chart")
    pair = qa.practice_control.pair_id(cfg)
    config = {"ehr_exchange": peer("chart", "practice")}
    if os.environ.get("QA_CLINICIAN_SSO") == "1":
        from openchart_registration import register

        config["openchart_oidc"] = register(job.hostname)
        progress("chart-client-registered")
    save_config(job.hostname, config)
    with qa.site("practice"):
        frappe.db.sql(
            """UPDATE ehr_chart_site SET pair=%s,operator=%s,integration_user=%s
               WHERE request_ref=%s AND state='provisioning' AND pair IS NULL""",
            (pair, operators["practice"], accounts["practice"], ref),
        )
    proof = qa.approvals(dict(pair=pair, contract=qa.CONTRACT, pins=qa.PINS,
                              legacy_reconciled=True, sequence=1, previous=None,
                              phase="legacy", entries={}, closed={}), keys)

    def stage(record):
        with qa.site("chart"):
            qa.chart_control.install(record)
        with qa.site("practice"):
            qa.practice_control.install(record, site_pair=cfg)

    qa.publish(proof)
    stage(proof)
    for phase in ("frozen", "drain", "retired"):
        proof = qa.next_record(phase, keys)
        stage(proof)
        qa.publish(proof)
        stage(proof)
    return cfg


def connect(job, cfg):
    with qa.site("practice"):
        doc = frappe.get_doc(DOCTYPE, job.setup_name, for_update=True)
        qa.guard(reference(doc) == job.request_ref and
                 job.started_by == fingerprint([job.request_ref, doc.practice_admin]))
        qa.guard(openchart_sites.read(doc, lock=True)["state"] == "provisioning")
        ref = openchart_setup._ref(cfg, doc)
        row = openchart_setup.workspace(cfg, lock=True)
        if not row:
            openchart_setup._activate(cfg, ref, row, "start", owner=doc.practice_admin)
            row = openchart_setup.workspace(cfg, lock=True)
        qa.guard(row and row.practice_ref == ref)
        frappe.db.sql(
            """UPDATE ehr_chart_site SET route_data=%s,state='connected'
               WHERE request_ref=%s AND pair=%s AND state='provisioning'""",
            (encrypt(encode(cfg).decode()), job.request_ref, qa.practice_control.pair_id(cfg)),
        )
        qa.guard(openchart_sites.read(doc, lock=True)["connected"])


def run(limit):
    qa.opt_in()
    qa.guard(Path.cwd() == qa.SITES and qa.RUN.is_dir() and not qa.RUN.is_symlink())
    completed = 0
    while not limit or completed < limit:
        job = take()
        if not job:
            time.sleep(1)
            continue
        try:
            install_site(job)
            progress("enroll-chart")
            cfg = enroll(job)
            connect(job, cfg)
            completed += 1
            progress("peer-confirmed", ready=completed)
        except Exception as error:
            with qa.site("practice"):
                frappe.db.sql(
                    """UPDATE ehr_chart_site SET state='failed'
                       WHERE request_ref=%s AND state='provisioning'""", (job.request_ref,),
                )
            frames = [Path(f.filename).name + ":" + str(f.lineno) for f in traceback.extract_tb(error.__traceback__)]
            progress("provision-failed", kind=type(error).__name__, frames=frames[-8:])
            if limit:
                raise


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", type=int, default=0)
    parser.add_argument("--create")
    options = parser.parse_args()
    if options.create:
        create_site(options.create)
    else:
        run(options.jobs)
