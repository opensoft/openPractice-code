"""Install the local-minute lookup indexes on existing Session Desk sites."""

from open_practice.open_practice.doctype.openpractice_desk_appointment.openpractice_desk_appointment import (
    on_doctype_update,
)


def execute():
    on_doctype_update()
