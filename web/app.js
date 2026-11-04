"use strict";

const element = (id) => document.getElementById(id);
let snapshot = null;
let traceCursor = "";
let traceQuery = null;
let fetchGeneration = 0;
let noticeTimer;
let signInSession = null;
let signInPoll;

function node(tag, value, className) {
  const item = document.createElement(tag);
  if (value !== undefined) item.textContent = value;
  if (className) item.className = className;
  return item;
}

async function request(path, body) {
  const response = await fetch(path, body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  });
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error ?? `Request failed (${response.status}).`);
  return payload;
}

function notice(message) {
  const box = element("notice");
  clearTimeout(noticeTimer);
  box.textContent = message;
  box.hidden = !message;
  if (message) noticeTimer = setTimeout(() => { box.hidden = true; }, 6500);
}

function stamp(value) {
  if (!value) return "—";
  const date = new Date(typeof value === "number" ? value * 1000 : value.replace(" ", "T") + (/Z$|[+-]\d\d:\d\d$/.test(value) ? "" : "Z"));
  return Number.isNaN(date.valueOf()) ? "—" : date.toLocaleString([], {month:"short",day:"numeric",hour:"numeric",minute:"2-digit"});
}

function accountCard(account) {
  const card = node("article", undefined, "account");
  const top = node("div", undefined, "account-top");
  const title = node("div");
  title.append(node("h3", account.label), node("small", account.provider));
  const state = account.available ? (account.reserve ? "Reserve" : "Ready") : account.status;
  top.append(title, node("span", state, `badge ${account.available && !account.reserve ? "good" : "warn"}`));
  card.append(top);
  const windows = Object.entries(account.quota ?? {}).filter(([, q]) => q.used !== null && q.used !== undefined);
  if (!windows.length) card.append(node("div", "Quota unavailable", "quota-reset"));
  for (const [name, quota] of windows) {
    const row = node("div", undefined, "quota");
    const line = node("div", undefined, "quota-title");
    const remaining = Math.max(0, Math.min(100, 100 - Number(quota.used)));
    line.append(node("span", name), node("strong", `${Math.round(remaining)}% left`));
    const bar = node("progress");
    bar.max = 100;
    bar.value = remaining;
    bar.setAttribute("aria-label", `${name} quota remaining`);
    row.append(line, bar);
    if (quota.reset) row.append(node("span", `Resets ${stamp(quota.reset)}`, "quota-reset"));
    card.append(row);
  }
  const bottom = node("div", undefined, "account-bottom");
  bottom.append(node("small", `${account.models.length} models${account.ultrafast ? " · Ultrafast" : ""}`));
  const button = node("button", account.reserve ? "Make regular" : "Move to reserve", "button");
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await request(`/api/accounts/${account.id}/reserve`, {reserve: !account.reserve});
      notice(`${account.label} moved to ${account.reserve ? "the regular pool" : "reserve"}.`);
      setTimeout(refresh, 1200);
    } catch (error) { notice(error.message); }
    finally { button.disabled = false; }
  });
  bottom.append(button);
  if (["codex", "claude"].includes(account.provider)) {
    const login = node("button", "Reauthenticate…", "button");
    login.addEventListener("click", () => openSignIn(account));
    bottom.append(login);
  }
  card.append(bottom);
  return card;
}

function showPool(data) {
  element("active-count").textContent = data.accounts.filter(a => a.available).length;
  element("reserve-count").textContent = data.accounts.filter(a => a.reserve).length;
  const order = [...data.accounts].sort((a,b) => Number(a.reserve) - Number(b.reserve) || a.provider.localeCompare(b.provider) || a.label.localeCompare(b.label));
  element("accounts").replaceChildren(...order.map(accountCard));
  element("pool-updated").textContent = `Inventory refreshed ${stamp(data.updated_at)}`;
  element("storage-state").textContent = data.trace_storage_ok ? `ClickHouse ready · Last trace ${stamp(data.last_trace_import)}` : "Trace storage unavailable";
}

function showModels() {
  if (!snapshot) return;
  const term = element("model-filter").value.toLowerCase().trim();
  const rows = [];
  for (const [provider, models] of Object.entries(snapshot.models)) {
    for (const model of models) {
      const id = model.slug ?? model.id;
      if (!id) continue;
      const accounts = snapshot.accounts.filter(account => account.provider === provider && account.available && account.models.includes(id));
      if (![id, provider, ...accounts.map(a => a.label)].join(" ").toLowerCase().includes(term)) continue;
      const ultrafast = accounts.some(a => a.ultrafast) && snapshot.ultrafast_models.includes(id);
      const fast = (model.service_tiers ?? []).some(tier => tier.id === "priority");
      const speed = ultrafast ? "Ultrafast" : fast ? "Fast" : "Standard";
      const row = node("tr", undefined, model.enabled ? "" : "model-disabled");
      const availability = node("td");
      const toggle = node("input");
      toggle.type = "checkbox";
      toggle.checked = model.enabled;
      toggle.setAttribute("role", "switch");
      toggle.setAttribute("aria-label", `Enable ${model.display_name || id} on all devices`);
      toggle.addEventListener("change", async () => {
        toggle.disabled = true;
        try {
          await request("/api/models", {provider, id, enabled: toggle.checked, revision: snapshot.model_revision});
          notice(`${model.display_name || id} ${toggle.checked ? "enabled" : "disabled"} on the shared proxy.`);
          await refresh();
        } catch (error) {
          toggle.checked = model.enabled;
          notice(error.message);
          await refresh();
        } finally { toggle.disabled = false; }
      });
      availability.append(toggle);
      const name = node("td");
      name.append(node("strong", model.display_name || id), node("small", id, "model-id"));
      row.append(availability, name);
      for (const value of [provider, (model.enabled ? accounts.map(a => a.label).join(", ") || "No ready account" : "Disabled globally"), speed]) row.append(node("td", value));
      rows.push(row);
    }
  }
  element("model-rows").replaceChildren(...rows);
  const all = Object.values(snapshot.models).flat();
  element("model-count").textContent = `${all.filter(model => model.enabled).length} of ${all.length} enabled`;
  element("catalog-time").textContent = `Last upstream catalog refresh ${stamp(snapshot.last_catalog_refresh)}`;
}

async function refresh() {
  try {
    const data = await request("/api/status");
    snapshot = data;
    const health = element("health");
    health.className = `badge ${data.proxy_ok ? "good" : "warn"}`;
    health.replaceChildren(node("span", undefined, "dot"), document.createTextNode(data.proxy_ok ? "Mini online" : "Proxy unavailable"));
    showPool(data);
    showModels();
    if (data.trace_storage_ok) {
      const stats = await request("/api/stats");
      element("request-count").textContent = stats.requests;
      element("error-count").textContent = stats.errors;
    }
  } catch (error) { notice(error.message); }
}

async function showDetail(row) {
  const modal = element("detail");
  element("detail-title").textContent = row.model || row.path;
  element("detail-meta").textContent = `${stamp(row.started_at)} · HTTP ${row.status} · ${row.downstream_transport || "HTTP"}`;
  element("trace-body").textContent = "Loading trace…";
  modal.showModal();
  try {
    const trace = await request(`/api/traces/${encodeURIComponent(row.trace_id)}`);
    element("trace-body").textContent = trace.trace;
  } catch (error) { element("trace-body").textContent = error.message; }
}

async function loadTraces(append) {
  const generation = ++fetchGeneration;
  if (!append || !traceQuery) {
    traceCursor = "";
    traceQuery = {provider: element("trace-provider").value, tier: element("trace-tier").value, model: element("trace-model").value.trim()};
  }
  const more = element("more");
  more.disabled = true;
  try {
    const query = new URLSearchParams({...traceQuery, before: traceCursor});
    const traces = await request(`/api/traces?${query}`);
    if (generation !== fetchGeneration) return;
    const target = element("trace-rows");
    if (!append) target.replaceChildren();
    for (const trace of traces) {
      const row = node("tr");
      const link = node("button", trace.model || trace.path, "table-link");
      link.addEventListener("click", () => showDetail(trace));
      const model = node("td");
      model.append(link);
      row.append(node("td", stamp(trace.started_at)), model, node("td", trace.account || "—"),
        node("td", trace.status || "—", trace.status >= 400 ? "failed" : undefined),
        node("td", `${trace.requested_tier || "—"} → ${trace.response_tier || trace.effective_tier || "—"}`),
        node("td", trace.downstream_transport || "—"));
      target.append(row);
    }
    if (traces.length) traceCursor = traces.at(-1).trace_id;
    if (!append && !traces.length) {
      const row = node("tr");
      const cell = node("td", "No matching traces.");
      cell.colSpan = 6;
      row.append(cell);
      target.append(row);
    }
    more.hidden = traces.length < 50;
  } catch (error) { notice(error.message); }
  finally { if (generation === fetchGeneration) more.disabled = false; }
}

const pages = {
  pool: ["Account pool", "Check seats, quota windows, and which accounts are in reserve."],
  models: ["Model catalog", "Choose which models your connected apps can use."],
  traces: ["Request traces", "Inspect the request path, account, speed tier, and full captured payloads."],
};

function selectPage(page) {
  if (!pages[page]) page = "pool";
  for (const name of Object.keys(pages)) element(name).hidden = name !== page;
  for (const button of document.querySelectorAll("nav button")) {
    if (button.dataset.page === page) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  [element("page-title").textContent, element("page-subtitle").textContent] = pages[page];
  if (page === "traces") loadTraces(false);
}
for (const button of document.querySelectorAll("nav button")) button.addEventListener("click", () => {
  location.hash = button.dataset.page;
});
window.addEventListener("hashchange", () => selectPage(location.hash.slice(1)));
element("model-filter").addEventListener("input", showModels);
element("apply-filters").addEventListener("click", () => loadTraces(false));
element("more").addEventListener("click", () => loadTraces(true));
element("close-detail").addEventListener("click", () => element("detail").close());
element("refresh").addEventListener("click", async () => {
  try {
    await request("/api/refresh", {});
    notice("Model catalog refresh queued.");
    setTimeout(refresh, 2500);
  } catch (error) { notice(error.message); }
});
refresh();
setInterval(refresh, 15000);
selectPage(location.hash.slice(1));

function openSignIn(account) {
  const adding = !account.id;
  element("signin-title").textContent = `${adding ? "Add" : "Reauthenticate"} ${account.label}`;
  const action = adding ? "add" : "reauth";
  const parameters = adding ? {provider: account.provider, label: account.label} : {account: account.id};
  element("signin-native").href = `poolpilot://${action}?${new URLSearchParams({hub: location.origin, ...parameters})}`;
  element("signin-native").hidden = false;
  element("signin-browser").hidden = false;
  element("signin-browser").onclick = () => startBrowserSignIn(account);
  element("signin-manual").hidden = true;
  element("signin-state").textContent = "Open PoolPilot for automatic sign-in on this computer. Your proxy host saves the account credential.";
  element("signin").showModal();
}

async function startBrowserSignIn(account) {
  element("signin-browser").disabled = true;
  element("close-signin").disabled = true;
  try {
    signInSession = account.id ? await request(`/api/accounts/${account.id}/reauth`, {}) :
      await request("/api/accounts/add", {provider: account.provider, label: account.label});
    element("signin-native").hidden = true;
    element("signin-browser").hidden = true;
    element("signin-link").href = signInSession.url;
    element("signin-manual").hidden = false;
    element("signin-callback").value = "";
    element("signin-state").textContent = `${account.id ? "Sign in with the original account and workspace." : "Sign in to the account you want to add."} Paste the final localhost callback URL below, including when the browser says it cannot connect.`;
    signInPoll = setInterval(pollSignIn, 2000);
  } catch (error) { element("signin-state").textContent = error.message; }
  finally {
    element("signin-browser").disabled = false;
    element("close-signin").disabled = false;
  }
}

async function pollSignIn() {
  const session = signInSession;
  if (!session) return;
  try {
    const state = await request(`/api/reauth/${session.id}`);
    if (signInSession !== session || state.status === "wait") return;
    clearInterval(signInPoll);
    element("signin-manual").hidden = true;
    element("signin-state").textContent = state.status === "ok" ? "Account saved and active on the proxy host." :
      state.status === "expired" ? "Sign-in expired. Close this window and try again." :
      "Sign-in could not be verified. Close this window and try again.";
    signInSession = null;
    refresh();
  } catch (error) {
    if (signInSession === session) element("signin-state").textContent = error.message;
  }
}

element("signin-submit").addEventListener("click", async () => {
  const session = signInSession;
  if (!session) return;
  const button = element("signin-submit");
  button.disabled = true;
  try {
    await request(`/api/reauth/${session.id}/callback`, {redirect_url: element("signin-callback").value.trim()});
    if (signInSession !== session) return;
    element("signin-callback").value = "";
    element("signin-state").textContent = "Completing sign-in on the proxy host…";
    await pollSignIn();
  } catch (error) {
    if (signInSession === session) element("signin-state").textContent = error.message;
  } finally { button.disabled = false; }
});

element("close-signin").addEventListener("click", () => element("signin").close());
element("signin").addEventListener("cancel", (event) => {
  if (element("signin-browser").disabled) event.preventDefault();
});
element("signin").addEventListener("close", async () => {
  clearInterval(signInPoll);
  element("signin-link").removeAttribute("href");
  element("signin-callback").value = "";
  if (signInSession) {
    const id = signInSession.id;
    signInSession = null;
    try { await request(`/api/reauth/${id}/cancel`, {}); }
    catch (error) { notice(error.message); }
  }
});

element("add-account").addEventListener("click", () => element("add").showModal());
element("close-add").addEventListener("click", () => element("add").close());
element("add-form").addEventListener("submit", event => {
  event.preventDefault();
  const label = element("add-label").value.trim();
  if (!label) return;
  element("add").close();
  openSignIn({provider: element("add-provider").value, label});
});
