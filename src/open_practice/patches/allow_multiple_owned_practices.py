"""Replace the one-practice-per-owner index on existing PracticeLab sites."""

import frappe


def execute():
    doctype = "OpenPractice Practice Setup"
    frappe.db.add_index(doctype, ["practice_admin"], index_name="practice_admin_lookup")
    frappe.db.sql("ALTER TABLE `tabOpenPractice Practice Setup` DROP INDEX IF EXISTS practice_admin")
