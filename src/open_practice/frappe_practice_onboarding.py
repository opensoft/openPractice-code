"""PracticeLab practice setup and practice-scoped Company connections."""

import re
from uuid import uuid4

import frappe
from frappe.utils import get_datetime

from open_practice.frappe_session_desk import enabled
from open_practice.npi_registry import NPI_PATTERN, RegistryUnavailable, lookup_facility, search_facilities
from open_practice.openhr_company import CompanyConflict, CompanyConnector, CompanyUnavailable


DOCTYPE = "OpenPractice Practice Setup"
SIGNUP_REQUEST = "OpenPractice Signup Request"
ROLE = "OpenPractice Practice Administrator"
SYNTHETIC_NPI_PATTERN = f"S{NPI_PATTERN}"
SYNTHETIC_PRACTICES = {
    "S1992677330": {
        "office_name": "Synthetic Denver QA Office",
        "legal_entity_name": "Synthetic Brett PracticeLab T13 LLC",
        "office_address": "1 Synthetic Avenue, Denver, CO",
    },
}
SETUP_FIELDS = {"office_name": 140, "office_address": 500, "legal_entity_name": 120}
PUBLIC_FIELDS = (
    *SETUP_FIELDS, "npi", "practice_type", "connection_status", "connection_mode",
    "requested_company", "openhr_site", "openhr_company",
)


def verified_practice_email():
    from open_practice.frappe_account_signup import domain_signup_enabled

    user = frappe.session.user
    if user == "Guest" or not domain_signup_enabled():
        return None
    account = frappe.db.get_value("User", user, ["email", "enabled", "creation"], as_dict=True)
    if not account or not account.enabled or not account.email:
        return None
    email = account.email.strip().lower()
    if frappe.cache.get(frappe.cache.make_key(f"openpractice:verified-email:{frappe.session.sid}")) == email.encode():
        return email
    return email if email_link_account(email, account.creation) else None


def email_link_account(email, creation):
    created_at = frappe.db.get_value(SIGNUP_REQUEST, {"email": email}, "email_link_user_created_at")
    return bool(created_at and creation and get_datetime(created_at) == get_datetime(creation))


def require_admin():
    if not enabled() or not (
        ROLE in frappe.get_roles() or verified_practice_email()
        or frappe.db.exists(DOCTYPE, {"practice_admin": frappe.session.user})
    ):
        raise frappe.PermissionError


def self_service_creator(user):
    return bool(frappe.db.get_value(SIGNUP_REQUEST, {"email": user}, "self_service_creator"))


def _required(value, size):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > size:
        frappe.throw(f"Enter a value between 1 and {size} characters.")
    return value.strip()


def synthetic_npis_enabled():
    return frappe.local.site in ("practicelab.opensoft.dev", "practicelab.localhost") and enabled()


def _npi(value):
    value = value.strip() if isinstance(value, str) else ""
    if re.fullmatch(NPI_PATTERN, value):
        return value
    if synthetic_npis_enabled():
        if re.fullmatch(SYNTHETIC_NPI_PATTERN, value):
            return value
        frappe.throw("Enter a 10-digit NPI or a synthetic identifier beginning with S followed by 10 digits.")
    frappe.throw("Enter a 10-digit NPI.")


def _practice_details(fields):
    city_state = ", ".join(filter(None, (fields.get("city"), fields.get("region"))))
    locality = " ".join(filter(None, (city_state, fields.get("postal_code"))))
    address = "\n".join(filter(None, (fields.get("street_address"), fields.get("address_line_2"), locality)))
    return {
        "office_name": fields.get("name", ""),
        "legal_entity_name": fields.get("legal_name", ""),
        "office_address": address if fields.get("street_address") else "",
    }


def _draft(practice=None, *, lock=False):
    if practice:
        if not isinstance(practice, str):
            raise frappe.PermissionError
        if frappe.db.get_value(DOCTYPE, practice, "practice_admin", for_update=lock) != frappe.session.user:
            raise frappe.PermissionError
        return frappe.get_doc(DOCTYPE, practice, for_update=lock)

    # Keep the original practice as the default for callers that omit a practice ID.
    name = frappe.db.get_value(
        DOCTYPE, {"practice_admin": frappe.session.user}, order_by="creation asc, name asc", for_update=lock,
    )
    return frappe.get_doc(DOCTYPE, name, for_update=lock) if name else None


def _show(draft):
    return {"practice": draft.name, **{field: draft.get(field) for field in PUBLIC_FIELDS}} if draft else {}


def _connector():
    return CompanyConnector(
        frappe.conf.get("open_practice_openhr_url", ""),
        frappe.conf.get("open_practice_openhr_token", ""),
        allow_test_http=frappe.conf.get("open_practice_openhr_test_http") == 1,
        site_name=frappe.conf.get("open_practice_openhr_site_name"),
        country=frappe.conf.get("open_practice_openhr_country", "United States"),
        currency=frappe.conf.get("open_practice_openhr_currency", "USD"),
    )


@frappe.whitelist(methods=["GET"])
def get_setup(practice=None):
    require_admin()
    return _show(_draft(practice))


@frappe.whitelist(methods=["POST"])
def lookup_npi(npi):
    require_admin()
    npi = _npi(npi)
    if npi.startswith("S"):
        fields = SYNTHETIC_PRACTICES.get(npi)
        return {"match": "synthetic", "fields": fields} if fields else {"match": "synthetic_not_found"}
    try:
        result = lookup_facility(npi)
    except RegistryUnavailable:
        return {"match": "unavailable"}
    if result["match"] == "organization":
        return {"match": "organization", "fields": _practice_details(result["fields"])}
    return result


@frappe.whitelist(methods=["POST"])
def search_npis(practice_name="", city="", region="", postal_code=""):
    require_admin()
    criteria = {}
    for key, value, maximum in (
        ("name", practice_name, 140), ("city", city, 100), ("region", region, 2), ("postal_code", postal_code, 10),
    ):
        if not isinstance(value, str) or len(value.strip()) > maximum:
            frappe.throw("Check the practice name and location before searching.")
        criteria[key] = value.strip()
    if not (criteria["name"] or criteria["city"] or criteria["postal_code"]):
        frappe.throw("Enter a practice name, city, or ZIP code to find an NPI.")
    try:
        result = search_facilities({
            **criteria, "legal_name": "", "street_address": "", "address_line_2": "", "facility_type": "",
        })
    except RegistryUnavailable:
        return {"unavailable": True}
    return {
        "matches": [
            {"npi": match["npi"], "fields": _practice_details(match["fields"])}
            for match in result["matches"]
        ],
        "limited": result["limited"],
    }


SHARED_EMAIL_DOMAINS = frozenset({
    "aol.com", "gmail.com", "googlemail.com", "hotmail.com", "icloud.com",
    "live.com", "mac.com", "me.com", "msn.com", "outlook.com",
    "proton.me", "protonmail.com", "yahoo.com", "ymail.com",
})


def organization_email_domain(email):
    domain = email.rsplit("@", 1)[1]
    return None if domain in SHARED_EMAIL_DOMAINS else domain


def _email_link_domain(user):
    if not email_link_account(user, frappe.db.get_value("User", user, "creation")):
        return None
    domain = organization_email_domain(user)
    if domain and frappe.db.exists(DOCTYPE, {"signup_domain": domain}):
        return None
    return domain


@frappe.whitelist(methods=["POST"])
def save_setup(office_name, office_address, legal_entity_name, practice_type, npi=None, practice=None, setup_id=None):
    require_admin()
    values = dict(office_name=office_name, office_address=office_address, legal_entity_name=legal_entity_name)
    values = {field: _required(values[field], maximum) for field, maximum in SETUP_FIELDS.items()}
    if npi is not None:
        npi = "" if isinstance(npi, str) and not npi.strip() else _npi(npi)
        if npi.startswith("S") and npi not in SYNTHETIC_PRACTICES:
            frappe.throw("No synthetic practice found for this identifier.")
        values["npi"] = npi
    if practice_type not in ("Single practitioner", "Group"):
        frappe.throw("Choose Single practitioner or Group.")
    values["practice_type"] = practice_type
    # Serialize first saves and retries for this owner.
    user = frappe.session.user
    frappe.db.get_value("User", user, "name", for_update=True)
    if setup_id is not None:
        if practice or not isinstance(setup_id, str) or not re.fullmatch(r"[0-9a-f]{32}", setup_id):
            frappe.throw("Start practice setup again.")
        if not verified_practice_email():
            raise frappe.PermissionError
        previous = frappe.db.get_value(DOCTYPE, {"request_id": setup_id}, "name", for_update=True)
        if previous:
            return _show(_draft(previous, lock=True))
        draft = None
    else:
        draft = _draft(practice, lock=True)
    if draft and draft.create_submitted and draft.legal_entity_name != legal_entity_name.strip():
        frappe.throw("The legal entity is fixed for this Company request.")
    if draft and draft.openhr_company and draft.legal_entity_name != legal_entity_name.strip():
        frappe.throw("The legal entity is fixed for this Company connection.")
    if not draft:
        draft = frappe.new_doc(DOCTYPE)
        draft.practice_admin = frappe.session.user
        draft.request_id = setup_id or uuid4().hex
        draft.signup_domain = _email_link_domain(draft.practice_admin)
    draft.update(values)
    try:
        draft.save(ignore_permissions=True)
    except frappe.UniqueValidationError:
        domain = draft.signup_domain
        if not draft.is_new() or not domain or not frappe.db.get_value(
            DOCTYPE, {"signup_domain": domain}, "name", for_update=True,
        ):
            raise
        draft.signup_domain = None
        draft.save(ignore_permissions=True)
    return _show(draft)


@frappe.whitelist(methods=["POST"])
def connect_company(mode, company_id=None, confirmed=False, practice=None):
    require_admin()
    if mode == "Link existing Company" and (
        self_service_creator(frappe.session.user) or ROLE not in frappe.get_roles()
    ):
        raise frappe.PermissionError
    draft = _draft(practice, lock=True)
    if not draft:
        frappe.throw("Save the practice first.")
    if draft.openhr_company:
        return _show(draft)
    if mode not in ("Create Company", "Link existing Company"):
        frappe.throw("Choose how to connect the Company.")
    if mode == "Link existing Company":
        company_id = _required(company_id, 140)
        if confirmed not in (True, 1, "1", "true"):
            frappe.throw("Confirm that the selected Company represents this legal entity.")
    if draft.create_submitted and mode != "Create Company":
        frappe.throw("Resolve the pending create request before selecting an existing Company.")

    draft.connection_mode = mode
    draft.requested_company = company_id if mode == "Link existing Company" else None

    def mark_submitted():
        draft.create_submitted = 1
        # Persist the request and its target before sending a write to openHR.
        # Concurrent requests that pass the initial lookup must reread this marker.
        draft.connection_status = "Connection unresolved"
        draft.save(ignore_permissions=True)
        frappe.db.commit()

    notice = None
    try:
        connector = _connector()
        if draft.openhr_site and draft.openhr_site != connector.site:
            raise CompanyConflict("The configured openHR site changed for this request.")
        draft.openhr_site = connector.site
        if mode == "Create Company":
            if draft.create_submitted:
                # Release the read lock so the original request can save its result.
                frappe.db.commit()
            company = connector.create_or_recover(
                draft.request_id, draft.legal_entity_name,
                submitted=draft.create_submitted, mark_submitted=mark_submitted,
            )
        else:
            company = connector.link(company_id, draft.request_id)
    except CompanyUnavailable:
        draft.connection_status = "Connection unresolved"
    except CompanyConflict as error:
        draft.connection_status = "Company needs review"
        notice = str(error)
    else:
        draft.openhr_company = company
        draft.connection_status = "Company connected"

    if draft.create_submitted:
        # A retry can have finished reconciliation during the original HTTP call.
        current = _draft(draft.name, lock=True)
        if current.openhr_company:
            return _show(current)
        current.openhr_company = draft.openhr_company
        current.connection_status = draft.connection_status
        draft = current
    draft.save(ignore_permissions=True)
    result = _show(draft)
    if notice:
        result["notice"] = notice
    return result
