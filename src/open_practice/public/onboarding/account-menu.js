"use strict";

{
  const accountMenu = document.querySelector(".account-menu");
  const trigger = accountMenu.querySelector("summary");
  const actions = accountMenu.querySelectorAll("[data-switch-account]");
  const status = accountMenu.querySelector(".account-error");
  const csrf = document.querySelector('meta[name="practicelab-csrf"]').content;

  document.addEventListener("click", (event) => {
    if (!accountMenu.contains(event.target)) accountMenu.open = false;
  });
  accountMenu.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && accountMenu.open) {
      accountMenu.open = false;
      trigger.focus();
    }
  });

  for (const action of actions) {
    action.disabled = false;
    action.addEventListener("click", async () => {
      for (const button of actions) button.disabled = true;
      status.hidden = true;
      try {
        const response = await fetch("/api/method/open_practice.frappe_keycloak.end_session", {
          method: "POST",
          headers: {"Content-Type": "application/json", "X-Frappe-CSRF-Token": csrf},
          body: JSON.stringify({switch_account: action.dataset.switchAccount === "true"}),
        });
        if (!response.ok) throw new Error("Sign-out request failed.");
        location.assign((await response.json()).message.location);
      } catch {
        status.textContent = "Could not end your session. Try again.";
        status.hidden = false;
        for (const button of actions) button.disabled = false;
      }
    });
  }
}
