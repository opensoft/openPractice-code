"""Fictional service allocation with distinct practice and facility views."""
from datetime import timedelta
from decimal import Decimal

from components import button, check, grid, line, metric, panel, title
from open_practice.patient_portal import facility_billing as fb

LABELS = {
    "patient_billed": "Patient billed",
    "patient_paid": "Patient paid",
    "insurance_billed": "Insurance billed",
    "insurance_paid": "Insurance paid",
}
OAK = "operator-B"
MANAGE = "manage_billing"
PENDING = "Pending determination"


def can_view_finance(grant):
    return (grant.kind == "facility" and grant.site == "B" and grant.subject == OAK
            and "finance" in grant.operations)


class BillingExample:
    def __init__(self, lab, practice, now):
        self.lab = lab
        self.practice = practice
        agreement = fb.Agreement(practice, OAK, "B", "terms-1", now - timedelta(days=30))
        self.billing = fb.FacilityBilling(lab.store, lab.roster, agreement, clock=lambda: lab.now)
        self.service = fb.Service("sample-visit", "B1", now - timedelta(days=1), "guarantor-1")
        allocation = fb.Allocation(30000, 7500, 4500, 18000, patient_paid=1000, insurance_paid=12000)
        self.billing.record(self.service, allocation, decision="sample-split")
        self.deferred = None
        self.finance_grant = None
        self.show_deferred = False

    def enter_finance(self, grant):
        if self.finance_grant != grant.id:
            self.deferred = None
        self.finance_grant = grant.id
        self.show_deferred = False

    def check_practice(self):
        self.lab.access("staff", MANAGE)
        period = self.lab.roster.active_period(self.practice, OAK, "B", self.service.resident)
        if not period or not period.contains(self.service.at) or not self.lab.roster.is_current(period):
            raise PermissionError
        return self.lab.access("staff", MANAGE)

    def configure(self, action, fields):
        grant = self.check_practice()
        args = self.lab.session, self.lab.selection
        if action == "save":
            choices = fields.get("disclose", [])
            if len(set(choices)) != len(choices) or not set(choices) <= set(fb.FIELDS):
                raise ValueError
            self.billing.set_visibility(*args, choices, authority=grant.id)
        elif action == "permit":
            self.billing.authorize(*args, self.service.reference, authority="sample-service-approval")
        elif action == "withdraw":
            self.billing.withdraw(*args, self.service.reference, authority="sample-withdrawal")
        else:
            raise PermissionError

    def facility_action(self, action):
        lab = self.lab
        if not can_view_finance(lab.access("facility", "finance")):
            raise PermissionError
        if action == "prepare":
            self.deferred = self.billing.defer(lab.session, lab.selection, self.service.reference)
            self.show_deferred = False
        elif action == "collect" and self.deferred:
            self.show_deferred = True
        elif action == "current":
            self.show_deferred = False
        else:
            raise PermissionError

    def amounts(self):
        lab = self.lab
        if self.show_deferred:
            return self.billing.collect(lab.session, lab.selection, self.deferred)
        return self.billing.view(lab.session, lab.selection, self.service.reference)


def _money(cents):
    return "Unconfirmed" if cents is None else f"${Decimal(cents) / 100:,.2f}"


def _share(split, field):
    amount = getattr(split, field)
    if split.held and not amount:
        return PENDING
    return _money(amount)


def billing_settings(lab):
    example = lab.operations.billing
    split, fields, authorized = example.billing.practice_view(
        lab.session, lab.selection, example.service.reference)
    controls = "".join(check("disclose", key, label, _share(split, key), key in fields)
                       for key, label in LABELS.items())
    held = line("Awaiting determination", _money(split.held)) if split.held else ""
    permission = (button("Withdraw service permission", "withdraw", "secondary") if authorized
                  else button("Simulate service permission", "permit", "secondary"))
    return (title("Practice billing · Oak Terrace", "Billing visibility",
                  "Choose which fields Oak Terrace finance may see. A separate permission for the "
                  "resident and service is also required. Changes apply only in this exercise.")
            + grid(panel("Service allocation", metric("Adjusted charge", _money(split.adjusted))
                         + line("Facility share", _share(split, "facility"))
                         + line("Patient share", _share(split, "patient_billed"))
                         + line("Insurance share", _share(split, "insurance_billed")) + held
                         + "<p>Payment details do not change the split. The guarantor stays the same.</p>"
                         + permission)
                   + panel("Agreement permissions", controls + button("Save visibility", "save")
                           + "<p>Use My Accounts to switch to Oak Terrace · Finance.</p>")))


def finance(lab):
    example = lab.operations.billing
    values = example.amounts()
    rows = "".join(line(label, _money(values[key])) for key, label in LABELS.items() if key in values)
    if example.show_deferred:
        heading = "Prepared summary"
        actions = button("Show current view", "current")
    else:
        heading = "Facility finance"
        actions = button("Prepare summary", "prepare")
        if example.deferred:
            actions += button("View prepared summary", "collect", "secondary")
    own = _money(values["facility"]) if "facility" in values else PENDING
    return (title("Oak Terrace · Service account", heading,
                  "This example displays only approved amounts. No payment or invoice is created.")
            + panel("Your facility", metric("Facility share", own) + rows
                    + actions + '<p class="note">Permissions are checked again when the summary opens.</p>'))
