"""Exercise the PracticeLab account boundary against a disposable Keycloak."""

import json
import os
import re
from secrets import token_hex
import subprocess
from urllib.request import urlopen
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from playwright.sync_api import expect, sync_playwright

from signup_smoke import FRESH, SITE, bench, flush, mail_link, messages, toggle_signup


ISSUER = "http://qa-oidc.test:8080/realms/practice-test"
CLIENT = "openpractice-test"
APPLICANT = "oidc-applicant@example.invalid"
OUTSIDER = "oidc-outsider@example.invalid"
CALLBACK = "/api/method/open_practice.frappe_keycloak.callback"
INVITE = re.compile(r'https?://[^"\s]+/start#invite=[a-f0-9]{64}\.[a-f0-9]{64}')


def config(key, value, *, parse=False):
    args = ["docker", "exec", "practice", "bench", "--site", SITE, "set-config"]
    if parse:
        args.append("-p")
    subprocess.run([*args, key, value], check=True, stdout=subprocess.DEVNULL)


def start_keycloak(origin, password):
    client_secret = token_hex(28)
    users = {}
    for email in (FRESH, APPLICANT, OUTSIDER):
        users[email] = {
            "id": token_hex(16), "username": email, "email": email,
            "emailVerified": True, "enabled": True, "firstName": "Synthetic", "lastName": "QA",
            "credentials": [{"type": "password", "value": password, "temporary": False}],
        }
    realm = {
        "realm": "practice-test", "enabled": True, "sslRequired": "none", "loginWithEmailAllowed": True,
        "clients": [{
            "clientId": CLIENT, "enabled": True, "protocol": "openid-connect",
            "publicClient": False, "secret": client_secret, "standardFlowEnabled": True,
            "directAccessGrantsEnabled": False, "serviceAccountsEnabled": False,
            "redirectUris": [origin + CALLBACK], "attributes": {"pkce.code.challenge.method": "S256"},
        }],
        "users": list(users.values()),
    }
    with TemporaryDirectory() as folder:
        fixture = Path(folder, "practice-test-realm.json")
        fixture.write_text(json.dumps(realm), encoding="utf-8")
        subprocess.run([
            "docker", "run", "-d", "--name", "practicelab-keycloak", "--network", "practicelab",
            "--network-alias", "qa-oidc.test", "-p", "127.0.0.1:8080:8080",
            "-v", f"{fixture}:/opt/keycloak/data/import/practice-test-realm.json:ro",
            "quay.io/keycloak/keycloak:26.4.7", "start-dev", "--import-realm",
            "--hostname=http://qa-oidc.test:8080",
        ], check=True, stdout=subprocess.DEVNULL)
        deadline = monotonic() + 90
        while True:
            try:
                with urlopen(ISSUER + "/.well-known/openid-configuration", timeout=3) as response:
                    if json.load(response)["issuer"] != ISSUER:
                        raise RuntimeError("Disposable Keycloak returned the wrong issuer")
                    break
            except OSError:
                if monotonic() >= deadline:
                    raise RuntimeError("Disposable Keycloak did not become ready") from None
                sleep(2)
    config("open_practice_keycloak_issuer", ISSUER)
    config("open_practice_keycloak_client", CLIENT)
    config("open_practice_keycloak_secret", client_secret)
    config("open_practice_keycloak", "1", parse=True)
    toggle_signup("1")
    bench("open_practice.frappe_keycloak.link_existing_user", FRESH, users[FRESH]["id"])


def authenticate(page, email, password):
    expect(page).to_have_url(re.compile(re.escape(ISSUER) + "/"), timeout=25_000)
    page.locator("#username").fill(email)
    page.locator("#password").fill(password)
    page.locator("#kc-login").click()


def start(page, origin, email, password):
    page.goto(origin + "/start")
    page.get_by_label("Work email").fill(email)
    page.get_by_role("button", name="Next").click()
    authenticate(page, email, password)


def verify(playwright, origin, password):
    browser = playwright.chromium.launch()
    existing = browser.new_page()
    start(existing, origin, FRESH, password)
    expect(existing).to_have_url(origin + "/new-practice", timeout=20_000)
    expect(existing.get_by_label("Office name")).to_have_value("Synthetic Signup Office")
    expect(existing.get_by_label("Legal entity name")).to_have_value("Synthetic Signup LLC")

    applicant = browser.new_page()
    start(applicant, origin, APPLICANT, password)
    expect(applicant.get_by_role("button", name="Request access")).to_be_visible()
    csrf = applicant.locator('meta[name="practicelab-csrf"]').get_attribute("content")
    native = applicant.request.post(
        origin + "/api/method/open_practice.frappe_account_signup.request_signup",
        data={"email": OUTSIDER}, headers={"X-Frappe-CSRF-Token": csrf},
    )
    assert native.status == 403
    native_verify = applicant.request.post(
        origin + "/api/method/open_practice.frappe_account_signup.verify_signup",
        data={"request_id": "0" * 64, "token": "0" * 64},
        headers={"X-Frappe-CSRF-Token": csrf},
    )
    assert native_verify.status == 403
    assert applicant.request.get(origin + "/api/method/open_practice.frappe_practice_onboarding.get_setup").status == 403
    applicant.get_by_role("button", name="Request access").click()
    expect(applicant.get_by_role("status")).to_have_text("Access requested. A QA operator will review your request.")
    assert applicant.request.get(origin + "/api/resource/OpenPractice%20Signup%20Request").status in (401, 403)

    operator = browser.new_page()
    assert operator.request.post(origin + "/api/method/login", data={"usr": "Administrator", "pwd": password}).ok
    operator.goto(origin + "/signup-review")
    request = operator.locator("form.issue-invite").filter(has_text=APPLICANT)
    request.get_by_role("button", name="Send practice invite").click()
    expect(operator.get_by_role("status")).to_have_text("Practice invitation queued.")
    flush()

    mailbox = playwright.request.new_context(base_url="http://127.0.0.1:8025")
    message = next(item for item in messages(mailbox) if item["To"][0]["Address"] == APPLICANT)
    link = mail_link(mailbox, message, INVITE)

    outsider = browser.new_page()
    outsider.goto(link)
    outsider.get_by_role("button", name="Accept invitation").click()
    authenticate(outsider, OUTSIDER, password)
    expect(outsider.get_by_role("alert")).to_contain_text("This invitation is unavailable")
    assert outsider.request.get(origin + "/api/method/open_practice.frappe_practice_onboarding.get_setup").status == 403

    new_admin = browser.new_page()
    new_admin.goto(link)
    new_admin.get_by_role("button", name="Accept invitation").click()
    authenticate(new_admin, APPLICANT, password)
    expect(new_admin).to_have_url(origin + "/new-practice", timeout=20_000)
    expect(new_admin.get_by_role("heading", name="New Practice")).to_be_visible()
    expect(new_admin.get_by_label("Office name")).to_have_value("")
    assert new_admin.request.get(origin + "/signup-review").status == 403
    assert new_admin.request.get(origin + "/api/resource/OpenPractice%20Claim%20Batch").status == 403

    toggle_signup("0")
    returning = browser.new_page()
    start(returning, origin, FRESH, password)
    expect(returning).to_have_url(origin + "/new-practice", timeout=20_000)
    expect(returning.get_by_label("Office name")).to_have_value("Synthetic Signup Office")

    closed = browser.new_page()
    start(closed, origin, OUTSIDER, password)
    expect(closed.get_by_role("alert")).to_have_text("New access requests are currently paused.")
    expect(closed.get_by_role("button", name="Request access")).to_have_count(0)

    password_only = browser.new_page()
    response = password_only.request.post(origin + "/api/method/login", data={"usr": FRESH, "pwd": password})
    assert response.status == 401, "A linked administrator must use Keycloak"
    browser.close()
    print("PASS: Keycloak preserved existing setup, routed an access request, and accepted only the matching invitation.")


if __name__ == "__main__":
    url = os.environ["PRACTICELAB_URL"].rstrip("/")
    secret = os.environ["PRACTICELAB_SMOKE_PASSWORD"]
    start_keycloak(url, secret)
    with sync_playwright() as browser_runtime:
        verify(browser_runtime, url, secret)
    config("open_practice_keycloak", "0", parse=True)
    toggle_signup("0")
