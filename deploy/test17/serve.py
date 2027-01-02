"""Host-gated test entry to Frappe with no site override or external routing."""

from frappe.app import application as frappe_app


def application(environ, start_response):
    if environ["HTTP_HOST"] not in ("practice.test:8000", "north.test:8000", "south.test:8000"):
        start_response("400 Bad Request", [])
        return []
    environ.pop("HTTP_X_FRAPPE_SITE_NAME", None)

    def headers(status, items, exc_info=None):
        items.extend(
            [
                ("Referrer-Policy", "no-referrer"),
                ("Cache-Control", "no-store"),
                ("X-Frame-Options", "DENY"),
            ]
        )
        return start_response(status, items, exc_info)

    return frappe_app(environ, headers)
