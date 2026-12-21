"""Follow installed_recovery on the same disposable registry bench."""

import frappe
import t026 as f


def change(statement, args=()):
    f.db.lock()
    f.db.execute(statement, args)
    f.db.commit()


def revisions():
    f.pid = f.scalar("SELECT patient FROM money WHERE id='n'")
    fields = {
        "eligible": (0, 1), "guest": (0, 1), "readable": (0, 1),
        "patient": ("other-patient", f.pid), "amount": (0, 1275),
        "explanation": ("Updated share", "Visit share"),
    }
    posted, documents = f.count("paid"), f.count("documents")
    for field, values in fields.items():
        bill = "revision-" + field
        change("INSERT INTO money VALUES(?,?,1275,'Visit share',1,1,1,1)", (bill, f.pid))
        link = f.send("payment", bill)
        change("UPDATE money SET amount=amount,eligible=eligible WHERE id=?", (bill,))
        assert f.call("guest", link, "payment")["amount"] == 1275
        if field == "eligible":
            checkout = f.call("guest_checkout", link)
        for value in values:
            change(f"UPDATE money SET {field}=? WHERE id=?", (value, bill))
        assert f.db.execute("SELECT version FROM money WHERE id=?", (bill,)).fetchone()[0] == 3
        assert f.db.execute("SELECT revoked FROM links WHERE target=?", (bill,)).fetchone()[0] == 1
        f.refused("guest", link, "payment")
        f.refused("guest_checkout", link)
    for _ in range(2):
        f.refused("confirm_processor", checkout=checkout, account="processor-A",
                  currency="USD", amount=1275, event="late-payment")
    assert f.scalar("SELECT held_event FROM checkout WHERE bill='revision-eligible'") == "late-payment"
    assert f.scalar("SELECT amount FROM money WHERE id='revision-eligible'") == 1275
    assert (f.count("paid"), f.count("documents")) == (posted, documents)
    print("PASS: Six billing reversals and delayed payment retry")


if __name__ == "__main__":
    f.db = f.connect()
    try:
        revisions()
    finally:
        frappe.db.rollback()
        frappe.destroy()
