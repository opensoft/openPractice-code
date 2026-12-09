"""Replace the one-practice-per-owner index on existing PracticeLab sites."""

import frappe


def execute():
    frappe.db.sql_ddl("ALTER TABLE `tabOpenPractice Practice Setup` DROP INDEX IF EXISTS practice_admin")
