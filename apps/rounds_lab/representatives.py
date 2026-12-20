"""Practice review of two time-limited grants in an isolated fictional household."""
from datetime import timedelta

from components import button, grid, line, panel, title
from open_practice.patient_portal.accounts import PortalAccounts
from open_practice.patient_portal.delegation import Delegation


class Representatives:
    """Separate example clock and sessions keep the walkthrough's own login unchanged."""

    def __init__(self, practice, now):
        self.now = now
        self.store = PortalAccounts(clock=lambda: self.now)
        self.policy = Delegation(self.store, practice)
        self.selections = {}
        for operation, days in (("schedule", 1), ("balances", 2)):
            session = self.store.sign_in("adult-" + operation, verified=True)
            grant = self.policy.approve(
                session, "child", submission="review-" + operation, evidence="proof-" + operation,
                operations={operation}, expires_at=now + timedelta(days=days))
            self.selections[operation] = (session, session.switch(grant.id), grant)
        self.pending = None
        self.outcome = ""

    def act(self, action):
        session, selection, grant = self.selections["schedule"]
        self.outcome = ""
        if action == "prepare":
            self.pending = self.policy.defer(session, selection, "child", "schedule")
        elif action == "revoke":
            self.store.revoke(grant.id)
        elif action == "advance":
            self.now += timedelta(days=1)
        elif action == "collect" and self.pending:
            try:
                self.policy.collect(session, selection, self.pending)
                self.outcome = "Scheduling summary available."
            except PermissionError:
                self.outcome = "Summary blocked. Scheduling access ended."
            self.pending = None
        else:
            raise PermissionError

    def permitted(self, role, operation):
        session, selection, _ = self.selections[role]
        try:
            self.policy.require(session, selection, "child", operation)
            return True
        except PermissionError:
            return False


def representatives(lab):
    lab.access("staff", "review")
    example = lab.operations.representatives
    cards = ""
    for role, label in (("schedule", "First caregiver"), ("balances", "Second caregiver")):
        schedule = example.permitted(role, "schedule")
        balances = example.permitted(role, "balances")
        end = example.selections[role][2].expires_at
        details = (line("Schedule a visit", "Allowed" if schedule else "Unavailable")
                   + line("View balance", "Allowed" if balances else "Unavailable")
                   + line("Original expiry", f"{end:%b %d, %H:%M} UTC"))
        if schedule:
            details += (button("Prepare scheduling summary", "prepare")
                        + button("Revoke scheduling access", "revoke", "secondary"))
        if role == "schedule" and example.pending:
            details += button("Check prepared summary", "collect", "secondary")
        if role == "schedule" and example.outcome:
            details += f'<p role="status">{example.outcome}</p>'
        cards += panel(label, details)
    lab.access("staff", "review")
    return (title("Practice review · Sample household", "Caregiver access",
                  "Two adults represent the same child. Each has separate permission and an expiry. "
                  "No balance or record is displayed. Time changes only in this example.")
            + grid(cards) + line("Example time", f"{example.now:%b %d, %H:%M} UTC")
            + button("Advance one day", "advance", "secondary"))
