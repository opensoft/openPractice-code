"""Resolve the optional deployment binding for the current Frappe site."""

from importlib import import_module

import frappe


def site_binding(setting):
    if frappe.conf.get(setting) != 1 or not frappe.request.is_secure:
        raise frappe.DoesNotExistError
    try:
        return import_module("open_practice.portal_site")
    except ModuleNotFoundError as exc:
        if exc.name != "open_practice.portal_site":
            raise
        raise frappe.DoesNotExistError from None
