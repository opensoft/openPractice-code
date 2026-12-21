"""Optional patient section of My Accounts for the isolated portal host.

The host supplies a reviewed draft or installs the isolated household editor.
Practice, office and intake references stay server-owned. This view never
creates a login epoch.
"""

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from typing import Callable

from .accounts import _references
from .family_intake import FamilyForm
from .household_editor import edit_household, submitted_panel, withdraw
from .registry_family_access import FamilyAccess, _active_patients
from .views import text
from .workflows import require


@dataclass(frozen=True, repr=False)
class HouseholdDraft:
    key: str
    entries: tuple[tuple[str, FamilyForm], ...]

    def __post_init__(self):
        _references(self.key)
        require(type(self.entries) is tuple and self.entries)
        for name, form in self.entries:
            _references(name)
            require(type(form) is FamilyForm)


@dataclass(frozen=True)
class FamilyPanel:
    access: FamilyAccess
    load_draft: Callable | None

    def _accounts(self, view, actor, status=""):
        self.access._enabled(view.owner)
        scope = self.access.practice, self.access.office
        rows = _active_patients(view.owner.db, actor, office_scope=scope)
        items = []
        for row in rows:
            view.owner.audit(actor, row["patient"], "my_accounts", "displayed")
            relationship = "Self" if row["relationship"] == "self" else "Dependent"
            rights = "Scheduling available" if row["scheduling"] else "View only"
            items.append(f'<li>{text(row["display"])} · {relationship} · {rights}</li>')
        body = "<h2>My Accounts</h2><h3>Patients</h3>"
        body += "<ul>" + "".join(items) + "</ul>" if items else "<p>No approved patient accounts yet.</p>"
        if self.load_draft is None:
            body += submitted_panel(self.access, view, actor)
        body += view.form("Add Login", "family_review")
        body += view.form("Present invitation", "pending", fields=view.prompt("Invitation", "invite"))
        body += view.form("Open my record", "enter")
        return view.page(body, status)

    def show(self, view, op, data):
        identity = view.ctx.identity
        require(view.ctx.signed_in and view.ctx.role == "patient" and not view.ctx.epoch)
        actor = view.owner.identity_key(identity)
        self.access._enabled(view.owner)
        if op == "home":
            return self._accounts(view, actor)
        require(view.csrf and data.get("csrf_token") == view.csrf)
        if self.load_draft is None:
            if op == "family_withdraw":
                withdraw(self.access, view, actor, data)
                return self._accounts(view, actor, "Registration withdrawn.")
            result = edit_household(self.access, view, actor, op, data)
            if result is not None:
                return result
            return self._accounts(view, actor, "Registration submitted for practice review.")
        require(op in ("family_review", "family_register"))
        expected = {"op", "guard", "csrf_token"}
        if op == "family_register":
            expected.add("revision")
        require(set(data) == expected)
        draft = self.load_draft(view.owner, identity)
        if draft is None:
            return self._accounts(view, actor, "Complete your household intake before submitting a registration.")
        require(type(draft) is HouseholdDraft)
        scope = [actor, self.access.practice, self.access.office, asdict(draft)]
        revision = sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
        if op == "family_review":
            people = "".join(f"<li>{text(name)} · {text(form.relationship)}</li>" for name, form in draft.entries)
            body = ("<h2>Review new patients</h2><ul>" + people + "</ul>"
                    "<p>The practice will review each person's identity and your authority separately.</p>")
            body += view.form("Submit registration", "family_register", revision=revision)
            return view.page(body + view.form("Back to My Accounts", "home"))
        require(data["revision"] == revision)
        self.access.submit(view.owner, identity, draft.key, tuple(form for _, form in draft.entries))
        return self._accounts(view, actor, "Registration submitted for practice review.")
