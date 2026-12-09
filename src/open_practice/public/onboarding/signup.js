"use strict";

const signup = document.querySelector("#request-signup");
const confirmation = document.querySelector("#confirm-signup");
const notice = document.querySelector("#notice");
const csrf = document.querySelector('meta[name="practicelab-csrf"]').content;
const apiRoot = "/api/method/open_practice.frappe_account_signup.";

const keycloakRoot = "/api/method/open_practice.frappe_keycloak.";

async function send(method, values, root = apiRoot) {
  const response = await fetch(root + method, {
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
  const keycloak = signup.dataset.keycloak === "1";
  const domainSignup = signup.dataset.domainSignup === "1";
  const domainMessage = document.querySelector("#domain-signup-message");
  const acceptance = document.querySelector("#accept-invite");
  const access = document.querySelector("#request-access");
  let submittedEmail = "";
  let invite;

  handle(signup, async () => {
    const value = email.value.trim().toLowerCase();
    if (domainSignup) {
      const result = await send("start_domain_signup", {email: value});
      if (!result.keycloak) {
        signup.hidden = true;
        domainMessage.hidden = false;
        domainMessage.querySelector("h2").focus();
        return;
      }
    }
    if (keycloak) {
      const result = await send("begin", {email: value}, keycloakRoot);
      location.assign(result.location);
      return;
    }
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

  document.querySelector("#change-domain-email")?.addEventListener("click", () => {
    domainMessage.hidden = true;
    signup.hidden = false;
    email.focus();
  });

  for (const link of document.querySelectorAll("#continue-to-login, #existing-password-login")) {
    link.addEventListener("click", () => {
      try {
        sessionStorage.setItem("openpractice-login-email", submittedEmail || email.value.trim().toLowerCase());
      } catch {
        // Sign-in remains available when the browser blocks session storage.
      }
    });
  }

  if (acceptance) {
    handle(acceptance, async () => {
      const result = await send("begin", {invite}, keycloakRoot);
      location.assign(result.location);
    });
  }

  if (access) {
    handle(access, async () => {
      await send("request_access", {}, keycloakRoot);
      access.hidden = true;
      notice.textContent = "Access requested. A QA operator will review your request.";
    });
  }

  let verification;
  function showVerification() {
    const invitation = /^#invite=([0-9a-f]{64}\.[0-9a-f]{64})$/.exec(location.hash);
    if (acceptance && invitation) {
      history.replaceState(null, "", location.pathname);
      invite = invitation[1];
      signup.hidden = true;
      options.hidden = true;
      confirmation.hidden = true;
      if (access) access.hidden = true;
      acceptance.hidden = false;
      acceptance.querySelector("button").focus();
      return;
    }
    const match = /^#verify=([0-9a-f]{64})\.([0-9a-f]{64})$/.exec(location.hash);
    if (!match || (keycloak && !domainSignup)) return;

    history.replaceState(null, "", location.pathname);
    verification = {request_id: match[1], token: match[2]};
    notice.textContent = "";
    signup.hidden = true;
    options.hidden = true;
    confirmation.hidden = false;
    if (domainMessage) domainMessage.hidden = true;
    if (acceptance) acceptance.hidden = true;
    if (access) access.hidden = true;
    confirmation.querySelector("button").focus();
  }

  handle(confirmation, async () => {
    const result = await send(domainSignup ? "verify_domain_signup" : "verify_signup", verification);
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

const joinRequest = document.querySelector("#request-practice-join");
if (joinRequest) {
  const details = document.querySelector("#practice-join-options");
  const captcha = document.querySelector("#practice-join-captcha");
  let widget;
  let token;
  let loading = false;

  details.addEventListener("toggle", () => {
    if (!details.open || loading || widget !== undefined) return;
    loading = true;
    const script = document.createElement("script");
    script.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
    script.onload = () => {
      window.turnstile.ready(() => {
        widget = window.turnstile.render(captcha, {
          sitekey: captcha.dataset.sitekey,
          action: "practice_join",
          callback: value => { token = value; },
          "expired-callback": () => { token = null; },
          "error-callback": () => {
            token = null;
            notice.textContent = "CAPTCHA could not load. Try again.";
          },
        });
        loading = false;
      });
    };
    script.onerror = () => {
      loading = false;
      script.remove();
      notice.textContent = "CAPTCHA could not load. Close and reopen the request form to retry.";
    };
    document.head.append(script);
  });
  if (location.hash === "#practice-join-options") details.open = true;

  handle(joinRequest, async () => {
    if (!token) throw new Error("Complete the CAPTCHA before sending.");
    try {
      const result = await send("request_practice_join", {
        contact_email: joinRequest.elements.contact_email.value,
        captcha_token: token,
      });
      notice.textContent = result.accepted
        ? "If this address can receive practice requests, we'll email your request."
        : "CAPTCHA could not be verified. Please try again.";
      if (result.accepted) joinRequest.reset();
    } finally {
      token = null;
      window.turnstile.reset(widget);
    }
  });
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
    for (const id of ["request-signup", "confirm-signup", "access-options", "signed-in-options", "request-practice-join"]) {
      const element = document.getElementById(id);
      if (element) element.hidden = true;
    }
    join.hidden = false;
    join.querySelector("button").focus();
  }

  handle(join, async () => {
    const result = await send("accept_provider_invite", invitation);
    if (result.status === "sign_in") {
      const token = invitation.request_id + "." + invitation.token;
      if (result.keycloak) {
        const next = await send("begin", {email: result.email, join_invite: token}, keycloakRoot);
        location.assign(next.location);
        return;
      }
      try {
        sessionStorage.setItem(storageKey, "#join=" + token);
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
    } else if (result.status === "use_keycloak") {
      notice.textContent = "Sign out, then reopen this invitation to continue through Keycloak.";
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

for (const form of document.querySelectorAll(".issue-invite")) {
  handle(form, async () => {
    const result = await send("issue_invite", {request_id: form.elements.request_id.value});
    if (result.issued) {
      form.remove();
      notice.textContent = "Practice invitation queued.";
    } else {
      notice.textContent = "This address already has an account. Use the existing access process.";
    }
  });
}
