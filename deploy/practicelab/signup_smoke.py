"""Exercise self-service creation and a provider invitation through Frappe and Mailpit."""

from hashlib import sha256
from html import unescape
import json
import os
import re
import subprocess

from playwright.sync_api import expect, sync_playwright


SITE = "practicelab.localhost"
SIGNUP = "/api/method/open_practice.frappe_account_signup."
OWNER = "signup-owner@example.invalid"
PROVIDER = "signup-provider@example.invalid"
EXISTING = "scheduler@example.invalid"
PRACTICE = "Synthetic Signup LLC"
DOCTYPE = "OpenPractice Signup Request"
VERIFY_LINK = re.compile(r'https?://[^"\s]+/start#verify=[a-f0-9]{64}\.[a-f0-9]{64}')
JOIN_LINK = re.compile(r'https?://[^"\s]+/start#join=[a-f0-9]{64}\.[a-f0-9]{64}')


def bench(method, *args):
    subprocess.run([
        "docker", "exec", "practice", "bench", "--site", SITE, "execute", method, "--args", json.dumps(args),
    ], check=True)


def toggle_signup(value):
    subprocess.run([
        "docker", "exec", "practice", "bench", "--site", SITE, "set-config", "-p", "open_practice_account_signup", value,
    ], check=True)
    subprocess.run(["docker", "exec", "practice", "bench", "--site", SITE, "clear-cache"], check=True)


def configure_mail(origin):
    bench("frappe.db.set_single_value", "Website Settings", "disable_signup", 1)
    bench("frappe.client.insert", {
        "doctype": "Email Account", "email_account_name": "Local signup capture",
        "email_id": "qa@example.invalid", "enable_outgoing": 1, "default_outgoing": 1,
        "smtp_server": "mailpit", "smtp_port": 1025, "no_smtp_authentication": 1,
        "always_use_account_email_id_as_sender": 1,
    })
    subprocess.run([
        "docker", "exec", "practice", "bench", "--site", SITE, "set-config", "host_name", origin,
    ], check=True)
    toggle_signup("1")


def captures(mailbox, email):
    bench("frappe.email.queue.flush")
    items = mailbox.get("/api/v1/messages").json()["messages"] or []
    return [item for item in items if email in [recipient["Address"] for recipient in item["To"]]]


def mail_link(mailbox, message, pattern):
    parsed = mailbox.get("/api/v1/message/" + message["ID"]).json()
    match = pattern.search(unescape(parsed["HTML"] or parsed["Text"]))
    assert match is not None, "Expected link missing from synthetic message"
    return match[0]


def post(page, origin, method, data, *, csrf=None):
    if csrf is None:
        csrf = page.locator('meta[name="practicelab-csrf"]').get_attribute("content")
    return page.request.post(origin + SIGNUP + method, data=data, headers={"X-Frappe-CSRF-Token": csrf})


def link_credentials(link):
    request_id, token = link.rsplit("=", 1)[-1].split(".")
    return {"request_id": request_id, "token": token}


def enter_email(page, email):
    page.get_by_label("Work email").fill(email)
    page.get_by_role("button", name="Next").click()
    expect(page.get_by_text("check your inbox", exact=False)).to_be_visible()


def set_password(page):
    expect(page).to_have_url(re.compile(r"/update-password\?key="), timeout=15_000)
    password = os.environ["PRACTICELAB_SMOKE_PASSWORD"]
    page.locator("#new_password").press_sequentially(password)
    page.locator("#confirm_password").press_sequentially(password)
    page.locator("#update").click()


def test_signup(playwright, origin):
    configure_mail(origin)
    browser = playwright.chromium.launch()
    mailbox = playwright.request.new_context(base_url="http://127.0.0.1:8025")
    owner = browser.new_page()
    owner.goto(origin + "/")
    expect(owner.get_by_role("heading", name="Welcome to openPractice", exact=True)).to_be_visible()
    owner.get_by_role("link", name="Start now", exact=True).click()
    expect(owner).to_have_url(origin + "/start")
    expect(owner.get_by_role("heading", name="Sign in or sign up")).to_be_visible()
    enter_email(owner, OWNER.upper())

    existing = browser.new_page()
    existing.goto(origin + "/start")
    enter_email(existing, EXISTING)
    assert existing.locator("#access-options").inner_text() == owner.locator("#access-options").inner_text()
    existing.close()

    [first] = captures(mailbox, OWNER)
    expired_url = mail_link(mailbox, first, VERIFY_LINK)
    request_id = sha256(OWNER.encode()).hexdigest()
    bench("frappe.db.set_value", DOCTYPE, request_id, "sent_at", "2020-01-01 00:00:00")
    owner.goto(expired_url)
    owner.get_by_role("button", name="Verify work email").click()
    expect(owner.get_by_role("status")).to_contain_text("no longer valid")
    enter_email(owner, OWNER)
    reissued, first = captures(mailbox, OWNER)
    fresh_url = mail_link(mailbox, reissued, VERIFY_LINK)
    assert fresh_url != expired_url
    assert post(owner, origin, "verify_signup", link_credentials(expired_url)).json()["message"] == {"verified": False}

    owner.goto(fresh_url)
    owner.get_by_role("button", name="Verify work email").click()
    set_password(owner)
    expect(owner).to_have_url(re.compile("/new-practice$"), timeout=15_000)
    owner.get_by_label("Office name").fill("Synthetic Signup Office")
    owner.get_by_label("Office address").fill("1 Synthetic Avenue")
    owner.get_by_label("Legal entity name").fill(PRACTICE)
    owner.get_by_label("Practice type").select_option("Single practitioner")
    owner.get_by_role("button", name="Save practice").click()
    expect(owner.get_by_role("status")).to_have_text("Practice saved")
    expect(owner.get_by_role("option", name="Link existing Company")).to_have_count(0)
    owner.get_by_role("link", name="My Practices").click()
    owner_card = owner.locator("[data-practice]").filter(has_text=PRACTICE)
    expect(owner_card).to_contain_text("Owner")
    practice_id = owner_card.get_attribute("data-practice")
    assert practice_id

    owner.get_by_label("Provider work email").fill(PROVIDER)
    owner.get_by_role("button", name="Invite provider").click()
    expect(owner.get_by_role("status")).to_have_text("Provider invitation queued.")
    assert post(owner, origin, "invite_provider", {"practice": practice_id, "email": PROVIDER}).ok
    [invitation] = captures(mailbox, PROVIDER)
    join_url = mail_link(mailbox, invitation, JOIN_LINK)
    assert post(owner, origin, "accept_provider_invite", link_credentials(join_url)).json()["message"] == {
        "status": "different_account",
    }

    provider = browser.new_page()
    provider.goto(join_url)
    provider.get_by_role("button", name="Accept practice invitation").click()
    set_password(provider)
    expect(provider).to_have_url(re.compile(r"/my-practices\?practice=" + re.escape(practice_id) + "$"), timeout=15_000)
    provider_card = provider.locator("[data-practice]")
    expect(provider_card).to_have_attribute("data-practice", practice_id)
    expect(provider_card.get_by_role("heading")).to_have_text(PRACTICE)
    expect(provider_card).to_contain_text("Provider")
    expect(provider.get_by_role("button", name="Invite provider")).to_have_count(0)
    assert provider.request.get(origin + "/new-practice").status == 403
    assert post(provider, origin, "invite_provider", {"practice": practice_id, "email": EXISTING}).status == 403
    assert provider.request.get(origin + "/my-practices?practice=another-practice").status == 403
    provider.goto(origin + "/me")
    expect(provider.locator(".my-account-container").get_by_role("link", name="My Practices")).to_be_visible()
    provider.goto(origin + "/")
    expect(provider.get_by_role("heading", name="My Practice", exact=True)).to_be_visible()
    expect(provider.get_by_role("heading", name=PRACTICE, exact=True)).to_be_visible()
    expect(provider.get_by_role("heading", name="Practice overview")).to_be_visible()
    assert provider.request.get(origin + "/?practice=another-practice").status == 403
    expect(provider.get_by_role("link", name="Open practice")).to_have_attribute("href", "/my-practices?practice=" + practice_id)
    expect(provider.get_by_role("link", name="Practice setup")).to_have_count(0)
    expect(provider.get_by_role("link", name="Start setup")).to_have_count(0)
    expect(provider.get_by_role("link", name="Session Desk")).to_have_count(0)

    replay = browser.new_page()
    replay.goto(origin + "/start")
    assert post(replay, origin, "verify_signup", link_credentials(fresh_url)).json()["message"] == {"verified": False}
    assert post(replay, origin, "accept_provider_invite", link_credentials(join_url)).json()["message"] == {"status": "expired"}

    returning = browser.new_page()
    returning.goto(origin + "/start")
    enter_email(returning, OWNER)
    returning.get_by_role("link", name="Sign in with your password").click()
    expect(returning.locator("#login_email")).to_have_value(OWNER)
    returning.locator("#login_password").fill(os.environ["PRACTICELAB_SMOKE_PASSWORD"])
    returning.locator(".btn-login").click()
    expect(returning).to_have_url(re.compile("/new-practice$"), timeout=15_000)
    expect(returning.get_by_label("Office name")).to_have_value("Synthetic Signup Office")
    returning.goto(origin + "/me")
    expect(returning.locator(".my-account-container").get_by_role("link", name="New Practice")).to_be_visible()

    returning.goto(origin + "/")
    expect(returning.get_by_role("link", name=re.compile("^Practice setup"))).to_be_visible()
    expect(returning.get_by_role("link", name=re.compile("^My Practices"))).to_be_visible()
    returning.get_by_role("link", name=re.compile("^Practice setup")).click()
    expect(returning).to_have_url(origin + "/new-practice?practice=" + practice_id)
    account = returning.locator(".account-menu summary")
    expect(returning.get_by_role("button", name="Sign out")).to_be_hidden()
    account.click()
    expect(returning.locator(".account-identity")).to_contain_text(OWNER)
    returning.keyboard.press("Escape")
    expect(account).to_be_focused()
    expect(returning.get_by_role("button", name="Sign out")).to_be_hidden()
    account.click()
    returning.get_by_role("button", name="Sign out").click()
    expect(returning).to_have_url(origin + "/")
    expect(returning.get_by_role("link", name="Start now", exact=True)).to_be_visible()

    toggle_signup("0")
    assert replay.request.get(origin + "/start").status == 404
    assert post(replay, origin, "request_signup", {"email": "disabled@example.invalid"}, csrf="").status == 404
    assert len(captures(mailbox, OWNER)) == 2
    browser.close()
    print("PASS: verified signup, synthetic practice ownership, and provider invite to the same practice.")


if __name__ == "__main__":
    with sync_playwright() as runtime:
        test_signup(runtime, os.environ["PRACTICELAB_URL"].rstrip("/"))
