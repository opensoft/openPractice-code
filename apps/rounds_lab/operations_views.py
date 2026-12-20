"""Role-specific views of the fictional Oak Terrace round and management exercises."""
from components import button, grid, line, metric, panel, title
from operations import FOLLOW_UP, MAPLE, prospects, territory_example
from open_practice.rounds_simulator import profitability

OAK = "Oak Terrace · Sample round"


def readiness(lab):
    lab.operations.check_readiness()
    rows = ""
    for visit in lab.operations.rounds.facility_view(lab.actor):
        if visit.status in ("waiting", "skipped"):
            state = "Ready" if visit.ready else "Unavailable"
            label, verb = ("unavailable", "away") if visit.ready else ("ready", "ready")
            change = button(f"Mark {visit.resident} {label}", f"{verb}-{visit.reference}", "secondary")
            rows += line(f"Resident {visit.resident} · {state}", change)
        else:
            rows += line(f"Resident {visit.resident}", visit.status.replace("_", " ").capitalize())
    return (title(OAK, "Visit readiness", "Update availability for today’s scheduled residents. "
                  "The provider records contact separately.") + panel("Resident progress", rows))


def _work(visit, worklist):
    ref, name = visit.reference, visit.resident
    status = visit.status
    if status == "wrapped":
        return line(f"Resident {name}", "Wrapped")
    if status == "seen":
        return line(f"Resident {name} · Seen", button(f"Wrap {name}", "wrap-" + ref, "secondary"))
    if status == "in_contact":
        end = button(f"End {name}", "end-" + ref) if worklist.can_end else "Attending clinician only"
        return line(f"Resident {name} · In contact", end)
    state = "Ready" if visit.ready else "Unavailable"
    actions = ""
    if visit.ready and not worklist.busy:
        actions += button(f"Start {name}", "start-" + ref)
    if status == "waiting":
        actions += button(f"Skip {name}", "skip-" + ref, "secondary")
    else:
        state += " · Skipped"
    return line(f"Resident {name} · {state}", actions)


def _report(report):
    pending = "".join(line(f"Resident {v.resident}", f"Chart assigned to {v.owner}") for v in report.outstanding)
    missed = "".join(line(f"Resident {v.resident}", "Queued · " + v.reason) for v in report.returned)
    return (title(OAK, f"{report.seen} of {report.total} seen",
                  f"{report.wrapped} wrapped · {len(report.outstanding)} charts pending · "
                  f"{len(report.returned)} returned to queue")
            + panel("Round closed", pending + missed + metric("Billing holds preserved", report.holds)
                    + "<p>No chart was signed or claim submitted. The queue stays in this example.</p>"))


def provider(lab):
    lab.access("staff", "conduct_rounds")
    rounds = lab.operations.rounds
    worklist = rounds.clinician_worklist(lab.actor)
    if worklist.report:
        return _report(worklist.report)
    visits = worklist.visits
    active = "".join(_work(v, worklist) for v in visits if v.status != "wrapped")
    wrapped = "".join(_work(v, worklist) for v in visits if v.status == "wrapped")
    if worklist.busy and not worklist.can_end:
        active += "<p>New contact is paused. Ask the attending clinician to review the round.</p>"
    close = ""
    if worklist.can_close:
        reasons = "".join(
            f'<label>Reason for {v.resident}<select name="reason-{v.reference}">'
            '<option value="">Choose a reason</option><option>Unavailable</option>'
            '<option>Requested another day</option></select></label>'
            for v in visits if v.status == "skipped"
        )
        close = ('<p>Assign unfinished charts to Dr. Lee and return skipped visits to the sample queue.</p>'
                 + reasons + button("Close round", "close"))
    return (title(OAK, "Provider rounds",
                  "These appointments are separate from new requests. Skip unavailable residents and return "
                  "when ready. Try Oak Terrace’s Visit readiness in My Accounts.")
            + grid(panel("Visit list", active + close) + panel("Completed wrap-up", wrapped)))


def relationships(lab):
    grant = lab.access("staff", "manage_relationships")
    crm = lab.operations.crm
    parties = ""
    for ref, label in (("child", "Child"), ("parent", "Parent"), ("operator", MAPLE)):
        parties += line(label, " · ".join(sorted(role.capitalize() for role in crm.roles(ref))))
    if crm.serves("operator", "maple"):
        parties += "<p>Onboarding confirmed in openPractice. This site leaves the prospect list.</p>"
    elif "review" in grant.operations:
        parties += ("<p>Negotiation in openCRM leaves the facility a lead until practice onboarding.</p>"
                    + button("Simulate onboarding", "onboard", "secondary"))
    status = crm.status(FOLLOW_UP)
    follow = "<p>One verified patient link. An outage keeps the follow-up pending.</p>"
    if not status:
        follow += button("Simulate offline follow-up", "queue")
    else:
        follow += metric("Follow-up", status.capitalize())
        if status in ("pending", "restricted"):
            follow += button("Retry locally", "retry") + button("Withdraw", "withdraw", "secondary")
    return (title("Practice staff · openCRM", "Relationships",
                  "A child and a nonpatient guarantor have separate roles. Customer status grants no access, "
                  "billing authority or marketing consent. This exercise never sends data.")
            + grid(panel("Roles in this practice", parties) + panel("Sample follow-up", follow)))


def _proposal(option):
    figures = option.economics
    available = f"{option.remaining} min left" if option.fits else f"{option.shortfall} min short"
    return panel(" + ".join(option.names),
                 f"<p>{option.visits} projected visits · {option.detour} min extra driving</p>"
                 + line(f"{option.minutes} min needed", available)
                 + line("Projected collections", f"${figures.revenue:,.2f}")
                 + line("Cost including travel", f"${figures.cost:,.2f}")
                 + line("Operating profit", f"${figures.profit:,.2f}")
                 + line("Break-even visits", option.break_even if option.break_even is not None else "Unavailable"))


def territories(lab):
    lab.access("staff", "manage_coverage")
    ops = lab.operations
    plan = territory_example(ops.hire)
    gap = plan.remaining_gap // 60
    rows = "".join(line(f"{r.window.area} · {r.window.day}",
                        f"{r.window.demand // 60} h needed · {(r.window.capacity + r.added) // 60} h available")
                   for r in plan.rows)
    toggle = "Remove simulated hire" if ops.hire else "Simulate North hire"
    coverage = (panel("Demand and usable hours", rows)
                + panel("North coverage", metric("Remaining gap", f"{gap} h")
                        + "<p>Two five-hour shifts on Monday and Wednesday each allow four visit hours "
                        "after driving and setup. No job or shift is created.</p>" + button(toggle, "hire")))
    comparison = prospects(ops.crm.serves("operator", "maple"))
    cards = "".join(_proposal(option) for option in comparison.options)
    if comparison.combined:
        cards += _proposal(comparison.combined)
    example = profitability(12, 110, 290, 120, 140, 180)
    cards += panel("Serviced facility · Example",
                   "<p>12 completed visits, 290 provider minutes, $140 direct costs and $180 overhead.</p>"
                   + line("Net collections", f"${example.revenue:,.2f}")
                   + line("Contribution", f"${example.contribution:,.2f}")
                   + line("Operating profit", f"${example.profit:,.2f}")
                   + line("Margin", f"{example.margin_percent:.1f}%"))
    return (title("Practice management", "Territories",
                  f"The baseline has {plan.net_spare // 60} spare hours overall but a {plan.gap // 60}-hour "
                  "shortage in North. Hours in other areas cannot cover those visits.")
            + grid(coverage) + "<h2>One spare hour in South</h2>"
            + "<p>Each option uses the same Friday hour. Each stop assumes two 15-minute visits at $110 net "
            "each, five minutes of setup, $10 direct cost, $20 overhead and $120 per provider hour. "
            "Joint travel uses a separate route estimate. No outreach or bookings occur.</p>" + grid(cards))
