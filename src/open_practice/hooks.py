app_name = "open_practice"
app_title = "openPractice"
app_publisher = "Opensoft"
app_description = "Practice operations and billing"
app_license = "Apache-2.0"

fixtures = [
    {"dt": "Role", "filters": [["name", "in", [
        "OpenPractice Test Biller", "OpenPractice Billing Evidence", "OpenPractice Scheduler",
        "OpenPractice Practice Administrator",
    ]]]}
]
after_install = [
    "open_practice.private_doctypes.reconcile",
    "open_practice.frappe_session_desk.seed",
]
after_sync = "open_practice.frappe_session_desk.seed_workspace"
after_migrate = [
    "open_practice.private_doctypes.reconcile",
    "open_practice.frappe_session_desk.seed",
    "open_practice.frappe_session_desk.seed_workspace",
    "open_practice.ehr_store.install_tables",
]

get_website_user_home_page = "open_practice.www.home.home_page"

web_include_js = ["/assets/open_practice/onboarding/login_prefill.js"]

doc_events = {
    "DocType": {"before_insert": "open_practice.private_doctypes.before_insert"},
    "OpenPractice Practice Setup": {"on_update": "open_practice.registry.practice_binding.on_setup_update"},
}

permission_query_conditions = {
    "OpenPractice Claim Batch": "open_practice.open_practice.doctype.openpractice_claim_batch"
                                ".openpractice_claim_batch.registry_batch_permission_query",
    "OpenPractice Billing Case": "open_practice.desk_billing.registry_case_permission_query",
    "OpenPractice Desk Appointment": "open_practice.open_practice.doctype.openpractice_desk_appointment"
                                      ".openpractice_desk_appointment.legacy_permissions_query",
}
has_permission = {
    "OpenPractice Claim Batch": "open_practice.permission_hooks.claim_batch",
    "OpenPractice Billing Case": "open_practice.permission_hooks.billing_case",
    "OpenPractice Desk Appointment": "open_practice.permission_hooks.appointment",
}

before_request = ["open_practice.registry.recovery.require_serving", "open_practice.staff_sso.before_request"]
before_job = ["open_practice.registry.recovery.require_serving"]
after_request = ["open_practice.registry.api.v1.prevent_cache"]

on_logout = "open_practice.staff_sso.forget_session"

on_login = [
    "open_practice.frappe_keycloak.require_bound_user_sso",
    "open_practice.frappe_account_signup.set_signup_login_destination",
]

scheduler_events = {
    "cron": {
        "* * * * *": [
            "open_practice.ehr_links.dispatch",
            "open_practice.registry.ehr_calendar.publish_due",
            "open_practice.registry.ehr_charge_intake.assess_due",
            "open_practice.registry.ehr_correction_site.escalate_due",
        ],
        "15 12 * * *": ["open_practice.rebalance_scheduler.scheduled_review"],
    }
}

openpractice_patient_link_peer = ["open_practice.ehr_handoff.peer"]
