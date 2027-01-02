"""Same-origin Flutter transport. The server owns every command and subject."""

from secrets import token_hex, token_urlsafe

import frappe

from ...registry import audit
from ...registry.frappe_context import require_staff_session
from ...registry.transport import ApiFault
from .store import Store, fingerprint, site


def section(heading, lines=(), actions=(), choices=()):
    return dict(heading=heading, lines=list(lines), actions=list(actions), choices=list(choices))


def welcome():
    return dict(
        version=1,
        heading="Welcome to your portal",
        navigation=[],
        message="",
        sections=[section("Access your accounts", actions=[dict(label="Login", key="login")])],
    )


class View:
    def __init__(self):
        self.db = Store()
        self.user = frappe.session.user
        self.session = fingerprint([self.user, frappe.session.sid])
        self.policy = self.db.get("policy", "active")
        self.account = self.db.get("account", self.user)
        if not self.policy or not self.account or self.account["expires"] <= self.db.now:
            raise frappe.PermissionError
        office = self.policy["office"]
        if (
            frappe.db.get_value(
                "Registry Office",
                {"name": office, "practice": self.db.practice, "active": 1},
                "name",
                for_update=True,
            )
            != office
        ):
            raise frappe.PermissionError
        self.zone = frappe.db.get_value("Registry Practice", self.db.practice, "time_zone", for_update=True)
        if not self.zone or not frappe.db.get_value("User", self.user, "enabled", for_update=True):
            raise frappe.PermissionError
        self.actions = {}
        self.epoch = fingerprint(
            [
                self.db.practice,
                self.account,
                self.zone,
                self.policy,
                # Only this viewer's grants belong to their scope. Approving a
                # different user's registration must not invalidate the staff receipt.
                self.db.get("grant", self.user, {}),
            ]
        )
        self.selections = []
        self.message = ""

    def button(self, label, name, data=None, *, options=None):
        key = token_hex(16)
        self.actions[key] = [name, data, options or {}]
        return dict(label=label, key=key)

    def select(self, pairs, *, checked=True):
        options, choices = {}, []
        for key, label in pairs:
            ref = token_urlsafe(18)
            options[ref] = key
            choices.append(dict(ref=ref, label=label, checked=checked))
        return options, choices

    def render(self, heading, sections):
        nav = [self.button("My Accounts", "home"), self.button("Sign out", "logout")]
        self.db.put(
            "screen", self.session, dict(expires=self.db.now + 600, epoch=self.epoch, actions=self.actions)
        )
        return dict(
            version=1,
            heading=heading,
            sections=sections,
            navigation=nav,
            message=self.message,
            csrf=frappe.sessions.get_csrf_token(),
        )

    def consume(self, action, refs):
        if (
            not isinstance(action, str)
            or len(action) != 32
            or type(refs) is not list
            or len(refs) > 100
            or any(type(x) is not str for x in refs)
            or len(set(refs)) != len(refs)
            or frappe.request.headers.get("Idempotency-Key") != action
        ):
            raise frappe.PermissionError
        self.key = action
        receipt = self.db.get("receipt", [self.session, action])
        state = self.db.get("screen", self.session, {})
        if receipt:
            if receipt["intent"] != fingerprint(refs) or receipt["epoch"] != self.epoch:
                raise frappe.PermissionError
            self.message = "Already saved. Your current accounts are shown."
            return "home", None
        if self.db.now >= state.get("expires", 0) or action not in state["actions"]:
            raise frappe.PermissionError
        name, data, mapping = state["actions"][action]
        # A separate reviewer can approve a family member while this page is open.
        # Navigation reads fresh grants. Every other action requires the original scope.
        if name not in {"home", "logout"} and state.get("epoch") != self.epoch:
            raise frappe.PermissionError
        if any(ref not in mapping for ref in refs):
            raise frappe.PermissionError
        self.selections = [mapping[ref] for ref in refs]
        if name not in {"home", "logout"}:
            self.db.put("receipt", [self.session, action], dict(intent=fingerprint(refs), epoch=self.epoch))
            self.db.log(name, action, "accepted")
        return name, data

    def staff(self, operation):
        from ...registry.frappe_context import authorize_request

        if operation not in self.account.get("staff", ()):
            raise frappe.PermissionError
        return authorize_request(
            practice_id=self.db.practice,
            office_id=self.policy["office"],
            capability={"review": "patient.register", "plan": "session.schedule"}[operation],
            for_update=True,
        )


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
def page(action=None, refs=None):
    from .workflows import dispatch

    frappe.flags.disable_traceback = True
    site()
    request = frappe.request
    if not request.is_secure or "Authorization" in request.headers:
        raise frappe.PermissionError
    if request.method == "GET":
        if request.args or action is not None or refs is not None:
            raise frappe.PermissionError
        if frappe.session.user == "Guest":
            return welcome()
        if request.cookies.get("sid") != frappe.session.sid or frappe.session.user == "Administrator":
            raise frappe.PermissionError
    else:
        require_staff_session()
        if (
            request.args
            or not request.is_json
            or frappe.request.headers.get("Origin") != request.host_url.rstrip("/")
        ):
            raise frappe.PermissionError
        body = request.get_json()
        if not isinstance(body, dict) or set(body) != {"action", "refs"}:
            raise frappe.PermissionError
        action, refs = body["action"], body["refs"]
    try:
        view = View()
        command, data = ("home", None) if request.method == "GET" else view.consume(action, refs)
        if command == "logout":
            view.db.put("screen", view.session, {})
            frappe.local.login_manager.logout()
            return welcome()
        result = dispatch(view, command, data)
        audit.commit_and_anchor(view.db.practice)
        return result
    except (ApiFault, PermissionError, ValueError):
        frappe.db.rollback()
        raise frappe.PermissionError from None
