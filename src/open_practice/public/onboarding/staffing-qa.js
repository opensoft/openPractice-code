(() => {
  "use strict";

  const methods = "/api/method/open_practice.frappe_staffing_qa.";
  const token = document.querySelector('meta[name="practicelab-csrf"]').content;
  const panels = Array.from(document.querySelectorAll("[data-provider]"));
  const notice = document.getElementById("notice");
  const active = new Set(["Sign in to Teams", "Queued", "Running"]);
  const labels = {
    pending_draft: "Draft open shift is pending.",
    pending_float: "Float is pending openHR confirmation.",
    pending_float_claim: "The float claimed the open shift and is pending publication.",
    pending_approved_unpublished: "Teams approved the claim and publication is pending.",
    confirmed_float: "openHR confirmed the float. Planned coverage is complete.",
    confirmed_published_float: "Teams published the float. Planned coverage is complete.",
  };
  let busy = false;

  async function request(method, body) {
    const options = {
      headers: { Accept: "application/json", "X-Frappe-CSRF-Token": token },
      cache: "no-store",
    };
    if (body !== undefined) {
      options.method = "POST";
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    const response = await fetch(methods + method, options);
    if (!response.ok) throw new Error("PracticeLab could not complete that request. Try again.");
    return (await response.json()).message;
  }

  function message(event) {
    if (event.stage === "live_preflight") return "Teams QA date " + event.fixture_date;
    if (event.stage === "published_baseline") return event.simultaneous_rns + " qualified RNs needed, " + event.rn_minutes + " RN-minutes.";
    if (event.stage === "callout_gap") return event.start + "–" + event.end + " callout gap, " + event.rn_minutes + " RN-minutes.";
    return labels[event.stage];
  }

  function render(panel, run, allowed) {
    panel.querySelector("button").disabled = !allowed || (run && active.has(run.status));
    panel.querySelector(".status").textContent = run ? run.status : "Ready to run";
    const events = panel.querySelector(".events");
    const lines = ((run && run.events) || []).map(message).filter(Boolean);
    events.replaceChildren(...lines.map((line) => {
      const item = document.createElement("li");
      item.textContent = line;
      return item;
    }));
    events.hidden = lines.length === 0;
    const auth = panel.querySelector(".auth");
    if (auth) {
      const signIn = run && run.authorization;
      auth.hidden = !signIn;
      if (signIn) {
        auth.querySelector(".account").textContent = "Sign in as " + signIn.account + " (" + signIn.role + ").";
        auth.querySelector(".device-code").textContent = signIn.code;
      } else {
        auth.querySelector(".device-code").textContent = "";
      }
    }
    const result = run && run.outcome;
    panel.querySelector(".outcome").textContent = result
      ? "Approved " + result.arrival + " arrival left " + result.actual_rn_minutes_short + " RN-minutes short ("
        + result.actual_gap_start + "–" + result.actual_gap_end + ")."
      : (run && run.detail) || "";
  }

  async function refresh(advanceTeams) {
    const data = await request("overview");
    const teams = data.runs["T-13"];
    if (advanceTeams && teams && teams.status === "Sign in to Teams") {
      data.runs["T-13"] = await request("poll_teams", { run_id: teams.id });
    }
    document.getElementById("practice").textContent = data.company
      || "Create and connect an openHR Company with a name that starts with Synthetic, then return here.";
    panels.forEach((panel) => render(panel, data.runs[panel.dataset.provider], Boolean(data.company)));
  }

  async function update(work) {
    if (busy) return;
    busy = true;
    try {
      await work();
      notice.textContent = "";
    } catch (error) {
      notice.textContent = error.message;
    } finally {
      busy = false;
    }
  }

  panels.forEach((panel) => {
    panel.querySelector("button").addEventListener("click", () => update(async () => {
      render(panel, await request("start", { provider: panel.dataset.provider }), true);
    }));
  });
  void update(() => refresh(false));
  window.setInterval(() => update(() => refresh(true)), 5000);
})();
