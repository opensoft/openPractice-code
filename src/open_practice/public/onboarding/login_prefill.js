"use strict";

// Discard an abandoned password handoff when the user leaves its route.
try {
  const passwordHandoff = location.pathname === "/login"
    && new URLSearchParams(location.search).get("redirect-to") === "/start";
  if (!passwordHandoff && location.pathname !== "/start") {
    sessionStorage.removeItem("openpractice-provider-invitation");
  }
  if (location.pathname !== "/login") sessionStorage.removeItem("openpractice-login-email");
} catch {
  // The user can always reopen the emailed link.
}

if (location.pathname === "/login") {
  document.addEventListener("DOMContentLoaded", () => {
    try {
      const email = sessionStorage.getItem("openpractice-login-email");
      sessionStorage.removeItem("openpractice-login-email");
      const input = document.querySelector("#login_email");
      if (email && input && !input.value) {
        input.value = email;
        if (document.activeElement === input) {
          document.querySelector("#login_password")?.focus();
        }
      }
    } catch {
      // The sign-in form also works without session storage.
    }
  });
}

if (location.pathname === "/me") {
  document.addEventListener("DOMContentLoaded", async () => {
    const account = document.querySelector(".my-account-container .account-info");
    if (!account) return;
    try {
      const response = await fetch("/api/method/open_practice.frappe_account_signup.account_destination");
      if (!response.ok) return;
      const {route} = (await response.json()).message;
      if (route !== "new-practice" && route !== "my-practices") return;
      const row = document.createElement("div");
      row.className = "col d-flex align-items-center";
      const link = document.createElement("a");
      link.href = "/" + route;
      link.textContent = route === "new-practice" ? "New Practice" : "My Practices";
      row.append(link);
      account.append(row);
    } catch {
      // Keep the native account page available if the practice shortcut cannot load.
    }
  });
}
