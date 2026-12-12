"""Bind existing completed practice setups during the registry upgrade."""

import frappe

from open_practice.registry.practice_binding import CONNECTED, SETUP, bind_completed_setup


def execute():
    for setup_name in frappe.get_all(SETUP, filters={"connection_status": CONNECTED}, pluck="name", order_by="name"):
        bind_completed_setup(setup_name)
