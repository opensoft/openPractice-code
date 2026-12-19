"""T026 only. Exercise installed Frappe mail with a throwaway loopback receiver."""

from email import policy
from email.parser import BytesParser
from http.client import HTTPConnection
import json
import re

import frappe
from frappe.email.email_body import EMail
from frappe.email.smtp import SMTPServer

import t026_store

SENDER = "practice@example.invalid"
RECIPIENT = "registry@example.invalid"
SUBJECT = "Synthetic openPractice invitation"
INTRO = "Enter this code in the test portal. The practice must verify your identity."


def enabled():
    t026_store.check_site()
    return frappe.conf.get("t026_invitation_inbox") == "mailpit"


def message_id(index):
    return f"t026-{int(index)}@example.invalid"


def on_commit(destination, value):
    """The private inbox is transactional. Only committed emails reach SMTP."""
    if not enabled() or destination != RECIPIENT or not re.fullmatch(r"[\w-]{32}", value, re.ASCII):
        raise RuntimeError("Unexpected synthetic invitation")
    index = frappe.db.sql("SELECT LAST_INSERT_ID()")[0][0]
    mail = EMail(sender=SENDER, recipients=[destination], subject=SUBJECT,
                 email_account=frappe._dict(email_id=SENDER), expose_recipients="header")
    mail.set_text(f"{INTRO}\n\n{value}\n")
    mail.set_message_id(message_id(index))
    wire = mail.as_string()

    def send():
        # No relay settings, credentials, application mail queue or remote endpoints.
        smtp = SMTPServer("127.0.0.1", port=1025, timeout=5)
        try:
            smtp.session.sendmail(SENDER, [RECIPIENT], wire)
        finally:
            smtp.quit()

    frappe.db.after_commit.add(send)


def _get(path):
    conn = HTTPConnection("127.0.0.1", 8025, timeout=5)
    try:
        conn.request("GET", "/api/v1/" + path)
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError("Local test inbox unavailable")
        return response.read()
    finally:
        conn.close()


def messages():
    if not enabled():
        raise RuntimeError("Local test inbox is off")
    data = json.loads(_get("messages"))
    rows = data["messages"]
    assert len(rows) == data["total"] == len({row["MessageID"] for row in rows})
    return {row["MessageID"]: row["ID"] for row in rows}


def receive(index):
    """Read only the message matching this delivery, including on a second read."""
    key = message_id(index)
    delivered = messages()[key]
    msg = BytesParser(policy=policy.default).parsebytes(_get(f"message/{delivered}/raw"))
    assert msg.get_all("Message-ID") == [f"<{key}>"]
    assert msg.get_all("From") == [SENDER] and msg.get_all("To") == [RECIPIENT]
    assert msg.get_all("Subject") == [SUBJECT] and not msg["Cc"] and not msg["Bcc"]
    part, = [item for item in msg.walk() if not item.is_multipart()]
    assert part.get_content_type() == "text/plain" and not part.is_attachment()
    intro, blank, code = part.get_content().splitlines()
    assert intro == INTRO and blank == "" and re.fullmatch(r"[\w-]{32}", code, re.ASCII)
    assert all(code not in str(header) for item in msg.walk() for header in item.values())
    return code
