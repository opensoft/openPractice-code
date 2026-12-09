"use strict";

const setup = document.querySelector("#setup");
const connection = document.querySelector("#connection");
const review = document.querySelector("#setup-review");
const editDetails = document.querySelector("#edit-details");
const createPractice = document.querySelector("#create-practice");
const notice = document.querySelector("#notice");
const company = document.querySelector("#company");
const actionLabel = document.querySelector("#action-label");
const connect = document.querySelector("#connect");
const linkFields = document.querySelector("#link-fields");
const mode = connection.elements.mode;
const csrf = document.querySelector('meta[name="practicelab-csrf"]').content;
const npi = setup.elements.npi;
const syntheticNpis = npi.hasAttribute("data-synthetic-npis");
const registrySearch = document.querySelector("#practice-npi-search");
const findNpi = document.querySelector("#find-npi");
const registryStatus = document.querySelector("#practice-npi-status");
const registryResults = document.querySelector("#practice-npi-results");
const useRegistryDetails = document.querySelector("#use-registry-details");
const registryFields = ["office_name", "legal_entity_name", "office_address"];
const registryInputs = {
  practice_name: document.querySelector("#registry-name"),
  city: document.querySelector("#registry-city"),
  region: document.querySelector("#registry-region"),
  postal_code: document.querySelector("#registry-postal"),
};
const autofilled = new Map();
let registryRequest;
let registryTimer;
let registryDetails;
let busy = false;
let connected = false;
let reviewedDetails;
let practice = setup.dataset.practice;
const setupId = setup.dataset.setupId;

async function api(method, values, signal) {
  const options = values ? {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-Frappe-CSRF-Token": csrf},
    body: JSON.stringify(values),
  } : {};
  const query = !values && practice ? "?" + new URLSearchParams({practice}) : "";
  const response = await fetch("/api/method/open_practice.frappe_practice_onboarding." + method + query, {...options, signal});
  const result = await response.json();
  if (!response.ok) {
    const messages = result._server_messages && JSON.parse(result._server_messages);
    const message = messages && messages.length && JSON.parse(messages[0]).message;
    throw new Error(message || "The request could not be completed. Try again.");
  }
  return result.message;
}

function registryMessage(message) {
  registryStatus.textContent = message;
  registryStatus.hidden = !message;
}

function resetRegistryLookup() {
  clearTimeout(registryTimer);
  registryRequest?.abort();
  registryResults.replaceChildren();
  registryResults.hidden = true;
  registryDetails = null;
  useRegistryDetails.textContent = "Use registry details";
  useRegistryDetails.hidden = true;
  registryMessage("");
}

function clearRegistryAutofill() {
  for (const [field, value] of autofilled) {
    if (setup.elements[field].value === value) setup.elements[field].value = "";
  }
  autofilled.clear();
}

function updateRegistryDetailsButton() {
  useRegistryDetails.hidden = !registryDetails || !registryFields.some(field =>
    registryDetails[field] && setup.elements[field].value !== registryDetails[field]
  );
}

function applyRegistryDetails(replace = false) {
  for (const field of registryFields) {
    const value = registryDetails[field];
    const input = setup.elements[field];
    if (!value || (!replace && input.value.trim())) continue;
    input.value = value;
    autofilled.set(field, value);
  }
  updateRegistryDetailsButton();
}

async function lookupNpi(value, signal) {
  try {
    const result = await api("lookup_npi", {npi: value}, signal);
    if (signal.aborted) return;
    if (result.match === "organization" || result.match === "synthetic") {
      registryDetails = result.fields;
      const name = registryDetails.legal_entity_name || registryDetails.office_name;
      const source = result.match === "synthetic" ? "QA fixture" : "CMS";
      if (result.match === "synthetic") useRegistryDetails.textContent = "Use synthetic details";
      applyRegistryDetails();
      registryMessage(`${source} found ${name}. Review the practice details before saving.`);
      return;
    }
    registryMessage({
      individual: "This NPI belongs to an individual. Use an organization NPI or leave it blank.",
      inactive: "The registry lists this NPI as inactive. Check the NPI before saving.",
      not_found: "No organization found. You can enter the practice details manually.",
      synthetic_not_found: "No synthetic practice found for this identifier.",
      unavailable: "The NPI Registry is unavailable. You can enter the practice details manually.",
    }[result.match]);
  } catch (error) {
    if (!signal.aborted) registryMessage(error.message);
  }
}

npi.addEventListener("input", () => {
  resetRegistryLookup();
  clearRegistryAutofill();
  const value = npi.value.trim();
  const synthetic = syntheticNpis && /^S[0-9]{10}$/.test(value);
  if (!synthetic && !/^[0-9]{10}$/.test(value)) return;
  registryRequest = new AbortController();
  const {signal} = registryRequest;
  registryMessage(synthetic ? "Looking up the synthetic practice…" : "Searching the NPI Registry…");
  registryTimer = setTimeout(() => lookupNpi(value, signal), 300);
});

registrySearch.addEventListener("toggle", () => {
  if (registrySearch.open && !registryInputs.practice_name.value) {
    registryInputs.practice_name.value = setup.elements.legal_entity_name.value || setup.elements.office_name.value;
  }
});

registrySearch.addEventListener("input", resetRegistryLookup);
registrySearch.addEventListener("keydown", event => {
  if (event.key === "Enter" && event.target instanceof HTMLInputElement) {
    event.preventDefault();
    findNpi.click();
  }
});

findNpi.addEventListener("click", async () => {
  resetRegistryLookup();
  registryRequest = new AbortController();
  const {signal} = registryRequest;
  const criteria = Object.fromEntries(Object.entries(registryInputs).map(([field, input]) => [field, input.value.trim()]));
  registryMessage("Searching the NPI Registry…");
  try {
    const result = await api("search_npis", criteria, signal);
    if (signal.aborted) return;
    if (result.unavailable) {
      registryMessage("The NPI Registry is unavailable. You can enter the practice details manually.");
      return;
    }
    for (const match of result.matches) {
      const row = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = [match.fields.office_name, "NPI " + match.npi].filter(Boolean).join(" · ");
      const address = document.createElement("small");
      address.textContent = match.fields.office_address.replaceAll("\n", ", ") || "Practice address unavailable";
      button.append(address);
      button.addEventListener("click", () => {
        resetRegistryLookup();
        clearRegistryAutofill();
        npi.value = match.npi;
        registryDetails = match.fields;
        applyRegistryDetails();
        registrySearch.open = false;
        registryMessage("NPI selected. Review the practice details before saving.");
        npi.focus();
      });
      row.append(button);
      registryResults.append(row);
    }
    registryResults.hidden = result.matches.length === 0;
    if (registryResults.hidden) {
      registryMessage("No matching practices found. Try a different name or location.");
    } else {
      registryMessage(result.limited
        ? "Choose an NPI or narrow the search by location."
        : "Choose the NPI for this practice location.");
    }
  } catch (error) {
    if (!signal.aborted) registryMessage(error.message);
  }
});

useRegistryDetails.addEventListener("click", () => applyRegistryDetails(true));
for (const field of registryFields) {
  setup.elements[field].addEventListener("input", updateRegistryDetailsButton);
}

function updateLinkFields() {
  linkFields.hidden = connected || mode.value !== "Link existing Company";
  connection.elements.company_id.required = !linkFields.hidden;
  connection.elements.confirmed.required = !linkFields.hidden;
}

function render(record) {
  if (!record || !record.office_name) return;
  practice = record.practice;
  const practices = document.querySelector("#my-practices");
  if (practices) practices.hidden = false;
  resetRegistryLookup();
  autofilled.clear();
  for (const field of ["npi", ...registryFields, "practice_type"]) {
    setup.elements[field].value = record[field] || "";
  }
  connected = Boolean(record.openhr_company);
  connection.hidden = false;
  mode.value = record.connection_mode || "Create Company";
  connection.elements.company_id.value = record.requested_company || "";
  actionLabel.hidden = connected || (
    record.connection_mode === "Create Company" && record.connection_status === "Connection unresolved"
  );
  company.hidden = !connected;
  company.textContent = connected ? record.openhr_company + " · " + record.openhr_site : "";
  connect.hidden = connected;
  connect.textContent = record.connection_status === "Connection unresolved" ? "Retry connection" : "Connect Company";
  updateLinkFields();
  notice.textContent = record.notice || record.connection_status || "";
}

async function run(action) {
  if (busy) return;
  busy = true;
  const buttons = [setup.querySelector('button[type="submit"]'), connect];
  if (review) buttons.push(editDetails, createPractice);
  buttons.forEach(button => { button.disabled = true; });
  notice.textContent = "Working…";
  try {
    const record = await action();
    notice.textContent = "";
    render(record);
  } catch (error) {
    notice.textContent = error.message || "The request could not be completed. Try again.";
  } finally {
    busy = false;
    buttons.forEach(button => { button.disabled = false; });
  }
}

mode.addEventListener("change", updateLinkFields);
setup.addEventListener("submit", event => {
  event.preventDefault();
  if (busy) return;
  resetRegistryLookup();
  const details = Object.fromEntries(new FormData(setup));
  if (review) {
    reviewedDetails = details;
    for (const value of review.querySelectorAll("[data-review-field]")) {
      value.textContent = details[value.dataset.reviewField].trim() || "Not provided";
    }
    showReview(true);
    return;
  }
  void run(() => api("save_setup", {...details, practice}));
});

function showReview(show) {
  setup.hidden = show;
  review.hidden = !show;
  document.querySelector("#setup-progress").hidden = show;
  document.querySelector("#review-progress").hidden = !show;
  notice.textContent = "";
  document.querySelector(show ? "#review-heading" : "#details-heading").focus();
}

if (review) {
  editDetails.addEventListener("click", () => showReview(false));
  createPractice.addEventListener("click", () => {
    void run(async () => {
      const record = await api("save_setup", {...reviewedDetails, setup_id: setupId});
      location.assign(setupId ? "/?" + new URLSearchParams({practice: record.practice}) : "/");
    });
  });
}
connection.addEventListener("submit", event => {
  event.preventDefault();
  void run(() => api("connect_company", {
    mode: mode.value,
    company_id: connection.elements.company_id.value,
    confirmed: connection.elements.confirmed.checked,
    practice,
  }));
});
if (!setupId) void run(() => api("get_setup"));
