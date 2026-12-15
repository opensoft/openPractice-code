"use strict";

{
  const button = document.querySelector("#start-openchart");
  const status = document.querySelector("#openchart-status");
  const practice = (button || status).dataset.practice;

  async function request(method) {
    const response = await fetch("/api/method/open_practice.openchart_setup." + method, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Frappe-CSRF-Token": document.querySelector('meta[name="practicelab-csrf"]').content,
      },
      body: JSON.stringify({practice}),
    });
    if (!response.ok) throw new Error();
    return (await response.json()).message;
  }

  async function refresh() {
    try {
      const result = await request("status");
      if (result.connected === true || result.state === "failed") {
        window.location.reload();
        return;
      }
      if (!["queued", "provisioning"].includes(result.state)) throw new Error();
      status.textContent = "Setting up openChart…";
      window.setTimeout(refresh, 4000);
    } catch {
      status.textContent = "We couldn’t check setup. Reload to check again.";
    }
  }

  if (button) {
    button.addEventListener("click", async () => {
      if (button.disabled) return;
      button.disabled = true;
      status.textContent = "Requesting your site…";
      try {
        const result = await request("start");
        if (result.connected === true || result.state === "failed") {
          window.location.reload();
          return;
        }
        if (!["queued", "provisioning"].includes(result.state)) throw new Error();
        button.hidden = true;
        status.textContent = "Setting up openChart…";
        window.setTimeout(refresh, 4000);
      } catch {
        status.textContent = "We couldn’t confirm the connection. You can safely try again.";
        button.disabled = false;
      }
    });
  } else {
    window.setTimeout(refresh, 4000);
  }
}
