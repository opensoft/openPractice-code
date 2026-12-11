"""PracticeLab QA staffing runs for an administrator's own synthetic Company."""

import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from time import time
from uuid import uuid4

import frappe
from redis.exceptions import LockError

from open_practice import qa_teams_auth
from open_practice.frappe_practice_onboarding import DOCTYPE, require_admin
from open_practice.frappe_session_desk import APPOINTMENT, APPOINTMENT_REFERENCE, FACILITY
from open_practice.frappe_session_desk import enabled as practicelab_enabled
from open_practice.qa_staffing_bookings import procedure_demand
from open_practice.qa_staffing_results import (
    EVENT_FIELDS,
    TIMED_OUT_DETAIL,
    completed_snapshot,
    latest_completed,
    public_failure_detail,
    save_completed,
)
from open_practice.session_desk import local_booking_minute
from open_practice.session_desk_staffing import PROCEDURE_VISIT, SCHEDULE_ZONE, staffing_date


PROVIDERS = ("T-26", "T-13")
ACTIVE = ("Sign in to Teams", "Queued", "Running")
RESULT_TTL = 86400
AUTH_TTL = 900
JOB_TIMEOUT = 360
BOOKING_FIELDS = ["name", "day", "slot", "location", "visit_type"]


def settings():
    if frappe.local.site != "practicelab.opensoft.dev" or not practicelab_enabled():
        return None
    config = frappe.conf.get("open_practice_staffing_qa") or {}
    if frappe.session.user in config.get("operators", ()):
        return config
    return None


def _require():
    require_admin()
    config = settings()
    if config is None:
        raise frappe.PermissionError
    return config


def _company():
    setup = frappe.db.get_value(DOCTYPE, {"practice_admin": frappe.session.user}, [
        "legal_entity_name", "openhr_company", "openhr_site", "connection_mode", "connection_status",
    ], as_dict=True)
    if (setup and setup.connection_status == "Company connected" and setup.connection_mode == "Create Company"
            and setup.openhr_site == "openhr.practicelab.internal" and setup.openhr_company == setup.legal_entity_name
            and (setup.openhr_company or "").startswith("Synthetic ")):
        return setup.openhr_company
    return None


def _keys(provider):
    if provider not in PROVIDERS:
        frappe.throw("Choose T-26 or T-13.")
    return (f"openpractice:staffing-qa:{frappe.session.user}:{provider}", f"openpractice:staffing-qa:{provider}:lock")


def _get(key):
    return frappe.cache.get_value(key, expires=True)


def _put(key, result, status=None, **values):
    if status:
        result.update(status=status, updated=time())
    result.update(values)
    frappe.cache.set_value(key, result, expires_in_sec=RESULT_TTL)


def _current_run(provider, company, *, retry_save=False):
    key, _ = _keys(provider)
    live = _get(key)
    completed = latest_completed(provider, company)
    if (live and live["company"] == company
            and (not completed or (live["id"] != completed["id"]
                                   and live["updated"] > completed["updated"]))):
        if retry_save and live["status"] not in ACTIVE:
            save_completed(provider, live)
        return live
    return completed


def _finish(provider, result, status, **values):
    if status == "Failed":
        values["detail"] = public_failure_detail(values.get("detail"))
    key, _ = _keys(provider)
    result.update(status=status, updated=time(), authorization=None, **values)
    snapshot = completed_snapshot(result)
    _put(key, snapshot)
    save_completed(provider, snapshot)


def _expired(run):
    duration = AUTH_TTL if run["status"] == "Sign in to Teams" else JOB_TIMEOUT + 30
    return time() - run["updated"] >= duration


def _enqueue(provider, key, result):
    _put(key, result, "Queued", authorization=None)
    try:
        frappe.enqueue("open_practice.frappe_staffing_qa.run_job", queue="long", timeout=JOB_TIMEOUT,
                       provider=provider, run_id=result["id"])
    except Exception:
        frappe.cache.delete_value(key + ":authorization")
        _finish(provider, result, "Failed", detail="The PracticeLab worker could not queue this run.")


def _expire_current(provider, company, run):
    if frappe.request.method == "GET":
        return dict(run, status="Failed", authorization=None, detail=TIMED_OUT_DETAIL)
    key, _ = _keys(provider)
    try:
        with frappe.cache.lock(key + ":start", timeout=30, blocking_timeout=2):
            current = _current_run(provider, company)
            if current and current["status"] in ACTIVE and _expired(current):
                frappe.cache.delete_value(key + ":authorization")
                _finish(provider, current, "Failed", detail=TIMED_OUT_DETAIL)
            return current
    except LockError:
        return _current_run(provider, company)


@frappe.whitelist(methods=["GET", "POST"])
def overview():
    _require()
    company = _company()
    runs = {}
    for provider in PROVIDERS:
        run = _current_run(provider, company, retry_save=frappe.request.method == "POST") if company else None
        if run and run["status"] in ACTIVE and _expired(run):
            run = _expire_current(provider, company, run)
        if run:
            runs[provider] = run
    return {"company": company, "runs": runs, "today": datetime.now(SCHEDULE_ZONE).date().isoformat()}


@frappe.whitelist(methods=["GET"])
def booking_options(day):
    _require()
    if not _company():
        raise frappe.PermissionError
    try:
        day = staffing_date(day)
    except ValueError as error:
        frappe.throw(str(error))
    rows = frappe.get_all(APPOINTMENT, filters={"day": day, "visit_type": PROCEDURE_VISIT},
                          fields=BOOKING_FIELDS, order_by="slot, location, name")
    locations = {row.location for row in rows}
    labels = {}
    if locations:
        labels = {row.name: row.label for row in frappe.get_all(
            FACILITY, filters={"name": ["in", sorted(locations)]}, fields=["name", "label"])}
    return [{"reference": row.name, "time": row.slot, "local_minute": local_booking_minute(row.slot),
             "location": row.location, "location_name": labels.get(row.location) or row.location} for row in rows]


def _selected_bookings(booking_ids):
    if (not isinstance(booking_ids, list) or len(booking_ids) != 2
            or any(not isinstance(value, str) or not re.fullmatch(APPOINTMENT_REFERENCE, value)
                   for value in booking_ids)):
        raise ValueError("Select two different saved procedure bookings.")
    rows = frappe.get_all(APPOINTMENT, filters={"name": ["in", booking_ids]},
                          fields=[*BOOKING_FIELDS, "staffing_windows"], order_by="name")
    bookings = [dict(row, day=str(row.day)) for row in rows]
    for booking in bookings:
        if not booking["staffing_windows"]:
            booking.pop("staffing_windows")
    procedure_demand(bookings)
    return bookings


@frappe.whitelist(methods=["POST"])
def start(provider, booking_ids=None):
    config = _require()
    company = _company()
    if not company:
        frappe.throw("Create and connect your own openHR Company with a name that starts with Synthetic.")
    key, _ = _keys(provider)
    try:
        bookings = _selected_bookings(booking_ids)
    except ValueError as error:
        frappe.throw(str(error))
    try:
        with frappe.cache.lock(key + ":start", timeout=30, blocking_timeout=2):
            current = _current_run(provider, company, retry_save=True)
            if current and current["status"] in ACTIVE:
                if not _expired(current):
                    return current
                frappe.cache.delete_value(key + ":authorization")
                _finish(provider, current, "Failed", detail=TIMED_OUT_DETAIL)
            result = {"id": uuid4().hex, "company": company, "bookings": bookings, "events": []}
            if provider == "T-26":
                _enqueue(provider, key, result)
                return result

            try:
                device = qa_teams_auth.begin(config["teams"], "manager")
            except (RuntimeError, ValueError, OSError, KeyError):
                _finish(provider, result, "Failed", detail="Microsoft QA sign-in could not start.")
                return result
            frappe.cache.set_value(key + ":authorization", {"device": device, "tokens": {}}, expires_in_sec=AUTH_TTL)
            _put(key, result, "Sign in to Teams", authorization=qa_teams_auth.authorization(device, config["teams"]))
            return result
    except LockError:
        frappe.throw("The run is starting. Refresh its status in a moment.")


@frappe.whitelist(methods=["POST"])
def poll_teams(run_id):
    config = _require()
    key, _ = _keys("T-13")
    secret_key = key + ":authorization"
    try:
        with frappe.cache.lock(key + ":start", timeout=36, blocking_timeout=2):
            company = _company()
            result = _current_run("T-13", company) if company else None
            if not result or result["id"] != run_id:
                raise frappe.PermissionError
            if result["status"] != "Sign in to Teams":
                return result
            state = _get(secret_key)
            try:
                if not state:
                    raise qa_teams_auth.DeviceSignInError("Microsoft sign-in expired. Start T-13 again.")
                token = qa_teams_auth.poll(config["teams"], state["device"])
                if token:
                    role = state["device"]["role"]
                    state["tokens"][role] = token
                    if role == "float":
                        frappe.cache.set_value(secret_key, state["tokens"], expires_in_sec=AUTH_TTL)
                        _enqueue("T-13", key, result)
                        return result
                    device = state["device"] = qa_teams_auth.begin(config["teams"], "float")
                    _put(key, result, "Sign in to Teams", authorization=qa_teams_auth.authorization(device, config["teams"]))
                frappe.cache.set_value(secret_key, state, expires_in_sec=AUTH_TTL)
            except (RuntimeError, ValueError, OSError, KeyError) as error:
                detail = str(error) if isinstance(error, qa_teams_auth.DeviceSignInError) else "Microsoft QA sign-in was interrupted."
                frappe.cache.delete_value(secret_key)
                _finish("T-13", result, "Failed", detail=detail)
            return result
    except LockError:
        company = _company()
        return _current_run("T-13", company) if company else None


def _openhr(config, company, contracts, bookings, progress):
    response = subprocess.run(
        [sys.executable, "-m", "open_practice.qa_openhr"],
        input=json.dumps({"company": company, "contracts": contracts, "actors": config["openhr_actors"],
                          "bookings": bookings}),
        capture_output=True, text=True, cwd=str(Path(frappe.get_site_path()).resolve().parent),
        timeout=JOB_TIMEOUT - 30,
    )
    if response.returncode:
        if response.stderr:
            # Record the exception type without persisting provider bodies or credentials.
            tail = response.stderr.strip().splitlines()[-1].split(":", 1)[0]
            raise RuntimeError(f"Native openHR QA could not complete ({tail[:80]}).")
        raise RuntimeError("Native openHR QA could not complete.")
    *events, passed = (json.loads(row) for row in response.stdout.splitlines())
    for event in events:
        progress(**event)
    return passed


def run_job(provider, run_id):
    config = _require()
    key, lock = _keys(provider)
    result = _get(key)
    if not result or result["id"] != run_id or result["status"] != "Queued":
        return
    try:
        with frappe.cache.lock(f"{key}:run:{run_id}", timeout=JOB_TIMEOUT + 30, blocking_timeout=2):
            result = _get(key)
            if result and result["id"] == run_id and result["status"] == "Queued":
                _run_queued(config, provider, key, lock, result)
    except LockError:
        # A second delivery must leave the first worker's run and sign-in state intact.
        return


def _run_queued(config, provider, key, lock, result):
    secret_key = key + ":authorization"

    def progress(**event):
        # Keep provider object IDs and authentication data out of the UI results.
        result["events"].append({field: event[field] for field in EVENT_FIELDS if field in event})
        _put(key, result)

    try:
        with frappe.cache.lock(lock, timeout=JOB_TIMEOUT + 30, blocking_timeout=2):
            with frappe.cache.lock(key + ":start", timeout=30, blocking_timeout=2):
                current = _get(key)
                if not current or current["id"] != result["id"] or current["status"] != "Queued":
                    return
                _put(key, result, "Running")
            company = _company()
            if not company or company != result["company"]:
                raise RuntimeError("The synthetic Company connection changed before the run.")
            saved = result.get("bookings") or []
            try:
                bookings = _selected_bookings([row["name"] for row in saved])
            except ValueError:
                raise RuntimeError("The saved bookings changed. Select the bookings again.") from None
            if bookings != saved:
                raise RuntimeError("The saved bookings changed. Select the bookings again.")
            contracts = str(Path(frappe.get_site_path("private", "staffing-qa", "contracts")).resolve())
            if provider == "T-26":
                final = _openhr(config, company, contracts, bookings, progress)
            else:
                from open_practice import qa_teams

                tokens = _get(secret_key)
                if not tokens:
                    raise qa_teams_auth.DeviceSignInError("Microsoft sign-in expired. Start T-13 again.")
                frappe.cache.delete_value(secret_key)
                final = qa_teams.run(config["teams"], tokens, contracts_dir=contracts,
                                     progress=progress, interval=procedure_demand(bookings))
    except LockError:
        status = "Failed"
        values = {"detail": "This live provider already has a QA run in progress. Try again shortly."}
    except Exception as error:
        status, values = "Failed", {"detail": str(error)}
    else:
        status, values = "Passed", {"outcome": final}
    with frappe.cache.lock(key + ":start", timeout=30, blocking_timeout=2):
        current = _get(key)
        if current and current["id"] == result["id"] and current["status"] in ACTIVE:
            frappe.cache.delete_value(secret_key)
            _finish(provider, result, status, **values)
