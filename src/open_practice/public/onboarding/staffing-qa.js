(() => {
  "use strict";

  const methods = "/api/method/open_practice.frappe_staffing_qa.";
  const token = document.querySelector('meta[name="practicelab-csrf"]').content;
  const panels = Array.from(document.querySelectorAll("[data-provider]"));
  const notice = document.getElementById("notice");
  const bookingForm = document.getElementById("qa-bookings");
  const bookingDate = document.getElementById("booking-date");
  const firstProcedure = document.getElementById("first-procedure");
  const secondProcedure = document.getElementById("second-procedure");
  const bookingStatus = document.getElementById("booking-status");
  const active = new Set(["Sign in to Teams", "Queued", "Running"]);
  const labels = {
    pending_draft: "Draft open shift is pending.",
    pending_float: "Float is pending openHR confirmation.",
    pending_float_claim: "The float claimed the open shift and is pending publication.",
    pending_approved_unpublished: "Teams approved the claim and publication is pending.",
    confirmed_float: "openHR confirmed the float. Planned coverage is complete.",
    confirmed_published_float: "Teams published the float. Planned coverage is complete.",
  };
  let company;
  let runs = {};
  let bookingOptions = [];
  let loadRequest = 0;
  let busy = false;

  async function request(method, body, query) {
    const options = {
      headers: { Accept: "application/json", "X-Frappe-CSRF-Token": token },
      cache: "no-store",
    };
    if (body !== undefined) {
      options.method = "POST";
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    const response = await fetch(methods + method + (query ? "?" + new URLSearchParams(query) : ""), options);
    if (!response.ok) throw new Error("PracticeLab could not complete that request. Try again.");
    return (await response.json()).message;
  }

  function message(event) {
    if (event.stage === "live_preflight") return "Teams QA date " + event.fixture_date;
    if (event.stage === "published_baseline") return event.simultaneous_rns + " qualified RNs needed, " + event.rn_minutes + " RN-minutes.";
    if (event.stage === "callout_gap") return event.start + "–" + event.end + " callout gap, " + event.rn_minutes + " RN-minutes.";
    return labels[event.stage];
  }

  function bookingLabel(booking) {
    return booking.time + " · " + booking.location_name + " · " + booking.reference.slice(-8);
  }

  function selectionKey() {
    return "openpractice:staffing-qa:bookings:" + company;
  }

  function savedSelection() {
    try {
      return JSON.parse(sessionStorage.getItem(selectionKey())) || {};
    } catch {
      return {};
    }
  }

  function rememberSelection({ first = firstProcedure.value, second = secondProcedure.value } = {}) {
    if (!company) return;
    try {
      sessionStorage.setItem(selectionKey(), JSON.stringify({ date: bookingDate.value, first, second }));
    } catch {
      // The picker also works when browser storage is unavailable.
    }
  }

  function setOptions(select, options, placeholder, selected = select.value) {
    select.replaceChildren(new Option(placeholder, ""), ...options.map(
      (booking) => new Option(bookingLabel(booking), booking.reference)
    ));
    if (options.some((booking) => booking.reference === selected)) select.value = selected;
    select.disabled = options.length === 0;
  }

  function bookingMinute(booking) {
    return Object.hasOwn(booking, "local_minute") ? booking.local_minute : booking.time;
  }

  function setSecondOptions(selected) {
    const first = bookingOptions.find((booking) => booking.reference === firstProcedure.value);
    const minute = first && bookingMinute(first);
    const matches = minute ? bookingOptions.filter((booking) => booking.reference !== first.reference
      && bookingMinute(booking) === minute && booking.location === first.location) : [];
    setOptions(secondProcedure, matches, "Select second procedure", selected);
    if (!bookingDate.value) bookingStatus.textContent = "Choose a booking date.";
    else if (!bookingOptions.length) bookingStatus.textContent = "No saved procedure bookings on this date.";
    else if (first && !matches.length) bookingStatus.textContent = "No other procedure at this location and time.";
    else bookingStatus.textContent = "Choose two procedures at the same location and time.";
  }

  async function loadBookings(selection = {}) {
    const revision = ++loadRequest;
    bookingOptions = [];
    setOptions(firstProcedure, [], "Select first procedure");
    setSecondOptions();
    renderRuns();
    if (!company || !bookingDate.value) return;
    bookingStatus.textContent = "Loading saved bookings…";
    try {
      const options = await request("booking_options", undefined, { day: bookingDate.value });
      if (revision !== loadRequest) return;
      bookingOptions = options;
      setOptions(firstProcedure, options, "Select first procedure", selection.first);
      setSecondOptions(selection.second);
      rememberSelection();
      renderRuns();
    } catch (error) {
      if (revision === loadRequest) bookingStatus.textContent = error.message;
    }
  }

  function selectedIds() {
    return [firstProcedure.value, secondProcedure.value].filter(Boolean);
  }

  function render(panel, run) {
    panel.querySelector("button").disabled = !company || selectedIds().length !== 2
      || Boolean(run && active.has(run.status));
    panel.querySelector(".status").textContent = run ? run.status : "Ready to run";
    const bookingLine = panel.querySelector(".run-bookings");
    const bookings = run && run.bookings;
    bookingLine.hidden = !bookings || bookings.length !== 2;
    bookingLine.textContent = bookingLine.hidden ? "" : "Bookings " + bookings.map((row) => row.name.slice(-8)).join(" and ")
      + " · " + bookings[0].day + " at " + bookings[0].slot.slice(0, 5) + " Mountain time";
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

  function renderRuns() {
    panels.forEach((panel) => render(panel, runs[panel.dataset.provider]));
  }

  async function refresh(advanceTeams) {
    const data = await request("overview", {});
    const teams = data.runs["T-13"];
    if (advanceTeams && teams && teams.status === "Sign in to Teams") {
      data.runs["T-13"] = await request("poll_teams", { run_id: teams.id });
    }
    const companyChanged = company !== data.company;
    company = data.company;
    runs = data.runs;
    document.getElementById("practice").textContent = company
      || "Create and connect an openHR Company with a name that starts with Synthetic, then return here.";
    bookingForm.hidden = !company;
    if (companyChanged) {
      const selection = company ? savedSelection() : {};
      bookingDate.value = selection.date || "";
      if (!bookingDate.value) bookingDate.value = data.today;
      return loadBookings(selection);
    }
    renderRuns();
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
      const provider = panel.dataset.provider;
      runs[provider] = await request("start", { provider, booking_ids: selectedIds() });
      renderRuns();
    }));
  });
  bookingDate.addEventListener("change", () => {
    rememberSelection({ first: "", second: "" });
    void loadBookings();
  });
  firstProcedure.addEventListener("change", () => {
    setSecondOptions();
    rememberSelection();
    renderRuns();
  });
  secondProcedure.addEventListener("change", () => {
    rememberSelection();
    renderRuns();
  });
  void update(() => refresh(false));
  window.setInterval(() => update(() => refresh(true)), 5000);
})();
