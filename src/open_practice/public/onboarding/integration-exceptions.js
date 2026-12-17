"use strict";

{
  const table = document.querySelector("main table");
  const body = table.querySelector("tbody");
  const notice = document.querySelector("#notice");
  let request;

  function clearCounts() {
    request?.abort();
    table.hidden = true;
    body.replaceChildren();
    notice.textContent = "Checking access…";
  }

  async function refresh() {
    clearCounts();
    request = new AbortController();
    const { signal } = request;
    try {
      const response = await fetch("/api/method/open_practice.www.integration_exceptions.read_counts", {
        method: "POST", cache: "no-store", signal,
        headers: { "X-Frappe-CSRF-Token": document.querySelector('meta[name="practicelab-csrf"]').content },
      });
      if (!response.ok) throw new Error();
      const { message } = await response.json();
      if (signal.aborted) return;
      for (const { period, total } of message) {
        const row = body.insertRow();
        row.insertCell().textContent = period;
        row.insertCell().textContent = total;
      }
      table.hidden = message.length === 0;
      notice.textContent = table.hidden ? "No exceptions recorded." : "";
    } catch {
      if (signal.aborted) return;
      clearCounts();
      notice.textContent = "Integration exceptions are unavailable.";
    }
  }

  function syncVisibility() {
    if (document.hidden) clearCounts();
    else if (!request || request.signal.aborted) void refresh();
  }

  window.addEventListener("pagehide", clearCounts);
  window.addEventListener("pageshow", syncVisibility);
  document.addEventListener("visibilitychange", syncVisibility);
}
