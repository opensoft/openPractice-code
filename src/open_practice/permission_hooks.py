"""Bridge openPractice denial-only hooks to Frappe's controller permission contract."""


def _controller_result(decision):
    import frappe

    # Frappe 15 stops at the first non-None result. Frappe 16 treats any
    # falsy result as a veto. Keep the normal role checks and other hooks
    # in control when our policy has no objection.
    if decision is None and frappe.__version__.startswith("16."):
        return True
    return decision


def claim_batch(doc, user=None, ptype=None):
    from open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import (
        registry_batch_has_permission,
    )

    return _controller_result(registry_batch_has_permission(doc, user=user, ptype=ptype))


def billing_case(doc, user=None, ptype=None):
    from open_practice.desk_billing import registry_case_has_permission

    return _controller_result(registry_case_has_permission(doc, user=user, ptype=ptype))


def appointment(doc, user=None, ptype=None):
    from open_practice.open_practice.doctype.openpractice_desk_appointment.openpractice_desk_appointment import (
        legacy_has_permission,
    )

    return _controller_result(legacy_has_permission(doc, user=user, permission_type=ptype))
