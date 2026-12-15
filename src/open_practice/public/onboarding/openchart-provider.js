"use strict";

{
  const button = document.querySelector("#open-provider-chart");
  button.addEventListener("click", async () => {
    if (button.disabled) return;
    button.disabled = true;
    try {
      const reply = await fetch("/api/method/open_practice.openchart_provider.launch", {
        method: "POST",
        headers: {"Content-Type": "application/json",
                  "X-Frappe-CSRF-Token": document.querySelector('meta[name="practicelab-csrf"]').content},
        body: JSON.stringify({practice: button.dataset.practice}),
      });
      if (!reply.ok) throw new Error();
      const {location} = (await reply.json()).message;
      if (!location) throw new Error();
      window.location.assign(location);
    } catch {
      document.querySelector("#chart-launch-error").hidden = false;
      button.disabled = false;
    }
  });
}
