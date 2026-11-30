"use strict";

const signup = document.querySelector("#request-signup");
const confirmation = document.querySelector("#confirm-signup");
const notice = document.querySelector("#notice");
const csrf = document.querySelector('meta[name="practicelab-csrf"]').content;
const apiRoot = "/api/method/open_practice.frappe_account_signup.";

async function send(method, values) {
  const response = await fetch(apiRoot + method, {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-Frappe-CSRF-Token": csrf},
    body: JSON.stringify(values),
  });
  if (response.status === 429) {
    throw new Error("Too many requests. Wait a few minutes and try again.");
  }
  if (!response.ok) {
    throw new Error("The request could not be completed. Try again.");
  }
  return (await response.json()).message;
}

function handle(form, action) {
  const button = form.querySelector("button");
  button.disabled = false;
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    button.disabled = true;
    notice.textContent = "";
    try {
      await action();
    } catch (error) {
      notice.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
}

if (signup) {
  const options = document.querySelector("#access-options");
  const email = signup.elements.email;
  let submittedEmail = "";

  handle(signup, async () => {
    const value = email.value.trim().toLowerCase();
    await send("request_signup", {email: value});
    submittedEmail = value;
    signup.hidden = true;
    options.hidden = false;
    document.querySelector("#access-title").focus();
  });

  document.querySelector("#change-email").addEventListener("click", () => {
    options.hidden = true;
    signup.hidden = false;
    email.focus();
  });

  document.querySelector("#continue-to-login").addEventListener("click", () => {
    try {
      sessionStorage.setItem("openpractice-login-email", submittedEmail);
    } catch {
      // Native sign-in remains available when the browser blocks session storage.
    }
  });

  let verification;
  function showVerification() {
    const match = /^#verify=([0-9a-f]{64})\.([0-9a-f]{64})$/.exec(location.hash);
    if (!match) return;

    history.replaceState(null, "", location.pathname);
    verification = {request_id: match[1], token: match[2]};
    notice.textContent = "";
    signup.hidden = true;
    options.hidden = true;
    confirmation.hidden = false;
    confirmation.querySelector("button").focus();
  }

  handle(confirmation, async () => {
    const result = await send("verify_signup", verification);
    verification = null;
    confirmation.hidden = true;
    signup.hidden = result.verified;
    if (result.verified) {
      location.assign(result.next);
    } else {
      notice.textContent = "This link is no longer valid. Request another verification email or sign in.";
    }
  });
  window.addEventListener("hashchange", showVerification);
  showVerification();
}

const join = document.querySelector("#join-practice");
if (join) {
  const signIn = document.querySelector("#join-sign-in");
  const storageKey = "openpractice-provider-invitation";
  const invitationPattern = /^#join=([0-9a-f]{64})\.([0-9a-f]{64})$/;
  let invitation;

  function showInvitation() {
    let fragment = location.hash;
    if (!fragment) {
      try { fragment = sessionStorage.getItem(storageKey) || ""; } catch {}
    }
    const match = invitationPattern.exec(fragment);
    if (!match) return;
    if (location.hash) history.replaceState(null, "", location.pathname);
    invitation = {request_id: match[1], token: match[2]};
    for (const id of ["request-signup", "confirm-signup", "access-options", "signed-in-options"]) {
      const element = document.getElementById(id);
      if (element) element.hidden = true;
    }
    join.hidden = false;
    join.querySelector("button").focus();
  }

  handle(join, async () => {
    const result = await send("accept_provider_invite", invitation);
    if (result.status === "sign_in") {
      try {
        sessionStorage.setItem(storageKey, "#join=" + invitation.request_id + "." + invitation.token);
        sessionStorage.setItem("openpractice-login-email", result.email);
      } catch {
        notice.textContent = "Sign in with your invited account, then reopen the invitation email.";
      }
      join.hidden = true;
      signIn.hidden = false;
      return;
    }
    try { sessionStorage.removeItem(storageKey); } catch {}
    if (result.status === "joined") {
      location.assign(result.next);
    } else {
      notice.textContent = result.status === "different_account"
        ? "Sign in with the invited email address, then reopen the invitation."
        : "This invitation has expired or has already been accepted.";
    }
  });
  window.addEventListener("hashchange", showInvitation);
  showInvitation();
}

for (const form of document.querySelectorAll(".invite-provider")) {
  handle(form, async () => {
    await send("invite_provider", Object.fromEntries(new FormData(form)));
    form.reset();
    notice.textContent = "Provider invitation queued.";
  });
}
