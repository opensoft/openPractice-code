"""Private T026 bench endpoint. Only copied to the temporary acceptance container."""

from collections import namedtuple
from dataclasses import asdict
import json
from pathlib import Path
import time
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken
import frappe
from werkzeug.wrappers import Response

import installed_recovery as fixture
import t026_store
from open_practice.patient_portal.registry_email import RegistryContacts
from open_practice.patient_portal.registry_sessions import Publication, RegistrySchedule
from open_practice.registry.frappe_context import resolve_staff_actor
from open_practice.patient_portal.views import Context, Screen
from open_practice.patient_portal.identity import Keycloak
from open_practice.patient_portal.workflows import Held, InvitationUnavailable, Portal, digest, opaque, require
from open_practice.registry import audit, patients
from open_practice.registry.api import v1
from open_practice.registry.context import RegistryAccessDenied

PATH = "/api/method/open_practice._t026.screen"
ORIGIN = "https://127.0.0.1:8443"
PATIENT = "synthetic.portal@registry.test"
SHARED = "synthetic.household@registry.test"
COOKIE = "__Host-t026"
KEY = Path("/tmp/t026-fixture.key")
FAULT = Path("/tmp/t026-interruption")
TTL = 900
# The private bench maps fixture sessions. No external login runs here.
IDP = Keycloak("https://identity.test/realms/test", "synthetic-portal")


def cipher():
    t026_store.check_site()
    return Fernet(KEY.read_bytes())


def retain(medium, destination, value):
    """The local inbox accepts delivery in the issuing transaction."""
    if medium == "assisted":
        require(destination == fixture.STAFF and frappe.session.user == fixture.bench.REGISTRAR)
        # The owner has staged the invitation in this transaction. Bind one
        # private handoff to its reference, never to a global waiting slot.
        rows = frappe.db.sql(
            "SELECT id FROM t026_invites WHERE actor=%s AND assisted=1 AND state='sent' AND secret=%s FOR UPDATE",
            (destination, digest(value)),
        )
        require(len(rows) == 1)
        frappe.db.sql("INSERT INTO t026_handoff (invitation, sealed) VALUES (%s, %s)",
                      (rows[0][0], cipher().encrypt(value.encode()).decode()))
        return
    expected = {"email": fixture.EMAIL, "visit": fixture.EMAIL, "payment": fixture.SMS}
    require(medium in expected and destination == expected[medium])
    use_mail = frappe.conf.get("t026_invitation_inbox") == "mailpit"
    if use_mail:
        import t026_mail

    # An account-free payment text stays in the sealed synthetic inbox.
    payload = t026_mail.guest_message(medium, value) if use_mail and medium == "payment" else value
    body = cipher().encrypt(json.dumps([medium, payload]).encode()).decode()
    frappe.db.sql("INSERT INTO t026_inbox (channel, payload) VALUES (%s, %s)", (medium, body))
    # The private controller can interrupt a partial write before acceptance.
    if medium == "email" and FAULT.exists() and FAULT.read_text() == "delivery-timeout":
        FAULT.unlink()
        raise TimeoutError()
    if use_mail and medium in ("email", "visit"):
        t026_mail.on_commit(destination, value, medium)


class WebConnection(t026_store.Connection):
    def commit(self):
        # Only the external test controller can schedule a one-shot interruption.
        fault = FAULT.read_text() if FAULT.exists() else None
        if fault:
            FAULT.unlink()
        if fault == "before":
            raise InterruptedError()
        super().commit()
        if fault == "after":
            raise InterruptedError()


def schedule(db):
    clinic = Publication(fixture.bench.RENDERER, "clinic", "in-person")
    return RegistrySchedule(db, {key: clinic for key in ("s", "next", "move", "noon", "later")})


# Shape consumed by the journal writer only. These are references, never staff grants.
Viewer = namedtuple("Viewer", "practice_id office_id roster_id role")


def prepared(actor, action, subjects):
    """One protected response prepared under the practice lock, before commit.

    Use the private journal writer only in this fixture. The normal registry
    interface labels events as staff API calls. A lost reply can follow commit.
    """
    t026_store.check_site()
    require((actor.practice_id, actor.office_id) == (fixture.A, fixture.OFF))
    audit._append_event(actor, "portal_" + action, uuid4().hex, subjects,
                        "prepared", {}, source="patient_portal")


class WebPortal(Portal):
    # Each screen request owns a new instance. Several reads can build one page.
    disclosure = None
    download = None

    def roster(self, actor, *, patient=None):
        rows = super().roster(actor, patient=patient)
        staff = fixture.actor()
        require(actor == staff.roster_id)
        if rows:
            self.disclosure = (staff, "staff_list", [row["id"] for row in rows])
        return rows

    def bound(self, epoch):
        person = super().bound(epoch)
        viewer = Viewer(person["practice"], person["office"], digest("activation:" + epoch), "portal_patient")
        self.disclosure = (viewer, "record", [person["id"]])
        return person

    def _grant(self, secret, purpose):
        person, link, resource = super()._grant(secret, purpose)
        # The link reference is independent of the guest's secret.
        require(link["purpose"] in ("visit", "payment"))
        viewer = Viewer(person["practice"], person["office"], link["id"], "portal_guest")
        self.disclosure = (viewer, "guest_" + link["purpose"], [person["id"]])
        return person, link, resource

    def audit(self, actor, patient, action, outcome):
        super().audit(actor, patient, action, outcome)
        if actor == "patient" and action in ("document", "calendar"):
            self.download = {("document", "Statement"): "statement", ("document", "Receipt"): "receipt",
                             ("calendar", "download"): "calendar"}[action, outcome]

    def record_response(self, result):
        require(isinstance(result, tuple) == bool(self.download))
        if self.disclosure:
            actor, action, subjects = self.disclosure
            prepared(actor, self.download or action, subjects)
        else:
            require(not self.download)

    def staff(self, actor, patient, capability):
        person = super().staff(actor, patient, capability)
        if capability == "schedule":
            try:
                grant = resolve_staff_actor(
                    frappe.session.user, practice_id=person["practice"], office_id=person["office"],
                    capability="session.schedule", for_update=True,
                )
            except RegistryAccessDenied:
                raise Held() from None
            require(grant.roster_id == actor)
        return person

    def patient(self, key, *, portal=True):
        person = super().patient(key, portal=portal)
        try:
            live = patients.get_patient(fixture.A, key)
        except (patients.PatientNotFound, TimeoutError, ConnectionError):
            # Let both staff paths retire the attempt before the registry recovers.
            raise Held() from None
        require(live["active"] and live["patient_id"] == key and live["practice_id"] == person["practice"] == fixture.A
                and live["office_id"] == person["office"] == fixture.OFF)
        return person


class FormScreen(Screen):
    def patient(self, op, data):
        if frappe.conf.get("t026_keycloak") == 1 and not self.ctx.signed_in:
            from open_practice import _t026_oidc

            require(op == "home")
            return self.page(_t026_oidc.controller().button)
        return super().patient(op, data)

    def staff_tasks(self, key):
        # The detail screen renders one authorized row from the same roster.
        actor, action, rows = self.owner.disclosure
        require(action == "staff_list" and key in rows)
        self.owner.disclosure = (actor, "staff_detail", [key])
        return super().staff_tasks(key)

    def form(self, label, op, **fields):
        if self.ctx.role != "guest":
            fields["csrf_token"] = self.csrf
        form = super().form(label, op, **fields)
        return form.replace('action="/"', f'action="{PATH}"', 1)


def portal_time():
    # Only the private test controller can advance the portal business clock.
    rows = frappe.db.sql("SELECT frozen FROM t026_clock")
    return rows[0][0] if rows else int(time.time())


def facility_screen(api, identity):
    """Read only synthetic aliases through the installed site's current roster grant."""
    from datetime import datetime, timezone
    from html import escape

    from open_practice.patient_portal.accounts import PortalAccounts
    from open_practice.patient_portal.roster import FacilityRoster, ServicePeriod

    actor = api.keycloak.actor(identity)
    practice, office, site = fixture.A, fixture.OFF, "t026-alf"
    require(api.sql("SELECT 1 FROM practices WHERE id=? AND enabled=1 FOR UPDATE", practice).fetchone())
    membership = api.sql(
        "SELECT actor FROM grants WHERE actor=? AND practice=? AND office=? AND capability=? FOR UPDATE",
        actor, practice, office, "roster:" + site,
    ).fetchone()
    require(membership)
    label = frappe.db.get_value("Registry Session Location", {"name": site, "office": office},
                                "alf_label", for_update=True)
    require(label)
    accounts = PortalAccounts()
    grant = accounts.add_login(membership["actor"], practice, "facility", "provider-a",
                               site=site, evidence="fixture-review", operations={"roster"})
    session = api.keycloak.accounts(accounts, identity)
    require(session.my_accounts() == (grant,))
    selection = session.switch(grant.id)

    # The synthetic service periods are independent of the caller and of the registry patients.
    roster = FacilityRoster()
    start = datetime(2020, 1, 1, tzinfo=timezone.utc)
    for resident, scope, organization, location in (
        ("north", fixture.A, "provider-a", "t026-alf"),
        ("south", fixture.A, "provider-a", "south-alf"),
        ("other", fixture.A, "provider-b", "t026-alf"),
        ("external", fixture.B, "provider-a", "t026-alf"),
    ):
        roster.admit(resident, ServicePeriod(scope, organization, location, resident, start))
    residents = roster.residents(session, selection)
    viewer = Viewer(practice, office, digest("membership:" + actor), "portal_facility")
    prepared(viewer, "facility_roster", list(residents))
    rows = "".join(f"<li>Synthetic {escape(resident.title())}</li>" for resident in residents)
    body = f"<h2>{escape(label)} roster</h2><ul>{rows}</ul>"
    return Screen(None, Context("guest"), "", **practice_phones()).page(body)


def scope(api, *, fields=None, payload=None):
    user = frappe.session.user
    principal = None
    if user != "Guest" and frappe.conf.get("t026_keycloak") == 1:
        from open_practice import _t026_oidc

        principal = _t026_oidc.principal(user)
        api.keycloak = _t026_oidc.IDP
        if user == _t026_oidc.FACILITY:
            require(frappe.request.method == "GET" and payload is None and not fields)
            return Context("facility", identity=principal)
    if user == fixture.bench.REGISTRAR:
        try:
            staff = fixture.actor()
        except (RegistryAccessDenied, TimeoutError, ConnectionError):
            action = payload["action"] if payload else (fields or {}).get("op")
            if action in ("confirm", "dispatch"):
                stop_withdrawn_attempt(api, action, fields=fields, payload=payload)
            raise RegistryAccessDenied() from None
        require(staff.roster_id == fixture.STAFF)
        return Context("staff", actor=staff.roster_id)
    if user in (PATIENT, SHARED):
        if principal is not None:
            return Context("patient", identity=principal)
        # Distinct authenticated subjects, even when both receive the same email.
        subject = "test-person" if user == PATIENT else "second-person"
        return Context("patient", identity=IDP._verified_subject(subject))
    require(user == "Guest")
    return Context("guest")


def restore(context, token):
    if token:
        record = frappe.db.sql("SELECT body FROM t026_views WHERE handle=%s AND expires>%s FOR UPDATE",
                               (digest(token), int(time.time())))
        if record:
            state = json.loads(cipher().decrypt(record[0][0].encode(), ttl=TTL))
            if state["user"] == frappe.session.user and state["role"] == context.role:
                for name in ("epoch", "guest", "kind", "generation", "signed_in"):
                    setattr(context, name, state[name])
                return token, state["guard"]
    require(frappe.request.method == "GET")
    return opaque(), opaque()


def save(context, token, guard):
    state = asdict(context)
    state.pop("identity")
    state.pop("actor")
    state.update(user=frappe.session.user, guard=guard)
    payload = cipher().encrypt(json.dumps(state).encode()).decode()
    frappe.db.sql(
        "INSERT INTO t026_views VALUES (%s,%s,%s) ON DUPLICATE KEY UPDATE "
        "body=VALUES(body),expires=VALUES(expires)", (digest(token), payload, int(time.time()) + TTL),
    )


def response(body, status=200):
    kind = "text/html"
    headers = {"Cache-Control": "private, no-store", "Referrer-Policy": "same-origin",
               "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
               "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                          "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"}
    if isinstance(body, tuple):
        filename, kind, body = body
        headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return Response(body, status=status, headers=headers, mimetype=kind)


def practice_phones():
    # This isolated site serves the single published practice, even on error pages.
    return dict(scheduling_phone=frappe.conf.get("open_practice_scheduling_phone"),
                billing_phone=frappe.conf.get("open_practice_billing_phone"))


def unavailable(code):
    message = "Request unavailable. Return to the portal or contact the practice."
    restart = f'<a href="{PATH}">Return to portal</a>'
    return response(Screen(None, Context("guest"), "", **practice_phones()).page(restart, message), code)


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
def screen(**kwargs):
    t026_store.check_site()
    reset_on_denial = False
    try:
        request = frappe.request
        require(request.host == "127.0.0.1:8443" and not request.query_string)
        fields = {}
        if request.method == "POST":
            require(request.headers.get("Origin") == ORIGIN
                    and request.mimetype == "application/x-www-form-urlencoded"
                    and 0 < request.content_length <= 4096)
            require(all(len(values) == 1 for _, values in request.form.lists()))
            fields = request.form.to_dict()
            require("op" in fields and "guard" in fields)
        csrf = frappe.sessions.get_csrf_token() if frappe.session.user != "Guest" else ""
        db = WebConnection(fixture.A)
        owner = RegistryContacts(frappe.session.user, fixture.authority, patients.get_patient,
                                 v1._practice_day, v1._handle_key())
        with WebPortal(db, portal_time, retain, registry_email=owner, schedule=schedule(db), keycloak=IDP).command() as api:
            context = scope(api, fields=fields)
            if context.role == "facility":
                return response(facility_screen(api, context.identity))
            token, guard = restore(context, request.cookies.get(COOKIE))
            # Retire a denied current task, never the newer task in another tab.
            # An existing grant survives a temporary practice disablement.
            current_task = (fields.get("guard") == guard and fields.get("op") in ("ack", "checkout", "refresh")
                            and fields.get("generation") == context.generation)
            reset_on_denial = bool(context.guest and (request.method == "GET" or current_task)) or bool(
                context.epoch and not api.sql("SELECT 1 FROM access WHERE epoch=?", context.epoch).fetchone()
            )
            view = FormScreen(api, context, guard,
                              healthlinc_url=frappe.conf.get("open_practice_healthlinc_url"),
                              **practice_phones())
            view.csrf = csrf
            result = view.handle(fields)
            api.record_response(result)
            save(context, token, guard)
        answer = response(result)
        answer.set_cookie(COOKIE, token, max_age=TTL, secure=True, httponly=True, samesite="Strict", path="/")
        return answer
    except (Held, InvalidToken, RegistryAccessDenied, patients.PatientNotFound, KeyError, ValueError) as error:
        reset_on_denial |= isinstance(error, InvalidToken) and request.method == "GET"
        denied = unavailable(403)
        # A normal GET can now start over without replaying a denied form.
        if reset_on_denial and request.cookies.get(COOKIE):
            denied.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="Strict")
        return denied
    except InterruptedError:
        return unavailable(503)


class RegistryInvitationConnection(t026_store.Connection):
    def commit(self):
        # The registry response owns the single transaction and audit anchor.
        pass


def invitation_state(api, actor, patient):
    latest = api.sql("SELECT id,state,expires FROM invites WHERE patient=? ORDER BY rowid DESC LIMIT 1",
                     patient).fetchone()
    state = latest["state"] if latest else "none"
    if state in ("sent", "preview", "confirmed") and latest["expires"] <= api.now:
        state = "expired"
    key = latest["id"] if latest else None
    revision = digest(json.dumps([actor, patient, key, state]))
    return key, state, revision


def stop_unavailable_invitation(api, actor, patient, action, revision):
    """Retire only the issuer's displayed attempt. Withhold patient and status data."""
    expected = {"confirm": "preview", "dispatch": "confirmed"}.get(action)
    require(expected)
    api.one("SELECT 1 FROM people p JOIN grants g ON g.practice=p.practice AND g.office=p.office "
            "WHERE p.id=? AND p.practice=? AND p.office=? AND g.actor=? AND g.capability='invite'",
            patient, fixture.A, fixture.OFF, actor)
    key, state, current = invitation_state(api, actor, patient)
    require(key and state == expected and revision == current)
    changed = api.sql("UPDATE invites SET state='stopped',secret=NULL "
                      "WHERE id=? AND actor=? AND patient=? AND state=?", key, actor, patient, expected)
    require(changed.rowcount == 1)
    # The installed trigger records the stop. Raising here would roll it back.
    return {"available": False}


def stop_withdrawn_attempt(api, action, *, fields, payload):
    """A withdrawn communication grant permits no disclosure or delivery."""
    # Scope already matched the registrar session. Require the same named
    # office role independently before retiring its own displayed attempt.
    staff = resolve_staff_actor(frappe.session.user, practice_id=fixture.A, office_id=fixture.OFF,
                                capability="patient.read", for_update=True)
    require((staff.roster_id, staff.role, staff.practice_id, staff.office_id)
            == (fixture.STAFF, fixture.bench.ROLE, fixture.A, fixture.OFF))
    if payload is not None:
        # The registry transport already checked the office and closed field set.
        patient, revision = payload["patient_id"], payload["revision"]
    else:
        # A denied screen request has not reached Screen.handle's guard yet.
        require(frappe.request.method == "POST" and fields.get("key"))
        _, guard = restore(Context("staff", actor=staff.roster_id), frappe.request.cookies.get(COOKIE))
        require(fields["guard"] == guard)
        patient = api.one("SELECT patient FROM invites WHERE id=? AND actor=?",
                          fields["key"], staff.roster_id)["patient"]
        key, _, revision = invitation_state(api, staff.roster_id, patient)
        require(key == fields["key"])
    api.staff(staff.roster_id, patient, "invite")
    stop_unavailable_invitation(api, staff.roster_id, patient, action, revision)
    # The only write so far is the terminal stop and its audit trigger. Anchor
    # it before both entry points roll back the rejected request.
    audit.commit_and_anchor(fixture.A)


def invitation_result(api, actor, practice, office, patient, action, masked, *, current=None):
    _, state, revision = current or invitation_state(api, actor, patient)
    active = state in ("sent", "preview", "confirmed")
    held = state == "stopped" and action in ("preview", "confirm", "dispatch")
    permissions = {row["capability"] for row in api.sql(
        "SELECT capability FROM grants WHERE actor=? AND practice=? AND office=?",
        actor, practice, office)}
    confirmed = action == "confirm" and state == "confirmed"
    prepared(fixture.actor(), "invitation", [patient])
    return dict(available=True, state=state, revision=revision, masked=masked,
                confirmed=confirmed, held=held, assist=held and "assist" in permissions,
                revoke=active and "revoke" in permissions,
                replace=active and not masked and not confirmed)


def registry_invitation(payload, practice, request_id):
    action = payload.get("action")
    fields = {"practice_id", "patient_id", "office_id", "action"}
    if action != "status":
        fields.add("revision")
    v1.closed_fields(payload, fields)
    if action not in ("status", "preview", "assist", "confirm", "dispatch", "revoke"):
        raise v1.ApiFault(400, "invalid_request")
    patient = v1.opaque_id(payload["patient_id"])
    office = v1.opaque_id(payload["office_id"])
    v1.authorize_request(practice_id=practice, office_id=office, capability="patient.read", for_update=True)
    if (practice, office) != (fixture.A, fixture.OFF) or frappe.session.user != fixture.bench.REGISTRAR:
        raise v1.ApiFault(404, "not_found")
    owner = RegistryContacts(frappe.session.user, fixture.authority, patients.get_patient,
                             v1._practice_day, v1._handle_key())
    try:
        with WebPortal(RegistryInvitationConnection(practice), portal_time, retain, registry_email=owner).command() as api:
            actor = scope(api, payload=payload).actor
            try:
                require(api.staff(actor, patient, "invite")["enabled"])
            except Held:
                return stop_unavailable_invitation(api, actor, patient, action, payload.get("revision"))
            current = invitation_state(api, actor, patient)
            if action == "status":
                return invitation_result(api, actor, practice, office, patient, action, None, current=current)
            key, state, revision = current
            if payload["revision"] != revision:
                raise v1.ApiFault(409, "stale_revision")
            masked = None
            if action in ("preview", "assist"):
                _, outcome, label = api.preview(actor, patient, assisted=action == "assist")
                if outcome == "preview":
                    masked = label
            elif action in ("confirm", "dispatch"):
                require(key and state == ("preview" if action == "confirm" else "confirmed"))
                api.advance(actor, key, dispatch=action == "dispatch")
            elif action == "revoke":
                api.revoke_invitation(actor, patient, key)

            return invitation_result(api, actor, practice, office, patient, action, masked)
    except InvitationUnavailable:
        # The failed send and its prepared response rolled back together.
        # Read the stopped state under the registry's outer transaction.
        return invitation_result(api, actor, practice, office, patient, action, None)
    except (Held, RegistryAccessDenied):
        raise v1.ApiFault(404, "not_found") from None


@frappe.whitelist(methods=["POST"])
def invitation_v1(request=None):
    """Only installed in the disposable T026 site alongside its synthetic staff build."""
    t026_store.check_site()
    if frappe.request.host != "127.0.0.1:8443" or frappe.request.headers.get("Origin") != ORIGIN:
        raise frappe.PermissionError
    return v1._response(registry_invitation, "patient.read", office_required=True)
