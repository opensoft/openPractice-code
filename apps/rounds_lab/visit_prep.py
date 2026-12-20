"""Practice-approved, fictional appointment permissions. No communication or intake adapter."""
from components import button, check, grid, line, panel, title
from open_practice.family_coordination import FamilyCoordination, Permissions

STATES = {"ready": "Ready", "not_ready": "Not ready", "checked_in": "Checked in",
          "intake_required": "Intake required", "restricted": "Check-in unavailable"}


class Preparation:
    def __init__(self, lab, practice):
        self.lab = lab
        self.practice = practice
        self.approved = {}
        self.completed = set()
        self.selected = ()
        self.coord = FamilyCoordination(
            practice, current=lambda ref: lab.schedule.current_appointment(lab.actor, ref),
            permissions=self._permissions)

    def record_approvals(self, grants, answers):
        # Separate sample decisions, never inferred from address, payer or family membership.
        destinations = {"maya": "shared", "nia": "shared", "eli": "private"}
        for grant in grants:
            destination = destinations.get(grant.subject)
            form = answers.get(grant.subject)
            if destination and form:
                separate = form.contact == "separate" or destination == "private"
                self.approved[grant.id] = grant.id if separate else destination

    def _permissions(self, actor, practice, visit):
        lab = self.lab
        if actor != lab.actor or practice != self.practice or visit not in lab.booked:
            return None
        grant, = lab.session.require_patients(practice, (visit.patient,), "schedule", selection=lab.selection)
        if grant not in lab.preview:
            return None
        destination = self.approved.get(grant.id)
        return Permissions(
            check_in="check_in" in grant.operations,
            ready=visit.day == lab.now.date() and visit.patient != "eli",
            intake_complete=visit.patient != "nia" or visit in self.completed,
            disclose=destination is not None, destination=destination)

    def status(self, visit):
        return self.coord.status(self.lab.actor, visit)

    def act(self, action, fields):
        lab = self.lab
        visits = {v.patient: v for v in lab.visible_bookings()}
        self.selected = ()
        if action == "return":
            lab.page = "confirmed"
        elif action == "arrivals":
            for visit in visits.values():
                self._check_in(visit)
        elif action == "remind":
            refs = fields.get("reminder", [])
            if not refs or len(refs) != len(set(refs)) or not set(refs) <= visits.keys():
                raise ValueError
            self.selected = tuple(v for ref, v in visits.items() if ref in refs)
        else:
            self._individual(action, visits)

    def _check_in(self, visit):
        lab = self.lab
        try:
            grant, = lab.session.require_patients(
                self.practice, (visit.patient,), "check_in", selection=lab.selection)
        except PermissionError:
            return "restricted"
        if grant not in lab.preview:
            raise PermissionError
        return self.coord.check_in(lab.actor, visit)

    def _individual(self, action, visits):
        verb, _, patient = action.partition("-")
        if patient not in visits:
            raise PermissionError
        visit = visits[patient]
        if verb == "intake" and self.status(visit) == "intake_required":
            self.lab.session.require_patients(self.practice, [patient], "intake", selection=self.lab.selection)
            self.completed.add(visit)
        elif verb == "arrive" and self._check_in(visit) == "checked_in":
            return
        else:
            raise PermissionError


def preparation(lab, name, time):
    prep = lab.prep
    visits = lab.visible_bookings()
    actions = ""
    choices = ""
    ready = 0
    for visit in visits:
        ref = visit.patient
        status = prep.status(visit)
        action = STATES[status]
        if status == "ready":
            ready += 1
            action = button("Check in " + name(ref), "arrive-" + ref, "secondary")
        elif status == "intake_required" and ref in lab.patients("intake"):
            action += button("Simulate completed intake for " + name(ref), "intake-" + ref, "secondary")
        actions += line(name(ref), action)
        choices += check("reminder", ref, name(ref), f"{visit.day:%a %b %d} · {time(visit.start)}",
                         checked=visit in prep.selected)
    if ready:
        actions += button(f"Check in ready visits ({ready})", "arrivals")
    details = ""
    if prep.selected and all(v in visits for v in prep.selected):
        preview = prep.coord.reminder(lab.actor, prep.selected)
        details = f'<p role="status">{preview.reason}</p>'
        if preview.combined:
            details += "".join(line(name(v.patient), f"{v.day:%b %d} · {time(v.start)}")
                               for v in prep.selected)
    return (title("Family appointments", "Prepare for visits",
                  "A reminder needs approval from each person for the same destination. "
                  "Each visit has its own intake and readiness check. No message is sent.")
            + grid(panel("Reminder preview", choices + button("Preview reminder", "remind") + details)
                   + panel("Check-in", actions))
            + button("Back to appointments", "return", "secondary"))
