"""Server-rendered views for the isolated patient profile. No installed site route."""

from dataclasses import dataclass
from datetime import datetime
from html import escape
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .identity import Principal
from .workflows import CancellationChanged, Held, SlotTaken, instruction_version, opaque, require


PAYMENT_HELP = "Online payment unavailable. Contact billing for help."


@dataclass
class Context:
    """The host owns this state and supplies trusted actor and identity adapters."""
    role: str
    actor: str = ""
    identity: Principal | None = None
    signed_in: bool = False
    epoch: str = ""
    guest: str = ""
    kind: str = ""
    generation: str = ""


def text(value):
    return escape(str(value), quote=True)


def money(cents):
    whole, fraction = divmod(abs(cents), 100)
    sign = "-" if cents < 0 else ""
    return f"{sign}{whole}.{fraction:02}"


def timing_label(row):
    date = datetime.fromtimestamp(row["starts"], ZoneInfo(row["zone"]))
    return f"{date:%Y-%m-%d %H:%M} {row['zone']} · {row['clinician']} · {row['location']}"


def timing(row):
    return text(timing_label(row))


def healthlinc_link(destination):
    """Use only the static HTTPS destination supplied by the site."""
    if not isinstance(destination, str) or not destination:
        return ""
    if any(c.isspace() or ord(c) < 32 or c in "\x7f\\?#" for c in destination):
        return ""
    try:
        url = urlsplit(destination)
        if url.scheme != "https" or not url.hostname or url.username is not None:
            return ""
        if ":" not in url.hostname:
            labels = url.hostname.removesuffix(".").encode("idna").decode("ascii").split(".")
            if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label, re.I) for label in labels):
                return ""
        # Accessing port also checks its syntax and range.
        if url.port == 0 or url.netloc.endswith(":"):
            return ""
    except ValueError:
        return ""
    return f'<a rel="noopener noreferrer" target="_blank" href="{text(destination)}">Open HealthLinc</a>'


def phone_action(service, number):
    """Use the same dial format as the practice's Flutter visit help."""
    if not isinstance(number, str):
        return ""
    dial = re.sub(r"[\s().-]", "", number)
    if not re.fullmatch(r"\+?[0-9]{3,15}", dial):
        return ""
    return f'<a href="tel:{dial}">Call {service}</a> {text(number.strip())}'


class Screen:
    action = "/"

    def __init__(self, owner, context, guard, *, verification=None, healthlinc_url=None, scheduling_phone=None, billing_phone=None):
        self.scheduling = phone_action("scheduling", scheduling_phone)
        self.billing = phone_action("billing", billing_phone)
        self.healthlinc_url = healthlinc_url
        self.owner, self.ctx, self.guard = owner, context, guard
        self.verification = verification

    def form(self, label, op, *, fields="", described_by="", **values):
        hidden = dict(op=op, guard=self.guard, **values)
        data = "".join(f'<input type=hidden name="{text(k)}" value="{text(v)}">' for k, v in hidden.items())
        context = f' aria-describedby="{text(described_by)}"' if described_by else ""
        return f'<form method="post" action="{text(self.action)}">{data}{fields}<button{context}>{text(label)}</button></form>'

    @staticmethod
    def prompt(label, name, *, target=""):
        anchor = f' id="{text(target)}-input"' if target else ""
        hint = f' aria-describedby="{text(target)}-next"' if target else ""
        return (f'<label>{text(label)}<input{anchor}{hint} name="{text(name)}" required '
                'maxlength="180" autocomplete="off"></label>')

    def guest_form(self, kind, action):
        # Target an ordinary link first. Tab, Enter or a tap gives the
        # reader a user action to switch from browsing to text entry.
        target = f"{kind}-code"
        fields = (f'<a id="{target}" class="code-start" href="#{target}-input">Enter your {kind} code</a>'
                  + self.prompt(f"{kind.title()} link code", "secret", target=target)
                  + f'<span id="{target}-next" hidden>Next button, {text(action)}</span>')
        return self.form(action, kind, fields=fields)

    def account_controls(self):
        return ""

    def page(self, content, status="", *, guest_entry=False):
        # A screen reader may announce the document title before the fragment
        # link. Both paths use one public title, even with a resumable task.
        topic = "Enter a visit or payment code" if guest_entry else "Practice visits"
        keyboard_hint = " · Press Tab until you reach your code field" if guest_entry else ""
        app_link = "" if self.ctx.role == "guest" else healthlinc_link(self.healthlinc_url)
        return f"""<!doctype html><html lang="en"><meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>{topic}{keyboard_hint} · Skip to practice help with the first link · Synthetic only</title>
        <style>
        html{{scroll-padding-block:min(8rem,25vh)}}
        body{{margin:0 auto;max-width:44rem;padding:1rem;font:1rem/1.5 system-ui;color:#152c3d;
        background:#f3f8f8;overflow-wrap:anywhere}}section{{background:#fff;border:1px solid #ccdcdc;
        border-radius:12px;margin:1rem 0;padding:1rem}}button,input{{padding:.75rem;
        max-width:100%;box-sizing:border-box;font:inherit;margin:.25rem 0;border-radius:8px}}
        header{{display:flex;align-items:center;justify-content:space-between;gap:.5rem;flex-wrap:wrap}}
        button{{border:0;background:#075d5e;color:white;cursor:pointer}}a{{color:#074c76}}
        .code-start{{display:none}}.code-start:target{{display:inline-block;padding:.75rem 0}}
        main>a{{display:inline-block;padding:.625rem 0}}
        /* Keep the last action scrollable above transient browser UI, including
           the Undo bar when a companion tab closes. Scroll padding alone adds no space. */
        footer{{--bottom-room:calc(112px + env(safe-area-inset-bottom, 0px));padding-block-end:var(--bottom-room)}}
        footer a{{display:inline-block;padding-block:.625rem;
        scroll-margin-block-end:max(0px, var(--bottom-room) - min(8rem,25vh))}}
        label,input{{display:block}}:focus-visible{{outline:3px solid #a84e01;outline-offset:2px}}
        fieldset{{min-width:0}}legend{{max-width:100%}}small{{letter-spacing:.08em}}[role=status]{{font-weight:bold;color:#075654}}
        </style><body><header><small>OPENPRACTICE · SYNTHETIC ONLY</small>{self.account_controls()}</header>
        <main><h1>{topic}</h1><div id="notice" role="status" aria-live="polite">{text(status)}</div>
        <a href="#practice-help" autofocus aria-describedby="notice">Skip to practice help</a>
        {content}</main><footer id="practice-help" tabindex="-1"><h2>Practice help</h2>
        <p>{self.scheduling or "The scheduling phone number is unavailable."}</p>
        <p>{self.billing or "The billing phone number is unavailable."}</p>
        {app_link}</footer></body></html>"""

    def invitation_step(self, action, op, key, name, contact):
        details = f'<p id="recipient">{action} {text(name)} · {text(contact)}</p>'
        button = self.form(action+" invitation", op, key=key, described_by="recipient")
        return f"<section>{details}{button}</section>"

    def activation_form(self, key, *, heading=""):
        proof = self.prompt("Verification reference", "ticket")
        proof += '<label><input type="checkbox" name="in_person" value="yes" required>Identity verified in person</label>'
        return self.form("Activate access", "verify", patient=key, fields=proof, described_by=heading)

    def verifier(self, op, data):
        desk = self.verification
        require(desk and desk.portal is self.owner and self.ctx.actor == desk.reader.roster_id)
        require(op in ("home", "verify"))
        if op == "verify":
            require(data.get("patient") and data.get("ticket"))
            pending = desk.execute(patient=data["patient"], ticket=data["ticket"], in_person=data.get("in_person") == "yes")
        else:
            pending = desk.execute()
        content = "<p>No pending verifications</p>" if not pending else ""
        for number, (key, name) in enumerate(pending, 1):
            heading = f"person-{number}"
            content += f'<section><h2 id="{heading}">{text(name)}</h2>'
            content += self.activation_form(key, heading=heading) + "</section>"
        return self.page(content, "Access activated" if op == "verify" else "")

    def staff(self, op, data):
        api, actor = self.owner, self.ctx.actor
        status = ""
        panel = ""
        patient = data.get("patient", "")
        if op in ("invite", "assist_invite"):
            key, state, contact = api.preview(actor, patient, assisted=op == "assist_invite")
            if state == "preview":
                name = api.staff(actor, patient, "invite")["display"]
                panel = self.invitation_step("Confirm", "confirm", key, name, contact)
            else:
                status = "Delivery held. Offer in-person help."
        elif op in ("confirm", "dispatch"):
            status, summary = api.advance_with_summary(actor, data["key"], dispatch=op == "dispatch")
            if status == "confirmed":
                panel = self.invitation_step("Dispatch", "dispatch", data["key"], *summary)
            elif status == "stopped":
                status = "Invitation stopped. Check delivery permission or offer in-person help."
        elif op == "verify":
            api.activate(actor, patient, data["ticket"], verified_in_person=data.get("in_person") == "yes")
            status = "Access activated"
        elif op == "revoke_invitation":
            api.revoke_invitation(actor, patient, data["key"])
            status = "Invitation revoked"
        elif op == "revoke":
            require(data.get("revision") == api.access_revision(actor, patient))
            api.revoke(actor, patient)
            status = "Access revoked"
        elif op == "assist":
            status = api.assist(actor, patient, data["thread"], data["version"])
        elif op == "issue":
            sent = api.issue_displayed(actor, patient, data["purpose"], data["target"],
                                       data["version"], data["nonce"])
            status = "Link issued" if sent else "Delivery held. Check contact permission or offer practice help."
        elif op == "stop":
            api.revoke_link(actor, patient, data["ref"])
            status = "Link revoked"
        elif op in ("approve", "decline"):
            try:
                api.resolve_cancel(actor, patient, data["thread"], version=int(data["version"]), approve=op == "approve")
            except CancellationChanged:
                status = "This cancellation request has changed. Review the current appointment."
                op = "detail"
            else:
                status = "Cancellation reviewed"
        else:
            require(op in ("home", "detail"))
        content = panel + self.form("All patients", "home")
        rows = api.roster(actor, patient=patient if op == "detail" else None)
        if op == "detail":
            require(rows)
        for number, row in enumerate(rows, 1):
            key = row["id"]
            heading = f"person-{number}"
            content += f'<section><h2 id="{heading}">{text(row["display"])}</h2>'
            if row["state"] is not None:
                content += f'<p>Invitation · {text(row["state"])}</p>'
                content += self.form("Invite to portal", "invite", patient=key, described_by=heading)
            if op != "detail":
                content += self.form("Patient details", "detail", patient=key, described_by=heading)
            else:
                if self.allowed(key, "revoke"):
                    attempt = api.outstanding(actor, key)
                    if attempt:
                        content += self.form("Revoke invitation", "revoke_invitation", patient=key, key=attempt)
                    content += self.form("Revoke access", "revoke", patient=key,
                                         revision=api.access_revision(actor, key))
                if row["state"] is not None and self.allowed(key, "assist"):
                    content += self.form("Assist in person", "assist_invite", patient=key)
                if self.allowed(key, "verify"):
                    content += self.activation_form(key)
                content += self.staff_tasks(key)
            content += "</section>"
        return self.page(content, status)

    def allowed(self, key, capability):
        try:
            self.owner.staff(self.ctx.actor, key, capability)
        except Held:
            return False
        return True

    def staff_tasks(self, key):
        api = self.owner
        content = ""
        grants = {cap for cap in ("schedule", "assist", "issue_visit", "issue_payment")
                  if self.allowed(key, cap)}
        if not grants:
            return content
        links = {(r["purpose"], r["target"]): r["id"] for r in api.sql(
            "SELECT id,purpose,target FROM links WHERE patient=? AND revoked=0 AND expires>?", key, api.now
        )}

        def revoke(purpose, target):
            ref = links.get((purpose, target))
            if ref and "issue_"+purpose in grants:
                return self.form("Revoke "+purpose+" link", "stop", ref=ref, patient=key)
            return ""

        for item in api.staff_visits(self.ctx.actor, key):
            thread = item["thread"]
            content += f'<fieldset><legend>{timing(item)}</legend>'
            if item["state"] == "pending" and "schedule" in grants:
                request = dict(patient=key, thread=thread, version=item["version"])
                content += self.form("Approve cancellation", "approve", **request)
                content += self.form("Decline cancellation", "decline", **request)
            elif item["state"] == "confirmed" and item["instructions"]:
                if "issue_visit" in grants:
                    content += self.form("Send arrival link", "issue", purpose="visit", target=thread,
                                         patient=key, version=instruction_version(item), nonce=opaque())
                if "assist" in grants:
                    content += f'<p>{text(item["instructions"])}</p>'
                    content += self.form("Record assisted acknowledgment", "assist", patient=key,
                                         thread=thread, version=instruction_version(item))
            content += revoke("visit", thread) + "</fieldset>"
        if "issue_payment" in grants:
            for number, bill in enumerate(api.staff_bills(self.ctx.actor, key), 1):
                stop = revoke("payment", bill["id"])
                if bill["amount"] <= 0 and not stop:
                    continue
                content += (f'<fieldset><legend>Balance {number} \u00b7 {text(bill["explanation"])} '
                            f'\u00b7 USD {money(bill["amount"])}</legend>')
                if bill["amount"] > 0 and bill["merchant_ready"]:
                    content += self.form("Send payment link", "issue", purpose="payment",
                                         target=bill["id"], patient=key, version=bill["version"], nonce=opaque())
                content += stop + "</fieldset>"
        return content

    def patient(self, op, data):
        api, ctx = self.owner, self.ctx
        if op == "sign":
            api.identity_key(ctx.identity)
            ctx.signed_in = True
        if not ctx.signed_in:
            require(op == "home")
            return self.page(self.form("Sign in with Keycloak", "sign"))
        if op == "pending":
            ticket = api.pending(ctx.identity, data["invite"])
            content = f"<p>Show this reference to practice staff in person.</p><output>{text(ticket)}</output>"
            return self.page(content+self.form("Open my record", "enter"), "Awaiting identity verification")
        if op == "enter":
            ctx.epoch = api.login(ctx.identity)
        if not ctx.epoch:
            require(op in ("home", "sign"))
            return self.page(self.form("Present invitation", "pending", fields=self.prompt("Invitation", "invite"))
                             + self.form("Open my record", "enter"))
        epoch = ctx.epoch
        require(api.login(ctx.identity) == epoch)
        status = ""
        if op == "book":
            try:
                outcome, _ = api.book(epoch, data["nonce"], data["slot"], thread=data["thread"],
                                      version=int(data["version"]), target_revision=int(data["target_revision"]))
            except SlotTaken:
                status = "That time is no longer available."
                if data["thread"]:
                    status += " Your original appointment is still booked."
                status += " Choose another time or call scheduling." if self.scheduling else " Choose another time."
            else:
                status = ("Appointment confirmed" if outcome == "confirmed" else
                          "Request already processed. See Visits and history for the current status.")
        elif op == "cancel":
            state, _ = api.cancel(epoch, data["nonce"], data["thread"], int(data["version"]))
            status = {
                "pending": "Cancellation pending staff review",
                "superseded": "This visit has changed. The cancellation request is no longer pending.",
                "cancelled": "Appointment cancelled",
                "declined": "Cancellation declined. See Visits and history for the current status.",
            }[state]
        elif op == "pay":
            api.checkout(epoch, data["bill"], int(data["version"]))
            status = "Payment pending processor confirmation"
        elif op == "task":
            status = api.patient_ack(epoch, data["thread"], data["version"])
        elif op == "calendar":
            require(data.get("version"))
            return ("appointment.ics", "text/calendar",
                    api.calendar(epoch, data["thread"], displayed=data["version"]))
        elif op == "document":
            return ("document.txt", "text/plain", api.document(epoch, data["key"]))
        else:
            require(op in ("home", "enter"))
        content, bills = self.patient_home(epoch)
        if data.get("op") == "home":
            status = self.billing_status(bills)
        return self.page(content, status)

    @staticmethod
    def billing_status(bills):
        """Summarize only the authorized projection on an explicit refresh."""
        if not bills:
            return "Balance unavailable."
        notices = []
        if any(b["amount"] is None for b in bills):
            notices.append("Balance unavailable. Contact billing for help.")
        if any(b["held"] for b in bills):
            notices.append("Payment under review. Check My balance before paying again.")
        if any(b["pending"] and not b["held"] for b in bills):
            notices.append("Payment pending processor confirmation.")
        if any(b["eligible"] and b["amount"] and not b["merchant_ready"] and not b["held"] for b in bills):
            notices.append(PAYMENT_HELP if len(bills) == 1 else "Some online payments are unavailable. Contact billing.")
        if notices:
            return " ".join(notices)
        return "See My balance for amounts due." if any(b["amount"] for b in bills) else "No payment due."

    def patient_home(self, epoch):
        api = self.owner
        visits = api.visits(epoch)
        choices = api.booking_choices(epoch, visits)
        active = [v for v in visits if v["starts"] > api.now and v["eligible"]
                  and v["state"] in ("confirmed", "pending")]
        content = '<section><h2>Next appointment</h2>'
        if active:
            visit = active[0]
            state = "Cancellation pending staff review" if visit["state"] == "pending" else "Confirmed"
            content += timing(visit) + f"<p>{state}</p>"
        else:
            content += "No confirmed upcoming visit"
        content += "</section><h2>Visits and history</h2>"
        tasks = []
        for number, row in enumerate(visits, 1):
            uid = row["thread"]
            description = f"visit-{number}"
            content += (f'<section><span id="{description}">{timing(row)}</span>'
                        f'<p>Status · {text(row["state"])}</p>')
            if row in active:
                content += self.form("Download calendar entry", "calendar", thread=uid,
                                     version=instruction_version(row), described_by=description)
                if row["state"] == "confirmed":
                    if row["instructions"]:
                        anchor = f"visit-tasks-{len(tasks) + 1}"
                        content += (f'<a href="#{anchor}" aria-label="View visit tasks for {timing(row)}">'
                                    'View visit tasks</a>')
                        task = (f'<h3 id="{anchor}" tabindex="-1">{timing(row)}</h3>'
                                f'<p id="{anchor}-instructions">{text(row["instructions"])}</p>')
                        if row["instructions_done"]:
                            task += "<p>Arrival instructions acknowledged</p>"
                        else:
                            task += self.form("Acknowledge arrival instructions", "task", thread=uid,
                                              version=instruction_version(row),
                                              described_by=f"{anchor} {anchor}-instructions")
                        tasks.append(task)
                    if row["enabled"] and row["cutoff"] > api.now:
                        for offer in choices.get(uid, ()):
                            content += self.form("Move to "+timing_label(offer), "book", thread=uid, nonce=opaque(),
                                                 described_by=description,
                                                 version=row["version"], slot=offer["id"],
                                                 target_revision=offer["revision"])
                        content += self.form("Request cancellation", "cancel", thread=uid,
                                             version=row["version"], nonce=opaque(), described_by=description)
            content += "</section>"
        if tasks:
            content += "<section><h2>Visit tasks</h2>" + "".join(tasks) + "</section>"
        content += "<section><h2>Book a visit</h2>"
        for offer in choices[""]:
            content += self.form("Book "+timing_label(offer), "book", slot=offer["id"], nonce=opaque(),
                                 thread="", version=0, target_revision=offer["revision"])
        content += "</section><section><h2>My balance</h2>"
        bills = api.balances(epoch)
        if not bills:
            message = "Balance unavailable. Call billing for help." if self.billing else "Balance unavailable."
            content += f"<p>{message}</p>"
        for number, bill in enumerate(bills, 1):
            description = f"balance-{number}"
            label = f"Balance {number} · " if len(bills) > 1 else ""
            if bill["amount"] is None:
                content += f'<p id="{description}">{label}Balance unavailable. Contact billing for help.</p>'
            else:
                content += f'<p id="{description}">{label}USD {money(bill["amount"])} · {text(bill["explanation"])}</p>'
            if bill["held"]:
                content += "<p>Payment under review. Contact billing before paying again.</p>"
                continue
            if bill["pending"]:
                pending = f"pending-{number}"
                content += f'<p id="{pending}">Awaiting confirmation</p>'
                description += " " + pending
            if bill["eligible"] and bill["amount"] and not bill["merchant_ready"]:
                content += f"<p>{PAYMENT_HELP}</p>"
            if bill["eligible"] and bill["amount"] and bill["can_retry"]:
                pay = "Pay now" if len(bills) == 1 else f"Pay now · Balance {number} · USD {money(bill['amount'])}"
                content += self.form(pay, "pay", bill=bill["id"], version=bill["version"],
                                     described_by=description)
        documents = api.documents(epoch)
        kinds = [doc["kind"] for doc in documents]
        for index, doc in enumerate(documents, 1):
            label = "Download "+doc["kind"]
            if kinds.count(doc["kind"]) > 1:
                issued = datetime.fromtimestamp(doc["issued"], ZoneInfo("UTC"))
                label += f" · Document {index} · {issued:%Y-%m-%d} UTC"
            content += self.form(label, "document", key=doc["id"])
        return content+"</section>"+self.form("Refresh my record", "home"), bills

    def guest(self, op, data):
        api, ctx = self.owner, self.ctx
        if op == "switch":
            require(ctx.guest and data.get("generation") == ctx.generation)
            ctx.kind = ctx.guest = ctx.generation = ""
            op = "home"
        obj = None
        if op in ("visit", "payment"):
            obj = api.guest(data["secret"], op)
            ctx.kind, ctx.guest, ctx.generation = op, data["secret"], opaque()
        if op == "home":
            # Link fragments never reach the server. Always provide both entry
            # fields, even when another tab has an active task.
            resume = self.form("Resume previous task", "refresh", generation=ctx.generation) if ctx.guest else ""
            return self.page("<p>Tap your code field or press Tab until you reach it. No account is needed.</p>"
                             + self.guest_form("visit", "See arrival instructions")
                             + self.guest_form("payment", "View permitted amount") + resume,
                             guest_entry=True)
        require(ctx.guest)
        result = ""
        if op in ("ack", "checkout", "refresh"):
            require(data.get("generation") == ctx.generation)
        if op == "ack":
            result = api.guest_ack(ctx.guest)
        elif op == "checkout":
            api.guest_checkout(ctx.guest)
            result = "Payment pending processor confirmation"
        else:
            require(op in ("home", "visit", "payment", "refresh"))
        if obj is None:
            obj = api.guest(ctx.guest, ctx.kind)
        if ctx.kind == "visit":
            content = f'<h2>Arrival instructions</h2><p id="arrival">{text(obj["instructions"])}</p>'
            if op == "refresh":
                result = "Already acknowledged" if obj["done"] else "Acknowledgment needed"
            elif obj["done"]:
                content += "<p>Already acknowledged</p>"
            if not obj["done"]:
                content += self.form("Acknowledge", "ack", generation=ctx.generation, described_by="arrival")
        else:
            content = f'<h2>Patient Money View</h2><p id="share">USD {money(obj["amount"])} · {text(obj["explanation"])}</p>'
            description = "share"
            if obj["pending"]:
                description += " notice" if op == "refresh" else " awaiting"
            if op == "refresh":
                if obj["pending"]:
                    result = "Awaiting confirmation"
                else:
                    result = "Payment due" if obj["amount"] else "No payment due"
            elif obj["pending"] and obj["can_retry"]:
                content += '<p id="awaiting">Awaiting confirmation</p>'
            if obj["amount"] and not obj["can_retry"]:
                result = ("Awaiting confirmation. " if obj["pending"] else "") + PAYMENT_HELP
            if obj["amount"] and obj["can_retry"]:
                content += self.form("Pay now", "checkout", generation=ctx.generation, described_by=description)
        content += self.form("Refresh", "refresh", generation=ctx.generation)
        return self.page(content+self.form("Use another link", "switch", generation=ctx.generation), result)

    def handle(self, data):
        op = data.get("op", "home")
        if data:
            require(data.get("guard") == self.guard)
        actions = {"staff": self.staff, "patient": self.patient, "guest": self.guest, "verifier": self.verifier}
        require(self.ctx.role in actions)
        return actions[self.ctx.role](op, data)
