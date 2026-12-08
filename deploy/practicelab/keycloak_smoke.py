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
    for email in (FRESH, APPLICANT, OUTSIDER, PROVIDER, NEW_PROVIDER, LATE_PROSPECT,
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


def verify_domain_signup(browser, origin, password, mailbox):
    config("open_practice_domain_signup", "1", parse=True)
    address = f"new-practice@{FIRST_PRACTICE_DOMAIN}"
    setup = SETUP_API

    prospect = browser.new_page()
    prospect.goto(origin + "/")
    expect(prospect.get_by_role("heading", name="Welcome to openPractice")).to_be_visible()
    prospect.get_by_role("link", name="Start now").click()
    expect(prospect.locator("#request-signup")).to_have_attribute("data-domain-signup", "1")
    prospect.get_by_label("Work email").fill(address)
    prospect.get_by_role("button", name="Next", exact=True).click()
    expect(prospect.get_by_role("heading", name="Check your work email")).to_be_visible()
    expect(prospect).to_have_url(origin + "/start")
    expect(prospect.locator('#domain-signup-message [aria-current="step"]')).to_contain_text("Verify email")
    assert prospect.request.get(origin + setup).status in (401, 403)

    [message] = captures(mailbox, address)
    link = mail_link(mailbox, message, VERIFY_LINK)
    # A fresh browser simulates opening the email on a different device.
    recipient = browser.new_page()
    recipient.goto(link)
    expect(recipient.get_by_role("button", name=VERIFY_EMAIL)).to_be_visible()
    assert recipient.request.get(origin + setup).status in (401, 403)
    recipient.get_by_role("button", name=VERIFY_EMAIL).click()
    expect(recipient).to_have_url(origin + NEW_PRACTICE, timeout=20_000)
    expect(recipient.get_by_role("heading", name="New Practice")).to_be_visible()
    expect(recipient.get_by_label(OFFICE_NAME)).to_have_value("")
    expect(recipient.locator('#setup-progress [aria-current="step"]')).to_contain_text("Practice details")
    recipient.goto(origin + "/")
    expect(recipient.get_by_role("heading", name="Set up your practice")).to_be_visible()
    expect(recipient.get_by_role("heading", name=MY_PRACTICE, exact=True)).to_have_count(0)
    recipient.get_by_role("link", name="Start setup").click()
    assert recipient.request.get(origin + SIGNUP_REVIEW).status == 403
    assert recipient.request.get(origin + "/api/resource/OpenPractice%20Claim%20Batch").status == 403

    replay = browser.new_page()
    replay.goto(link)
    replay.get_by_role("button", name=VERIFY_EMAIL).click()
    expect(replay.get_by_role("status")).to_contain_text("This link is no longer valid")
    assert replay.request.get(origin + setup).status in (401, 403)

    unconfirmed = browser.new_page()
    unconfirmed.goto(origin + "/start")
    unconfirmed.get_by_label("Work email").fill(LATE_PROSPECT)
    unconfirmed.get_by_role("button", name="Next", exact=True).click()
    expect(unconfirmed.get_by_role("heading", name="Check your work email")).to_be_visible()
    [unconfirmed_message] = captures(mailbox, LATE_PROSPECT)
    unconfirmed_link = mail_link(mailbox, unconfirmed_message, VERIFY_LINK)
    unconfirmed.close()

    recipient.get_by_label(OFFICE_NAME).fill("Synthetic Domain First Office")
    recipient.get_by_label("Office address").fill("1 Synthetic Avenue")
    recipient.get_by_label(LEGAL_ENTITY).fill("Synthetic Domain First LLC")
    recipient.get_by_label("Practice type").select_option("Group")
    recipient.get_by_role("button", name="Review practice").click()
    expect(recipient.locator('#review-progress [aria-current="step"]')).to_contain_text("Review & create")
    assert not recipient.request.get(origin + setup).json()["message"]
    recipient.get_by_role("button", name="Edit details").click()
    recipient.get_by_label(OFFICE_NAME).fill(REVIEWED_OFFICE)
    recipient.get_by_role("button", name="Review practice").click()
    expect(recipient.locator('[data-review-field="office_name"]')).to_have_text(REVIEWED_OFFICE)
    recipient.get_by_role("button", name="Create practice").click()
    expect(recipient).to_have_url(origin + "/")
    expect(recipient.get_by_role("heading", name=MY_PRACTICE, exact=True)).to_be_visible()
    expect(recipient.get_by_role("heading", name="Synthetic Domain First LLC")).to_be_visible()
    expect(recipient.locator(HERO).get_by_text(REVIEWED_OFFICE, exact=True)).to_be_visible()
    expect(recipient.get_by_text("Not connected", exact=True)).to_be_visible()
    expect(recipient.get_by_role("link", name="Start setup")).to_have_count(0)
    expect(recipient.get_by_role("heading", name=PRACTICE, exact=True)).to_have_count(0)

    late = browser.new_page()
    late.goto(unconfirmed_link)
    # The mailbox link cannot be used as the access request itself.
    assert post(late, origin, "request_practice_join", link_credentials(unconfirmed_link)).json()["message"] == {
        "requested": False,
    }
    with late.expect_response(lambda response: response.url.endswith(".verify_domain_signup")) as verified:
        late.get_by_role("button", name=VERIFY_EMAIL).click()
    action = {"request_id": link_credentials(unconfirmed_link)["request_id"],
              "token": verified.value.json()["message"]["join_token"]}
    expect(late.get_by_role("heading", name="Join a practice")).to_be_visible()
    assert late.request.get(origin + setup).status in (401, 403)
    assert post(late, origin, "verify_domain_signup", link_credentials(unconfirmed_link)).json()["message"] == {
        "verified": False,
    }
    late.get_by_role("button", name="Request access").click()
    expect(late.get_by_role("status")).to_contain_text("Request sent")
    assert post(late, origin, "request_practice_join", action).json()["message"] == {"requested": False}
    [notice] = [item for item in captures(mailbox, address)
                if item["Subject"] == "Request to join your openPractice QA practice"]
    message_body = mailbox.get("/api/v1/message/" + notice["ID"]).json()
    assert LATE_PROSPECT in (message_body["HTML"] or message_body["Text"])
    assert late.request.get(origin + setup).status in (401, 403)
    assert [item["ID"] for item in captures(mailbox, LATE_PROSPECT)] == [unconfirmed_message["ID"]]

    returning_link_user = browser.new_page()
    config("open_practice_staff_sso_only", "1", parse=True)
    # Move the last issue back two minutes to exercise the existing resend limit.
    bench("frappe.client.set_value", "OpenPractice Signup Request", sha256(address.encode()).hexdigest(), "sent_at", "2020-01-01 00:00:00")
    returning_link_user.goto(origin + "/start")
    returning_link_user.get_by_label("Work email").fill(address)
    returning_link_user.get_by_role("button", name="Next", exact=True).click()
    expect(returning_link_user.get_by_role("heading", name="Check your work email")).to_be_visible()
    [new_message] = [item for item in captures(mailbox, address)
                     if item["ID"] != message["ID"] and item["Subject"] == message["Subject"]]
    returning_link_user.goto(mail_link(mailbox, new_message, VERIFY_LINK))
    returning_link_user.get_by_role("button", name=VERIFY_EMAIL).click()
    expect(returning_link_user).to_have_url(origin + "/", timeout=20_000)
    expect(returning_link_user.locator(HERO).get_by_text(REVIEWED_OFFICE, exact=True)).to_be_visible()

    existing = browser.new_page()
    start(existing, origin, FRESH, password)
    expect(existing).to_have_url(origin + "/", timeout=20_000)
    expect(existing.get_by_role("heading", name=MY_PRACTICE, exact=True)).to_be_visible()
    expect(existing.locator(HERO).get_by_text(EXISTING_OFFICE, exact=True)).to_be_visible()

    existing.goto(origin + "/my-practices")
    practice_id = existing.locator("[data-practice]").filter(has_text=PRACTICE).get_attribute("data-practice")
    registration = {"practice": practice_id, "verified_domain": FRESH.split("@", 1)[1]}
    assert post(existing, origin, "associate_signup_domain", registration).status == 403
    operator = browser.new_page()
    assert operator.request.post(origin + "/api/method/login", data={"usr": "Administrator", "pwd": password}).ok
    operator.goto(origin + SIGNUP_REVIEW)
    user_path = "/api/resource/User/" + quote(LATE_PROSPECT, safe="")
    assert operator.request.get(origin + user_path).status == 404
    access = operator.request.get(
        origin + "/api/resource/OpenPractice%20Practice%20Access",
        params={"filters": json.dumps([["email", "=", LATE_PROSPECT]])},
    )
    assert access.ok and access.json()["data"] == []
    assert post(operator, origin, "associate_signup_domain", registration).ok
    known_domain = browser.new_page()
    known_domain.goto(origin + "/start")
    coworker = "second-administrator@" + registration["verified_domain"]
    known_domain.get_by_label("Work email").fill(coworker)
    known_domain.get_by_role("button", name="Next", exact=True).click()
    expect(known_domain.get_by_role("heading", name="Check your work email")).to_be_visible()
    expect(known_domain).to_have_url(origin + "/start")
    expect(known_domain.get_by_role("heading", name="Join a practice")).to_have_count(0)
    [mail] = captures(mailbox, coworker)
    known_domain.goto(mail_link(mailbox, mail, VERIFY_LINK))
    known_domain.get_by_role("button", name=VERIFY_EMAIL).click()
    expect(known_domain.get_by_role("heading", name="Join a practice")).to_be_visible()
    assert known_domain.request.get(origin + setup).status in (401, 403)

    verify_shared_domain_signup(browser, origin, password, mailbox, existing, operator, registration)
    config("open_practice_staff_sso_only", "0", parse=True)
    config("open_practice_domain_signup", "0", parse=True)
    print("PASS: Domain-first signup verified the prospect by email, kept existing sign-in, and rejected replay.")
    print("PASS: A newly registered domain required verified email and routed an explicit request to its owner.")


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
        expect(signup).to_have_url(origin + NEW_PRACTICE)
        signup.get_by_label(OFFICE_NAME).fill(f"Synthetic {domain} Office")
        signup.get_by_label("Office address").fill("1 Synthetic Avenue")
        signup.get_by_label(LEGAL_ENTITY).fill(f"Synthetic {domain} LLC")
        signup.get_by_label("Practice type").select_option("Group")
        signup.get_by_role("button", name="Review practice").click()
        signup.get_by_role("button", name="Create practice").click()
        expect(signup).to_have_url(origin + "/")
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
        expect(page).to_have_url(origin + NEW_PRACTICE, timeout=20_000)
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
    assert sorted(statuses) == [200, 417], statuses
    winner, winner_page, winning_details, _ = contenders[statuses.index(200)]
    loser, loser_page, _, _ = contenders[statuses.index(417)]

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
    assert record["practice_admin"] == winner
    assert record["legal_entity_name"] == winning_details["legal_entity_name"]
    assert loser_page.request.get(origin + SETUP_API).json()["message"] == {}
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
    print("PASS: Concurrent verified prospects created one domain association and the other gained no access.")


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
