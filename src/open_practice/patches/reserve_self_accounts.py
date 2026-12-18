"""Reserve private self guarantor numbers without creating dated assignments."""

from uuid import uuid4

import frappe

from open_practice.registry.guarantors import consistent_account_number


def _backfill_page(practice, rows):
    # Batch the legacy lookup and write. A patch runs in one transaction.
    slots = ", ".join(["%s"] * len(rows))
    history = frappe.db.sql(
        f"""SELECT DISTINCT guarantor_party, account_ref FROM `tabRegistry Guarantor Assignment`
            WHERE practice = %s AND guarantor_party IN ({slots}) FOR UPDATE""",
        (practice, *(party for _, party, _ in rows)),
    )
    assigned = {}
    for party, number in history:
        assigned.setdefault(party, []).append(number)
    values = []
    for patient, party, existing in rows:
        number = consistent_account_number(existing, assigned.get(party, ()))
        values.extend((patient, number or uuid4().hex))
    cases = " ".join(["WHEN %s THEN %s"] * len(rows))
    frappe.db.sql(
        f"""UPDATE `tabRegistry Patient Role` SET self_account_ref = CASE name {cases} END
            WHERE practice = %s AND name IN ({slots})
              AND (self_account_ref IS NULL OR self_account_ref = '')""",
        (*values, practice, *(patient for patient, _, _ in rows)),
    )


def execute():
    for practice in frappe.get_all("Registry Practice", pluck="name", order_by="name asc"):
        if not frappe.db.get_value("Registry Practice", practice, "name", for_update=True):
            continue
        after = ""
        while True:
            rows = frappe.db.sql(
                """SELECT patient.name, patient.party, account.name
                     FROM `tabRegistry Patient Role` AS patient
                LEFT JOIN `tabRegistry Guarantor Account` AS account
                       ON account.party = patient.party AND account.practice = patient.practice
                    WHERE patient.practice = %s AND patient.name > %s
                      AND (patient.self_account_ref IS NULL OR patient.self_account_ref = '')
                    ORDER BY patient.name LIMIT 250 FOR UPDATE""",
                (practice, after),
            )
            if not rows:
                break
            _backfill_page(practice, rows)
            after = rows[-1][0]
