"""Replace the original unique owner index with a regular lookup index."""

import frappe


def execute():
    table = "tabOpenPractice Practice Setup"
    unique = frappe.db.get_column_index(table, "practice_admin", unique=True)
    if unique:
        name = unique.Key_name.replace("`", "``")
        frappe.db.sql_ddl(f"ALTER TABLE `{table}` DROP INDEX `{name}`")
    if not frappe.db.get_column_index(table, "practice_admin"):
        frappe.db.sql_ddl(f"ALTER TABLE `{table}` ADD INDEX `practice_admin_index` (`practice_admin`)")
