"""Exercise the PracticeLab account boundary against a disposable Keycloak."""

from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
import re
from secrets import token_hex
from ssl import create_default_context
from threading import Barrier
from urllib.error import HTTPError
from urllib.parse import quote
import subprocess
from urllib.request import Request, urlopen
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from playwright.sync_api import expect, sync_playwright

from signup_smoke import (
    JOIN_LINK, OWNER as FRESH, PRACTICE, PROVIDER, SITE, VERIFY_LINK,
    bench, captures, link_credentials, mail_link, post, toggle_signup,
)


ISSUER = "https://qa-oidc.test:8443/realms/practice-test"
CLIENT = "openpractice-test"
APPLICANT = "oidc-applicant@example.invalid"
OUTSIDER = "oidc-outsider@example.invalid"
NEW_PROVIDER = "oidc-provider@example.invalid"
FIRST_PRACTICE_DOMAIN = "first-practice.example.invalid"
LATE_PROSPECT = f"unconfirmed@{FIRST_PRACTICE_DOMAIN}"
SHARED_DOMAINS = ("gmail.com", "outlook.com")
GMAIL_REQUESTER = "verified-join-qa@gmail.com"
SHARED_INVITEES = tuple(f"synthetic-qa-invite@{domain}" for domain in SHARED_DOMAINS)
SHARED_OTHER_USERS = tuple(f"synthetic-qa-other@{domain}" for domain in SHARED_DOMAINS)
CALLBACK = "/api/method/open_practice.frappe_keycloak.callback"
INVITE = re.compile(r'https?://[^"\s]+/start#invite=[a-f0-9]{64}\.[a-f0-9]{64}')

HERO = ".dashboard-hero"
PRACTICE_SETUP = "Practice setup"
OFFICE_NAME = "Office name"
MY_PRACTICE = "My Practice"
REVIEWED_OFFICE = "Synthetic Reviewed Office"
EXISTING_OFFICE = "Synthetic Signup Office"
SETUP_API = "/api/method/open_practice.frappe_practice_onboarding.get_setup"
SAVE_SETUP_API = "/api/method/open_practice.frappe_practice_onboarding.save_setup"
VERIFY_EMAIL = "Verify work email"
NEW_PRACTICE = "/new-practice"
SIGNUP_REVIEW = "/signup-review"
LEGAL_ENTITY = "Legal entity name"

def config(key, value, *, parse=False):
    parse_option = ("-p",) if parse else ()
    subprocess.run([
        "docker", "exec", "practice", "bench", "--site", SITE, "set-config",
        *parse_option, key, value,
    ], check=True, stdout=subprocess.DEVNULL)


def test_certificate(folder):
    cert = folder / "qa-oidc.crt"
    key = folder / "qa-oidc.key"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=qa-oidc.test", "-addext", "subjectAltName=DNS:qa-oidc.test",
        "-keyout", str(key), "-out", str(cert),
    ], check=True, stderr=subprocess.DEVNULL)
    key.chmod(0o644)
    subprocess.run([
        "docker", "cp", str(cert), "practice:/usr/local/share/ca-certificates/qa-oidc.crt",
    ], check=True)
    subprocess.run(["docker", "exec", "-u", "root", "practice", "update-ca-certificates"], check=True)
    subprocess.run([
        "docker", "exec", "-u", "root", "practice", "sh", "-ec",
        'ca=$(env/bin/python -m certifi); if [ "$(readlink -f "$ca")" != /etc/ssl/certs/ca-certificates.crt ]; '
        'then cat /usr/local/share/ca-certificates/qa-oidc.crt >> "$ca"; fi',
    ], check=True)
    public_key = subprocess.check_output(["openssl", "x509", "-in", str(cert), "-noout", "-pubkey"])
    der = subprocess.check_output(["openssl", "pkey", "-pubin", "-outform", "DER"], input=public_key)
    return cert, key, b64encode(sha256(der).digest()).decode("ascii")


def start_keycloak(origin, password):
    client_secret = token_hex(28)
    users = {}
    for email in (FRESH, APPLICANT, OUTSIDER, PROVIDER, NEW_PROVIDER, LATE_PROSPECT, GMAIL_REQUESTER,
                  *SHARED_INVITEES, *SHARED_OTHER_USERS):
        users[email] = {
            "id": token_hex(16), "username": email, "email": email,
            "emailVerified": email != NEW_PROVIDER, "enabled": True, "firstName": "Synthetic", "lastName": "QA",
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
        cert, key, pin = test_certificate(Path(folder))
        fixture = Path(folder, "practice-test-realm.json")
        fixture.write_text(json.dumps(realm), encoding="utf-8")
        subprocess.run([
            "docker", "run", "-d", "--name", "practicelab-keycloak", "--network", "practicelab",
            "--network-alias", "qa-oidc.test", "-p", "127.0.0.1:8443:8443",
            "-v", f"{fixture}:/opt/keycloak/data/import/practice-test-realm.json:ro",
            "-v", f"{cert}:/opt/keycloak/conf/qa-oidc.crt:ro",
            "-v", f"{key}:/opt/keycloak/conf/qa-oidc.key:ro",
            "quay.io/keycloak/keycloak:26.4.7", "start-dev", "--import-realm",
            "--hostname=https://qa-oidc.test:8443", "--http-enabled=false",
            "--https-certificate-file=/opt/keycloak/conf/qa-oidc.crt",
            "--https-certificate-key-file=/opt/keycloak/conf/qa-oidc.key",
        ], check=True, stdout=subprocess.DEVNULL)
        context = create_default_context(cafile=str(cert))
        deadline = monotonic() + 90
        while True:
            try:
                with urlopen(ISSUER + "/.well-known/openid-configuration", context=context, timeout=3) as response:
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
    return pin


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


def confirm_keycloak_logout(page, destination):
    expect(page).to_have_url(re.compile(re.escape(ISSUER) + "/protocol/openid-connect/logout"))
    page.locator("#kc-logout").click()
    expect(page).to_have_url(destination)


def verify_new_email(browser, origin, mailbox, address):
    page = browser.new_page()
    page.goto(origin + "/start")
    page.get_by_label("Work email").fill(address)
    page.get_by_role("button", name="Next", exact=True).click()
    expect(page.get_by_role("heading", name="Check your work email")).to_be_visible()
    [message] = captures(mailbox, address)
    return page, mail_link(mailbox, message, VERIFY_LINK)


def open_verified_choices(page, origin, link):
    page.goto(link)
    page.get_by_role("button", name=VERIFY_EMAIL).click()
    expect(page).to_have_url(origin + "/start?verified=1")
    expect(page.get_by_role("link", name="Create a practice")).to_be_visible()
    expect(page.get_by_text("Request to join a practice", exact=True)).to_be_visible()


def create_practice(page, name, office):
    page.get_by_role("link", name="Create a practice").click()
    expect(page.get_by_role("heading", name="New Practice")).to_be_visible()
    expect(page.get_by_label(OFFICE_NAME)).to_have_value("")
    expect(page.locator('#setup-progress [aria-current="step"]')).to_contain_text("Practice details")
    page.get_by_label(OFFICE_NAME).fill(office)
    page.get_by_label("Office address").fill("1 Synthetic Avenue")
    page.get_by_label(LEGAL_ENTITY).fill(name)
    page.get_by_label("Practice type").select_option("Group")
    page.get_by_role("button", name="Review practice").click()
    expect(page.locator('#review-progress [aria-current="step"]')).to_contain_text("Review & create")
    with page.expect_response(lambda response: response.url.endswith(".save_setup")) as saved:
        page.get_by_role("button", name="Create practice").click()
    response = saved.value
    assert response.ok, response.text()
    practice = response.json()["message"]["practice"]
    expect(page).to_have_url(re.compile(r"/\?practice=" + re.escape(practice) + "$"))
    expect(page.get_by_role("heading", name=name)).to_be_visible()
    return practice, response.request.post_data_json


def verify_exact_join(browser, origin, password, mailbox, owner, practice, contact):
    sender = GMAIL_REQUESTER
    page, link = verify_new_email(browser, origin, mailbox, sender)
    open_verified_choices(page, origin, link)
    expect(page.get_by_text("Your email domain is associated", exact=False)).to_have_count(0)

    # Keep the browser-to-backend CAPTCHA flow deterministic in disposable QA.
    widget = """
        window.turnstile = {
          ready: callback => callback(),
          render: (target, options) => {
            const control = document.createElement('input');
            control.type = 'checkbox';
            control.setAttribute('aria-label', 'Complete CAPTCHA');
            target.append(control);
            control.onchange = () => {
              window.lastCaptchaToken = 'qa-' + crypto.randomUUID();
              options.callback(window.lastCaptchaToken);
            };
            return control;
          },
          reset: control => { control.checked = false; },
        };
    """
    page.route("https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit", lambda route: route.fulfill(
        body=widget, content_type="application/javascript",
    ))
    page.get_by_text("Request to join a practice", exact=True).click()
    captcha = page.get_by_role("checkbox", name="Complete CAPTCHA")
    expect(captcha).to_be_visible()
    email = page.get_by_label("Practice contact email")
    button = page.get_by_role("button", name="Send join request")
    banner = page.get_by_role("status")

    def submit(address):
        email.fill(address)
        captcha.check()
        button.click()
        expect(banner).to_have_text("If this address can receive practice requests, we'll email your request.")
        return page.evaluate("window.lastCaptchaToken")

    email.fill(contact)
    button.click()
    expect(banner).to_have_text("Complete the CAPTCHA before sending.")
    for token in (None, "invalid", "qa-wrong-host", "qa-wrong-action"):
        attempt = post(page, origin, "request_practice_join", {"contact_email": contact, "captcha_token": token})
        assert attempt.ok and attempt.json()["message"] == {"accepted": False}

    subject = "Request to join your openPractice QA practice"
    def sent_requests():
        bench("frappe.email.queue.flush")
        return [item for item in mailbox.get("/api/v1/messages").json()["messages"] or []
                if item["Subject"] == subject]

    assert sent_requests() == []
    same_domain = "unregistered@" + contact.split("@", 1)[1]
    no_practice = "registered-no-practice@example.invalid"
    disabled = "disabled-practice@example.invalid"
    for email_address, enabled in [(no_practice, 1), (disabled, 0)]:
        bench("frappe.client.insert", {
            "doctype": "User", "email": email_address, "enabled": enabled, "first_name": "Synthetic contact",
            "user_type": "Website User", "send_welcome_email": 0,
        })
    bench("frappe.client.insert", {
        "doctype": "OpenPractice Practice Setup", "practice_admin": disabled, "office_name": "Quarantined site",
        "office_address": "1 Synthetic Street", "legal_entity_name": "Disabled Contact Practice",
        "practice_type": "Group", "request_id": token_hex(16),
    })
    for wrong in [same_domain, no_practice, disabled]:
        submit(wrong)
    assert sent_requests() == []

    redeemed = submit(contact.upper())
    replay = post(page, origin, "request_practice_join", {"contact_email": contact, "captcha_token": redeemed})
    assert replay.ok and replay.json()["message"] == {"accepted": False}
    [delivery] = sent_requests()
    assert [item["Address"] for item in delivery["To"]] == [contact]
    body = mailbox.get("/api/v1/message/" + delivery["ID"]).json()
    assert sender in (body["HTML"] or body["Text"])
    assert page.request.get(origin + "/?practice=" + practice).status == 403
    assert page.request.get(origin + SETUP_API, params={"practice": practice}).status == 403

    owner.goto(origin + "/my-practices")
    card = owner.locator(f'[data-practice="{practice}"]')
    card.get_by_label("Provider work email").fill(sender)
    card.get_by_role("button", name="Invite provider").click()
    expect(owner.get_by_role("status")).to_contain_text("Provider invitation queued")
    [invite] = [item for item in captures(mailbox, sender) if item["Subject"] == "Join a practice in openPractice QA"]
    member = browser.new_page()
    member.goto(mail_link(mailbox, invite, JOIN_LINK))
    member.get_by_role("button", name="Accept practice invitation").click()
    authenticate(member, sender, password)
    expect(member).to_have_url(re.compile(r"/my-practices\?practice=" + re.escape(practice) + "$"), timeout=20_000)
    expect(member.locator(f'[data-practice="{practice}"]')).to_contain_text("Provider")
    print("PASS: Verified Gmail requester completed CAPTCHA. Exactly one email reached the exact eligible contact; bad CAPTCHA, replay, and three ineligible recipients sent nothing.")


def verify_domain_signup(browser, origin, password, mailbox):
    config("open_practice_domain_signup", "1", parse=True)
    config("open_practice_turnstile_sitekey", "qa-test-sitekey")
    config("open_practice_turnstile_secret", "qa-turnstile-secret")
    config("open_practice_turnstile_fixture", "1", parse=True)
    # Exercise the upgrade from the original unique-owner schema on this disposable DB.
    bench("frappe.db.sql_ddl", "ALTER TABLE `tabOpenPractice Practice Setup` DROP INDEX IF EXISTS `practice_admin`")
    bench("frappe.db.sql_ddl", "ALTER TABLE `tabOpenPractice Practice Setup` "
                              "ADD UNIQUE INDEX `practice_admin` (`practice_admin`)")
    bench("open_practice.patches.allow_multiple_owned_practices.execute")
    address = "new-owner@" + FIRST_PRACTICE_DOMAIN
    recipient, link = verify_new_email(browser, origin, mailbox, address)
    late, late_link = verify_new_email(browser, origin, mailbox, LATE_PROSPECT)
    assert recipient.request.get(origin + SETUP_API).status in (401, 403)

    open_verified_choices(recipient, origin, link)
    assert recipient.request.get(origin + SIGNUP_REVIEW).status == 403
    assert recipient.request.get(origin + "/api/resource/OpenPractice%20Claim%20Batch").status == 403
    first, _ = create_practice(recipient, "Synthetic First LLC", REVIEWED_OFFICE)
    first_record = recipient.request.get(origin + SETUP_API, params={"practice": first}).json()["message"]
    second, submission = create_practice(recipient, "Synthetic Separate LLC", "Synthetic Second Office")
    assert second != first
    retry = recipient.request.post(origin + SAVE_SETUP_API, data=submission, headers={
        "X-Frappe-CSRF-Token": recipient.locator('meta[name="practicelab-csrf"]').get_attribute("content"),
    })
    assert retry.ok and retry.json()["message"]["practice"] == second
    recipient.get_by_text("Switch practice", exact=True).click()
    recipient.get_by_role("link", name="Synthetic First LLC").click()
    recipient.get_by_role("link", name=PRACTICE_SETUP).click()
    expect(recipient.get_by_label(OFFICE_NAME)).to_have_value(REVIEWED_OFFICE)
    assert recipient.request.get(origin + SETUP_API, params={"practice": first}).json()["message"] == first_record
    print("PASS: The verified owner created a second practice, retried without duplication, and switched back to the unchanged first practice.")

    replay = browser.new_page()
    replay.goto(link)
    replay.get_by_role("button", name=VERIFY_EMAIL).click()
    expect(replay.get_by_role("status")).to_contain_text("This link is no longer valid")
    # A setup-only owner can still return to their practices via a fresh verification link.
    bench("frappe.client.set_value", "OpenPractice Signup Request", sha256(address.encode()).hexdigest(),
          "sent_at", "2020-01-01 00:00:00")
    returning = browser.new_page()
    returning.goto(origin + "/start")
    returning.get_by_label("Work email").fill(address)
    returning.get_by_role("button", name="Next", exact=True).click()
    expect(returning.get_by_role("heading", name="Check your work email")).to_be_visible()
    messages = [message for message in captures(mailbox, address) if message["Subject"] == "Verify your openPractice QA email"]
    [fresh_link] = [candidate for message in messages if (candidate := mail_link(mailbox, message, VERIFY_LINK)) != link]
    returning.goto(fresh_link)
    returning.get_by_role("button", name=VERIFY_EMAIL).click()
    expect(returning).to_have_url(origin + "/")
    expect(returning.get_by_text("Switch practice", exact=True)).to_be_visible()

    open_verified_choices(late, origin, late_link)
    expect(late.get_by_text("Your email domain is associated", exact=False)).to_be_visible()
    coworker, _ = create_practice(late, "Synthetic Coworker LLC", "Synthetic Coworker Office")
    assert coworker not in (first, second)
    assert late.request.get(origin + SETUP_API, params={"practice": first}).status == 403
    verify_exact_join(browser, origin, password, mailbox, recipient, first, address)

    existing = browser.new_page()
    start(existing, origin, FRESH, password)
    expect(existing).to_have_url(origin + "/", timeout=20_000)
    expect(existing.locator(HERO).get_by_text(EXISTING_OFFICE, exact=True)).to_be_visible()
    expect(existing.get_by_role("link", name="Create a practice")).to_be_visible()

    existing.goto(origin + "/my-practices")
    practice_id = existing.locator("[data-practice]").filter(has_text=PRACTICE).get_attribute("data-practice")
    registration = {"practice": practice_id, "verified_domain": FRESH.split("@", 1)[1]}
    assert post(existing, origin, "associate_signup_domain", registration).status == 403
    operator = browser.new_page()
    assert operator.request.post(origin + "/api/method/login", data={"usr": "Administrator", "pwd": password}).ok
    operator.goto(origin + SIGNUP_REVIEW)
    assert post(operator, origin, "associate_signup_domain", registration).ok
    verify_shared_domain_signup(browser, origin, password, mailbox, existing, operator, registration)
    config("open_practice_domain_signup", "0", parse=True)
    print("PASS: A registered domain offered creation and join after verification, and a stale verification link was denied.")


def verify_shared_domain_signup(browser, origin, password, mailbox, owner, operator, registration):
    practice_id = registration["practice"]
    for domain in SHARED_DOMAINS:
        owner_api = "/api/resource/OpenPractice%20Practice%20Setup"
        assert post(operator, origin, "associate_signup_domain", {
            "practice": practice_id, "verified_domain": domain,
        }).status == 417

        # A pre-existing association from the old implementation is inert.
        bench("frappe.db.set_value", "OpenPractice Practice Setup", practice_id, "signup_domain", domain)
        address = f"synthetic-qa-create@{domain}"
        signup = browser.new_page()
        signup.goto(origin + "/start")
        signup.get_by_label("Work email").fill(address)
        signup.get_by_role("button", name="Next", exact=True).click()
        expect(signup.get_by_role("heading", name="Check your work email")).to_be_visible()
        [verification] = captures(mailbox, address)
        signup.goto(mail_link(mailbox, verification, VERIFY_LINK))
        signup.get_by_role("button", name=VERIFY_EMAIL).click()
        expect(signup).to_have_url(origin + "/start?verified=1")
        expect(signup.get_by_text("Your email domain is associated", exact=False)).to_have_count(0)
        create_practice(signup, f"Synthetic {domain} LLC", f"Synthetic {domain} Office")
        saved = operator.request.get(origin + owner_api, params={
            "filters": json.dumps([["practice_admin", "=", address]]),
            "fields": json.dumps(["signup_domain"]),
        })
        assert saved.ok and len(saved.json()["data"]) == 1
        assert not saved.json()["data"][0]["signup_domain"]

        invitee = f"synthetic-qa-invite@{domain}"
        owner.goto(origin + "/my-practices")
        card = owner.locator("[data-practice]").filter(has_text=PRACTICE)
        card.get_by_label("Provider work email").fill(invitee)
        card.get_by_role("button", name="Invite provider").click()
        expect(owner.get_by_role("status")).to_contain_text("Provider invitation queued")
        [notice] = captures(mailbox, invitee)
        invitation = mail_link(mailbox, notice, JOIN_LINK)
        wrong_mailbox = browser.new_page()
        wrong_mailbox.goto(invitation)
        wrong_mailbox.get_by_role("button", name="Accept practice invitation").click()
        authenticate(wrong_mailbox, f"synthetic-qa-other@{domain}", password)
        expect(wrong_mailbox.get_by_role("alert")).to_contain_text("This invitation is unavailable")
        member = browser.new_page()
        member.goto(invitation)
        member.get_by_role("button", name="Accept practice invitation").click()
        authenticate(member, invitee, password)
        expect(member).to_have_url(
            re.compile(r"/my-practices\?practice=" + re.escape(practice_id) + "$"), timeout=20_000,
        )
        expect(member.locator("[data-practice]").filter(has_text=PRACTICE)).to_contain_text("Provider")

    bench("frappe.db.set_value", "OpenPractice Practice Setup", practice_id,
          "signup_domain", registration["verified_domain"])
    print("PASS: Gmail and Outlook created practices without a domain and joined by exact-email invitation.")


def verify_concurrent_domain_claim(browser, origin, password, mailbox):
    config("open_practice_domain_signup", "1", parse=True)
    domain = "concurrent-practice.example.invalid"
    contenders = []
    for address in (f"first@{domain}", f"second@{domain}"):
        page = browser.new_page()
        page.goto(origin + "/start")
        page.get_by_label("Work email").fill(address)
        page.get_by_role("button", name="Next", exact=True).click()
        expect(page.get_by_role("heading", name="Check your work email")).to_be_visible()
        [message] = captures(mailbox, address)
        page.goto(mail_link(mailbox, message, VERIFY_LINK))
        page.get_by_role("button", name=VERIFY_EMAIL).click()
        expect(page).to_have_url(origin + "/start?verified=1", timeout=20_000)
        assert page.request.get(origin + SETUP_API).json()["message"] == {}

        details = {
            "office_name": f"Synthetic {address.split('@')[0]} Office",
            "office_address": "1 Synthetic Avenue",
            "legal_entity_name": f"Synthetic {address.split('@')[0]} Practice LLC",
            "practice_type": "Group",
        }
        csrf = page.locator('meta[name="practicelab-csrf"]').get_attribute("content")
        cookie = "; ".join(f"{item['name']}={item['value']}" for item in page.context.cookies([origin]))
        request = Request(origin + SAVE_SETUP_API, data=json.dumps(details).encode(), headers={
            "Content-Type": "application/json", "X-Frappe-CSRF-Token": csrf, "Cookie": cookie,
        })
        contenders.append((address, page, details, request))

    # The independent HTTP clients start the first save with both sessions already verified.
    ready = Barrier(2, timeout=10)

    def save_first(request):
        ready.wait()
        try:
            with urlopen(request, timeout=25) as result:
                return result.status
        except HTTPError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as clients:
        statuses = list(clients.map(save_first, [contender[3] for contender in contenders]))
    assert statuses == [200, 200], statuses
    operator = browser.new_page()
    assert operator.request.post(origin + "/api/method/login", data={"usr": "Administrator", "pwd": password}).ok
    records = operator.request.get(
        origin + "/api/resource/OpenPractice%20Practice%20Setup",
        params={
            "filters": json.dumps([["signup_domain", "=", domain]]),
            "fields": json.dumps(["name", "practice_admin", "legal_entity_name"]),
        },
    )
    assert records.ok
    [record] = records.json()["data"]
    winner, winner_page, winning_details, _ = next(item for item in contenders if item[0] == record["practice_admin"])
    loser, loser_page, losing_details, _ = next(item for item in contenders if item[0] != winner)
    assert record["legal_entity_name"] == winning_details["legal_entity_name"]
    assert loser_page.request.get(origin + SETUP_API).json()["message"]["legal_entity_name"] == losing_details["legal_entity_name"]
    assert loser_page.request.get(origin + "/?practice=" + record["name"]).status == 403
    access = operator.request.get(
        origin + "/api/resource/OpenPractice%20Practice%20Access",
        params={"filters": json.dumps([["email", "=", loser]])},
    )
    assert access.ok and access.json()["data"] == []

    retry = winner_page.request.post(origin + SAVE_SETUP_API, data=winning_details, headers={
        "X-Frappe-CSRF-Token": winner_page.locator('meta[name="practicelab-csrf"]').get_attribute("content"),
    })
    assert retry.ok and retry.json()["message"]["legal_entity_name"] == record["legal_entity_name"]
    assert operator.request.get(
        origin + "/api/resource/OpenPractice%20Practice%20Setup",
        params={"filters": json.dumps([["signup_domain", "=", domain]])},
    ).json()["data"] == [{"name": record["name"]}]
    config("open_practice_domain_signup", "0", parse=True)
    print("PASS: Concurrent verified prospects each created their own practice with only one domain association.")


def verify(playwright, origin, password, pin):
    browser = playwright.chromium.launch(args=[f"--ignore-certificate-errors-spki-list={pin}"])
    existing = browser.new_page()
    start(existing, origin, FRESH, password)
    expect(existing).to_have_url(origin + "/", timeout=20_000)
    expect(existing.get_by_role("navigation", name="Practice workspace")).to_be_visible()
    expect(existing.get_by_role("heading", name=MY_PRACTICE, exact=True)).to_be_visible()
    expect(existing.get_by_role("heading", name="Practice overview")).to_be_visible()
    expect(existing.get_by_role("heading", name="Today's sessions")).to_be_visible()
    expect(existing.locator(".dashboard-metrics").get_by_text("Unavailable", exact=True)).to_have_count(3)
    expect(existing.locator(HERO).get_by_text(EXISTING_OFFICE, exact=True)).to_be_visible()
    existing.get_by_role("link", name=PRACTICE_SETUP).click()
    expect(existing.get_by_label(LEGAL_ENTITY)).to_have_value("Synthetic Signup LLC")

    provider = browser.new_page()
    provider.goto(origin + "/my-practices")
    expect(provider).to_have_url(origin + "/start")
    provider.get_by_label("Work email").fill(PROVIDER)
    provider.get_by_role("link", name="Sign in with an existing password").click()
    expect(provider.locator("#login_email")).to_have_value(PROVIDER)
    provider.locator("#login_password").fill(password)
    provider.locator(".btn-login").click()
    expect(provider).to_have_url(origin + "/my-practices", timeout=15_000)
    expect(provider.locator("[data-practice]").filter(has_text=PRACTICE)).to_contain_text("Provider")
    assert provider.request.get(origin + NEW_PRACTICE).status == 403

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
    assert applicant.request.get(origin + SETUP_API).status == 403
    applicant.get_by_role("button", name="Request access").click()
    expect(applicant.get_by_role("status")).to_have_text("Access requested. A QA operator will review your request.")
    assert applicant.request.get(origin + "/api/resource/OpenPractice%20Signup%20Request").status in (401, 403)

    operator = browser.new_page()
    assert operator.request.post(origin + "/api/method/login", data={"usr": "Administrator", "pwd": password}).ok
    operator.goto(origin + SIGNUP_REVIEW)
    expect(operator.locator("form.issue-invite").filter(has_text=FRESH)).to_have_count(0)
    request = operator.locator("form.issue-invite").filter(has_text=APPLICANT)
    request.get_by_role("button", name="Send practice invite").click()
    expect(operator.get_by_role("status")).to_have_text("Practice invitation queued.")
    mailbox = playwright.request.new_context(base_url="http://127.0.0.1:8025")
    [message] = captures(mailbox, APPLICANT)
    link = mail_link(mailbox, message, INVITE)

    outsider = browser.new_page()
    outsider.goto(link)
    outsider.get_by_role("button", name="Accept invitation").click()
    authenticate(outsider, OUTSIDER, password)
    expect(outsider.get_by_role("alert")).to_contain_text("This invitation is unavailable")
    assert outsider.request.get(origin + SETUP_API).status == 403

    new_admin = browser.new_page()
    new_admin.goto(link)
    new_admin.get_by_role("button", name="Accept invitation").click()
    authenticate(new_admin, APPLICANT, password)
    expect(new_admin).to_have_url(origin + NEW_PRACTICE, timeout=20_000)
    expect(new_admin.get_by_role("heading", name="New Practice")).to_be_visible()
    expect(new_admin.get_by_label(OFFICE_NAME)).to_have_value("")
    expect(new_admin.get_by_role("option", name="Link existing Company")).to_have_count(0)
    assert new_admin.request.get(origin + SIGNUP_REVIEW).status == 403
    assert new_admin.request.get(origin + "/api/resource/OpenPractice%20Claim%20Batch").status == 403

    other_practice = "Synthetic Keycloak Provider Invitation LLC"
    new_admin.get_by_label(OFFICE_NAME).fill("Synthetic Keycloak Office")
    new_admin.get_by_label("Office address").fill("1 Synthetic Avenue")
    new_admin.get_by_label(LEGAL_ENTITY).fill(other_practice)
    new_admin.get_by_label("Practice type").select_option("Single practitioner")
    new_admin.get_by_role("button", name="Save practice").click()
    expect(new_admin.get_by_role("status")).to_have_text("Practice saved")
    new_admin.get_by_role("link", name="My Practices").click()
    practice = new_admin.locator("[data-practice]").filter(has_text=other_practice)
    practice_id = practice.get_attribute("data-practice")
    assert practice_id
    new_admin.get_by_label("Provider work email").fill(FRESH)
    new_admin.get_by_role("button", name="Invite provider").click()
    expect(new_admin.get_by_role("status")).to_have_text("Provider invitation queued.")
    [provider_message] = [
        message for message in captures(mailbox, FRESH)
        if message["Subject"] == "Join a practice in openPractice QA"
    ]
    linked_provider = browser.new_page()
    linked_provider.goto(mail_link(mailbox, provider_message, JOIN_LINK))
    linked_provider.get_by_role("button", name="Accept practice invitation").click()
    authenticate(linked_provider, FRESH, password)
    expect(linked_provider).to_have_url(
        re.compile(r"/my-practices\?practice=" + re.escape(practice_id) + "$"), timeout=15_000,
    )
    provider_membership = linked_provider.locator("[data-practice]").filter(has_text=other_practice)
    expect(provider_membership).to_contain_text("Provider")

    for email in (NEW_PROVIDER, PROVIDER):
        invite_owner, invite_practice, invite_practice_id = new_admin, other_practice, practice_id
        if email == PROVIDER:
            config("open_practice_staff_sso_only", "1", parse=True)
            recovery = browser.new_page()
            assert recovery.request.post(origin + "/api/method/login", data={"usr": "Administrator", "pwd": password}).ok
            staff = browser.new_page()
            staff.goto(origin + "/start")
            expect(staff.get_by_role("link", name="Sign in with an existing password")).to_have_count(0)
            assert staff.request.post(
                origin + "/api/method/login", data={"usr": PROVIDER, "pwd": password},
            ).status == 401, "An unlinked staff account must also use Keycloak"
            # Reissue for the practice this provider already belongs to.
            invite_owner, invite_practice = existing, PRACTICE
            invite_owner.goto(origin + "/my-practices")
            invite_practice_id = invite_owner.locator("[data-practice]").filter(
                has_text=invite_practice,
            ).get_attribute("data-practice")
        assert invite_practice_id
        seen = {item["ID"] for item in captures(mailbox, email)}
        invite_card = invite_owner.locator("[data-practice]").filter(has_text=invite_practice)
        invite_card.get_by_label("Provider work email").fill(email)
        invite_card.get_by_role("button", name="Invite provider").click()
        expect(invite_owner.get_by_role("status")).to_have_text("Provider invitation queued.")
        [instruction] = [item for item in captures(mailbox, email) if item["ID"] not in seen]
        invitation = mail_link(mailbox, instruction, JOIN_LINK)
        membership = browser.new_page()
        if email == NEW_PROVIDER:
            membership.goto(invitation)
            membership.get_by_role("button", name="Accept practice invitation").click()
            authenticate(membership, OUTSIDER, password)
            expect(membership.get_by_role("alert")).to_contain_text("This invitation is unavailable")
            membership.close()
            membership = browser.new_page()
        membership.goto(invitation)
        membership.get_by_role("button", name="Accept practice invitation").click()
        authenticate(membership, email, password)
        expect(membership).to_have_url(
            re.compile(r"/my-practices\?practice=" + re.escape(invite_practice_id) + "$"), timeout=20_000,
        )
        expect(membership.locator("[data-practice]").filter(has_text=invite_practice)).to_contain_text("Provider")
        returning_provider = browser.new_page()
        start(returning_provider, origin, email, password)
        expect(returning_provider).to_have_url(origin + "/my-practices", timeout=20_000)
        expect(returning_provider.locator("[data-practice]").filter(has_text=invite_practice)).to_contain_text("Provider")
        replay = browser.new_page()
        replay.goto(invitation)
        replay.get_by_role("button", name="Accept practice invitation").click()
        expect(replay.get_by_role("status")).to_contain_text("expired or has already been accepted")

    existing.goto(origin + "/")
    expect(existing.get_by_role("link", name=PRACTICE_SETUP)).to_be_visible()
    expect(existing.get_by_role("heading", name=PRACTICE, exact=True)).to_be_visible()
    existing.get_by_text("Switch practice", exact=True).click()
    existing.locator(".dashboard-picker").get_by_role("link", name=re.compile(re.escape(other_practice))).click()
    expect(existing.get_by_role("heading", name=other_practice, exact=True)).to_be_visible()
    expect(existing.get_by_role("link", name="Open practice")).to_be_visible()
    expect(existing.get_by_role("link", name=PRACTICE_SETUP)).to_have_count(0)
    assert existing.request.get(origin + "/?practice=unrelated-practice").status == 403
    existing.goto(origin + "/")
    existing.locator(".account-menu summary").click()
    expect(existing.locator(".account-identity")).to_contain_text(FRESH)
    existing.get_by_role("button", name="Switch account").click()
    confirm_keycloak_logout(existing, origin + "/start?sign-in=1#work-email")
    email = existing.get_by_label("Work email")
    expect(email).to_be_focused()
    expect(email).to_have_value("")
    email.fill(APPLICANT)
    existing.get_by_role("button", name="Next").click()
    authenticate(existing, APPLICANT, password)
    expect(existing).to_have_url(origin + "/")
    existing.locator(".account-menu summary").click()
    expect(existing.locator(".account-identity")).to_contain_text(APPLICANT)
    existing.get_by_role("button", name="Sign out").click()
    confirm_keycloak_logout(existing, origin + "/")
    expect(existing.get_by_role("link", name="Start now", exact=True)).to_be_visible()

    verify_domain_signup(browser, origin, password, mailbox)
    verify_concurrent_domain_claim(browser, origin, password, mailbox)

    toggle_signup("0")
    returning = browser.new_page()
    start(returning, origin, FRESH, password)
    expect(returning).to_have_url(origin + "/", timeout=20_000)
    expect(returning.locator(HERO).get_by_text(EXISTING_OFFICE, exact=True)).to_be_visible()

    closed = browser.new_page()
    start(closed, origin, OUTSIDER, password)
    expect(closed.get_by_role("alert")).to_have_text("New access requests are currently paused.")
    expect(closed.get_by_role("button", name="Request access")).to_have_count(0)

    password_only = browser.new_page()
    response = password_only.request.post(origin + "/api/method/login", data={"usr": FRESH, "pwd": password})
    assert response.status == 401, "A linked administrator must use Keycloak"
    config("open_practice_staff_sso_only", "0", parse=True)
    browser.close()
    print("PASS: Keycloak preserved existing setup, routed an access request, and accepted only the matching invitation.")


if __name__ == "__main__":
    url = os.environ["PRACTICELAB_URL"].rstrip("/")
    secret = os.environ["PRACTICELAB_SMOKE_PASSWORD"]
    test_pin = start_keycloak(url, secret)
    with sync_playwright() as browser_runtime:
        verify(browser_runtime, url, secret, test_pin)
    config("open_practice_keycloak", "0", parse=True)
    toggle_signup("0")
