"use strict";

const element = (id) => document.getElementById(id);
let snapshot = null;
let traceCursor = "";
let traceQuery = null;
let fetchGeneration = 0;
let noticeTimer;
let signInSession = null;
let signInPoll;
let signInGeneration = 0;
let signInQueue = Promise.resolve();
let signInAccount = null;
let refreshGeneration = 0;
let detailGeneration = 0;
let historyGeneration = 0;
let historyCursor = 0;
let historyQuery = "";
let historyAccountsKey = "";
let historyPaged = false;

function node(tag, value, className) {
  const item = document.createElement(tag);
  if (value !== undefined) item.textContent = value;
  if (className) item.className = className;
  return item;
}

async function request(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  };
  const response = await fetch(path, {...options, signal: AbortSignal.timeout(15000)});
  const payload = await response.json();
  if (!response.ok) {
    const error = new Error(payload.error ?? `Request failed (${response.status}).`);
    error.status = response.status;
    throw error;
  }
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
  const card = node("article", undefined, `account${account.requires_sign_in ? " needs-signin" : ""}`);
  const top = node("div", undefined, "account-top");
  const title = node("div");
  title.append(node("h3", account.label), node("small", account.provider));
  const state = account.available ? (account.reserve ? "Reserve" : "Ready") : account.status;
  top.append(title, node("span", state, `badge ${account.available && !account.reserve ? "good" : "warn"}`));
  card.append(top);
  const windows = Object.entries(account.quota ?? {}).filter(([, quota]) => quota.used !== null && quota.used !== undefined);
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
  if (!windows.length) card.append(node("div", "Quota unavailable", "quota-reset"));
  const auth = account.auth ?? {};
  const details = node("div", undefined, "account-auth");
  if (account.requires_sign_in) details.append(node("span", "Sign in to return this account to the pool.", "attention"));
  else if (auth.access_token_expires_at) details.append(node("span", `Access token expires ${stamp(auth.access_token_expires_at)}`));
  if (auth.last_sign_in_at) details.append(node("span", `Last sign-in ${stamp(auth.last_sign_in_at)}`));
  if (["codex", "claude"].includes(account.provider)) {
    details.append(node("span", `${auth.reauth_count_30d || 0} reauthentications recorded · 30 days`));
  }
  const ultrafastNote = {catalog: "Ultrafast detected from the account catalog", plan: "Ultrafast included in plan", operator: "Ultrafast set by operator"}[account.ultrafast_source];
  details.append(node("span", `${account.models.length} available models${account.ultrafast && ultrafastNote ? ` · ${ultrafastNote}` : ""}`));
  card.append(details);
  const actions = node("div", undefined, "account-actions");
  if (["codex", "claude"].includes(account.provider)) {
    const login = node("button", "Reauthenticate", `button${account.requires_sign_in ? " primary" : ""}`);
    login.id = `account-${account.id}-signin`;
    login.addEventListener("click", () => openSignIn(account));
    actions.append(login);
    const history = node("button", "History", "button quiet");
    history.id = `account-${account.id}-history`;
    history.setAttribute("aria-label", `Sign-in history for ${account.label}`);
    history.addEventListener("click", () => {
      element("history-account").value = account.id;
      location.hash = "signins";
    });
    actions.append(history);
  }
  const reserve = node("button", account.reserve ? "In reserve" : "Reserve", "button quiet reserve-toggle");
  reserve.id = `account-${account.id}-reserve`;
  reserve.setAttribute("aria-pressed", String(account.reserve));
  reserve.title = account.reserve ? "Move to the regular pool" : "Move to the reserve pool";
  reserve.addEventListener("click", async () => {
    reserve.disabled = true;
    try {
      await request(`/api/accounts/${account.id}/reserve`, {reserve: !account.reserve});
      notice(`${account.label} moved to ${account.reserve ? "the regular pool" : "reserve"}.`);
      setTimeout(refresh, 1200);
    } catch (error) { notice(error.message); }
    finally { reserve.disabled = false; }
  });
  actions.append(reserve);
  card.append(actions);
  return card;
}

function showPool(data) {
  element("active-count").textContent = data.accounts.filter(a => a.available).length;
  element("reserve-count").textContent = data.accounts.filter(a => a.reserve).length;
  const focusId = document.activeElement?.id;
  const order = [...data.accounts].sort((a,b) => Number(Boolean(b.requires_sign_in)) - Number(Boolean(a.requires_sign_in)) || Number(a.reserve) - Number(b.reserve) || a.provider.localeCompare(b.provider) || a.label.localeCompare(b.label));
  element("accounts").replaceChildren(...order.map(accountCard));
  if (focusId?.startsWith("account-")) element(focusId)?.focus({preventScroll:true});
  element("pool-updated").textContent = `Inventory refreshed ${stamp(data.updated_at)}`;
  element("storage-state").textContent = data.trace_storage_ok ? `ClickHouse ready · Last trace ${stamp(data.last_trace_import)}` : "Trace storage unavailable";
}

function showModels() {
  if (!snapshot) return;
  const focusId = document.activeElement?.id;
  const term = element("model-filter").value.toLowerCase().trim();
  const rows = [];
  for (const [provider, models] of Object.entries(snapshot.models)) {
    for (const model of models) {
      const id = model.slug ?? model.id;
      if (!id) continue;
      const accounts = snapshot.accounts.filter(account => account.provider === provider && account.available && account.models.includes(id));
      if (![id, provider, ...accounts.map(a => a.label)].join(" ").toLowerCase().includes(term)) continue;
      const ultrafast = snapshot.accounts.some(a => a.provider === provider && a.enabled && (a.ultrafast_models ?? []).includes(id));
      const fast = (model.service_tiers ?? []).some(tier => tier.id === "priority");
      const speed = ultrafast ? "Ultrafast" : fast ? "Fast" : "Standard";
      const row = node("tr", undefined, model.enabled ? "" : "model-disabled");
      const availability = node("td");
      const toggle = node("input");
      toggle.type = "checkbox";
      toggle.id = `model-${provider}-${id}`;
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
  if (focusId?.startsWith("model-")) element(focusId)?.focus({preventScroll:true});
  const all = Object.values(snapshot.models).flat();
  element("model-count").textContent = `${all.filter(model => model.enabled).length} of ${all.length} enabled`;
  element("catalog-time").textContent = `Last upstream catalog refresh ${stamp(snapshot.last_catalog_refresh)}`;
}

async function refresh() {
  const generation = ++refreshGeneration;
  try {
    const data = await request("/api/status");
    if (generation !== refreshGeneration) return;
    snapshot = data;
    const health = element("health");
    health.className = `badge ${data.proxy_ok ? "good" : "warn"}`;
    health.replaceChildren(node("span", undefined, "dot"), document.createTextNode(data.proxy_ok ? "Mini online" : "Proxy unavailable"));
    showPool(data);
    showModels();
    showHistoryAccounts(data);
    if (location.hash === "#signins" && !historyPaged) loadHistory(false);
    if (data.trace_storage_ok) {
      const stats = await request("/api/stats");
      if (generation !== refreshGeneration) return;
      element("request-count").textContent = stats.requests;
      element("error-count").textContent = stats.errors;
    } else {
      element("request-count").textContent = "—";
      element("error-count").textContent = "—";
    }
  } catch (error) {
    if (generation !== refreshGeneration) return;
    element("health").className = "badge warn";
    element("health").textContent = "Connection lost";
    notice(error.message);
  }
}

async function showDetail(row) {
  const generation = ++detailGeneration;
  const modal = element("detail");
  element("detail-title").textContent = row.model || row.path;
  element("detail-meta").textContent = `${stamp(row.started_at)} · HTTP ${row.status} · ${row.downstream_transport || "HTTP"}`;
  element("trace-body").textContent = "Loading trace…";
  modal.showModal();
  try {
    const trace = await request(`/api/traces/${encodeURIComponent(row.trace_id)}`);
    if (modal.open && generation === detailGeneration) element("trace-body").textContent = trace.trace;
  } catch (error) {
    if (modal.open && generation === detailGeneration) element("trace-body").textContent = error.message;
  }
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
      row.append(node("td", stamp(trace.started_at)), model, node("td", trace.account_label || trace.account || "—"),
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
  signins: ["Sign-in history", "Track reauthentication, automatic token renewal, and accounts that need attention."],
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
  element("refresh").hidden = page !== "models";
  if (page === "traces") loadTraces(false);
  if (page === "signins") loadHistory(false);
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

function queueSignIn(operation) {
  const pending = signInQueue.catch(() => {}).then(operation);
  signInQueue = pending.catch(() => {});
  return pending;
}

async function openSignIn(account) {
  const generation = ++signInGeneration;
  signInAccount = account;
  signInSession = null;
  clearInterval(signInPoll);
  const dialog = element("signin");
  element("signin-title").textContent = `${account.id ? "Reconnect" : "Add"} ${account.label}`;
  element("signin-native").hidden = true;
  element("signin-browser").hidden = true;
  element("signin-manual").hidden = true;
  element("signin-retry").hidden = true;
  element("signin-close").textContent = "Cancel sign-in";
  element("signin-expiry").textContent = "";
  signInStage("preparing", "Preparing a secure sign-in…");
  if (!dialog.open) dialog.showModal();
  try {
    await queueSignIn(async () => {
      if (generation !== signInGeneration || !dialog.open) return;
      const session = account.id ? await request(`/api/accounts/${account.id}/reauth`, {}) :
        await request("/api/accounts/add", {provider: account.provider, label: account.label});
      if (generation !== signInGeneration || !dialog.open) {
        await request(`/api/reauth/${session.id}/cancel`, {});
        return;
      }
      signInSession = {...session, deadline: Date.now() / 1000 + (session.expires_in ?? session.expires_at - Date.now() / 1000)};
      const action = account.id ? "reauth" : "add";
      const parameters = {hub: location.origin, session: session.id, provider: session.provider, label: account.label};
      if (account.id) parameters.account = account.id;
      element("signin-native").href = `poolpilot://${action}?${new URLSearchParams(parameters)}`;
      element("signin-native").hidden = false;
      element("signin-browser").hidden = false;
      element("signin-link").href = session.url;
      element("signin-callback").value = "";
      signInStage("ready", "Continue in PoolPilot to sign in with your usual browser. This window confirms when the account is ready.");
      updateSignInExpiry();
      signInPoll = setInterval(pollSignIn, 1500);
      element("signin-native").focus({preventScroll:true});
    });
  } catch (error) {
    if (generation !== signInGeneration) return;
    signInStage("error", error.message);
    element("signin-retry").hidden = false;
    element("signin-close").textContent = "Close";
  }
}

function signInStage(stage, message) {
  element("signin").dataset.stage = stage;
  element("signin-state").textContent = message;
  const current = stage === "verifying" ? 2 : stage === "waiting" ? 1 : stage === "complete" ? 3 : 0;
  ["signin-step-open", "signin-step-provider", "signin-step-verify"].forEach((id, index) => {
    const step = element(id);
    step.dataset.state = index < current ? "done" : index === current ? "current" : "upcoming";
    step.querySelector("span").textContent = index < current ? "✓" : String(index + 1);
    if (index === current) step.setAttribute("aria-current", "step");
    else step.removeAttribute("aria-current");
  });
}

function updateSignInExpiry() {
  if (!signInSession) return;
  const seconds = Math.max(0, Math.ceil((signInSession.deadline ?? signInSession.expires_at) - Date.now() / 1000));
  element("signin-expiry").textContent = `Sign-in window · ${Math.floor(seconds / 60)}m ${seconds % 60}s left`;
}

function startBrowserSignIn(reason) {
  if (!signInSession) return;
  signInSession.nativeOpenedAt = null;
  element("signin-manual").hidden = false;
  element("signin-browser").hidden = true;
  const prefix = typeof reason === "string" ? `${reason} ` : "";
  signInStage("waiting", `${prefix}Open provider sign-in below. After signing in, copy the final localhost address from your browser and paste it here. The page itself may fail to load; that is expected.`);
  element("signin-link").focus({preventScroll:true});
}

const nativeFailures = {
  port_busy: "PoolPilot could not receive the sign-in because its callback port is in use, often by another sign-in such as codex login.",
  helper_busy: "PoolPilot is already handling another sign-in.",
};
const signInFailures = {
  wrong_account: "The provider signed in a different account or workspace. Sign out of the provider in your browser or use a private window, then try again.",
  provider_declined: "The provider sign-in was declined or cancelled.",
  not_saved: "The proxy received the sign-in but could not save the account. Try again.",
  proxy_rejected: "The proxy rejected this sign-in. Try again.",
};

async function pollSignIn() {
  const session = signInSession;
  if (!session || session.polling) return;
  session.polling = true;
  updateSignInExpiry();
  try {
    const state = await request(`/api/reauth/${session.id}`);
    if (signInSession !== session) return;
    if (state.expires_in !== undefined) session.deadline = Date.now() / 1000 + state.expires_in;
    session.callbackReceived = state.callback_received;
    if (state.status === "wait") {
      if (state.callback_received) signInStage("verifying", "Sign-in received. Verifying the saved account on the proxy host…");
      else if (state.native_attached) {
        session.nativeOpenedAt = null;
        signInStage("waiting", "PoolPilot is open. Finish sign-in in your browser. This window will update automatically.");
      } else if (state.native_error && session.nativeOpenedAt) {
        startBrowserSignIn(nativeFailures[state.native_error] || "PoolPilot could not take this sign-in.");
      } else if (session.nativeOpenedAt && Date.now() - session.nativeOpenedAt > 6000) {
        startBrowserSignIn("PoolPilot did not open on this device.");
      }
      return;
    }
    clearInterval(signInPoll);
    element("signin-native").hidden = true;
    element("signin-browser").hidden = true;
    element("signin-manual").hidden = true;
    element("signin-expiry").textContent = "";
    element("signin-close").textContent = "Done";
    if (state.status === "ok" && state.duplicate) {
      signInStage("complete", `This account is already in the pool as ${state.label}. Its sign-in was refreshed, and no new account was added.`);
    } else if (state.status === "ok") {
      signInStage("complete", `${state.label || signInAccount.label} is ready on all your connected devices.`);
    } else {
      const message = {expired: "This sign-in window expired. Try again to open a fresh link.",
        cancelled: "Sign-in was cancelled.", error: signInFailures[state.reason] || "The proxy could not confirm this sign-in. Try again."};
      signInStage("error", message[state.status] || "Sign-in could not finish. Try again.");
      element("signin-retry").hidden = false;
    }
    signInSession = null;
    element(state.status === "ok" ? "signin-close" : "signin-retry").focus({preventScroll:true});
    refresh();
  } catch (error) {
    if (signInSession !== session) return;
    if ([403, 404, 410].includes(error.status)) {
      clearInterval(signInPoll);
      signInSession = null;
      element("signin-native").hidden = true;
      element("signin-browser").hidden = true;
      element("signin-manual").hidden = true;
      element("signin-expiry").textContent = "";
      element("signin-retry").hidden = false;
      element("signin-close").textContent = "Close";
      signInStage("error", "This sign-in session is no longer available. Try again to open a fresh sign-in.");
      element("signin-retry").focus({preventScroll:true});
    } else {
      element("signin-state").textContent = `${error.message} Retrying…`;
    }
  } finally { session.polling = false; }
}

element("signin-native").addEventListener("click", () => {
  if (signInSession) signInSession.nativeOpenedAt = Date.now();
  signInStage("waiting", "Opening PoolPilot… Finish sign-in in your browser.");
});
element("signin-browser").addEventListener("click", () => startBrowserSignIn());
element("signin-retry").addEventListener("click", () => openSignIn(signInAccount));
element("signin-submit").addEventListener("click", async () => {
  const session = signInSession;
  if (!session) return;
  const button = element("signin-submit");
  button.disabled = true;
  try {
    await request(`/api/reauth/${session.id}/callback`, {redirect_url: element("signin-callback").value.trim()});
    if (signInSession !== session) return;
    element("signin-callback").value = "";
    signInStage("verifying", "Verifying your account on the proxy host…");
    await pollSignIn();
  } catch (error) {
    if (signInSession === session) element("signin-state").textContent = error.message;
  } finally { button.disabled = false; }
});
element("signin-close").addEventListener("click", () => element("signin").close());
element("signin").addEventListener("close", async () => {
  ++signInGeneration;
  clearInterval(signInPoll);
  element("signin-native").removeAttribute("href");
  element("signin-link").removeAttribute("href");
  element("signin-callback").value = "";
  const session = signInSession;
  signInSession = null;
  if (session?.callbackReceived) {
    // The provider already answered; the proxy finishes saving without this window.
    notice("Sign-in is finishing on the proxy host. The account list will update when it is ready.");
  } else if (session) {
    try { await queueSignIn(() => request(`/api/reauth/${session.id}/cancel`, {})); }
    catch (error) { notice(error.message); }
  }
  refresh();
});
element("add-account").addEventListener("click", () => {
  element("add-label").value = "";
  element("add").showModal();
  element("add-label").focus();
});
element("close-add").addEventListener("click", () => element("add").close());
element("add-form").addEventListener("submit", event => {
  event.preventDefault();
  const label = element("add-label").value.trim();
  if (!label) return;
  element("add").close();
  openSignIn({provider: element("add-provider").value, label});
});

function showHistoryAccounts(data) {
  const accounts = data.accounts.filter(account => ["codex", "claude"].includes(account.provider));
  const key = JSON.stringify(accounts.map(account => [account.id, account.label]));
  if (key !== historyAccountsKey) {
    const select = element("history-account");
    const selected = select.value;
    select.replaceChildren(new Option("All accounts", ""), ...accounts.map(account => new Option(account.label, account.id)));
    select.value = accounts.some(account => account.id === selected) ? selected : "";
    historyAccountsKey = key;
  }
  element("auth-tracking").textContent = `Tracking began ${stamp(data.auth_tracking_started_at)}. Access tokens can renew automatically. “Reauthentication needed” means the proxy requires your sign-in.`;
  element("reauth-count").textContent = accounts.reduce((total, account) => total + (account.auth?.reauth_count_30d || 0), 0);
  element("signin-needed-count").textContent = accounts.filter(account => account.requires_sign_in).length;
}

function historyEvent(event) {
  const labels = {started: event.action === "add" ? "Account sign-in started" : "Reauthentication started",
    completed: event.action === "add" ? "Account added" : "Reauthenticated",
    native_opened: "Opened in PoolPilot", callback_received: "Provider sign-in received",
    cancelled: "Cancelled", expired: "Sign-in window expired", failed: "Sign-in failed",
    interrupted: "Interrupted by a restart", observed: "Account first observed",
    token_expiry_updated: "Token expiry reported", access_token_expired: "Access token expired",
    token_refreshed: "Token refresh reported", sign_in_required: "Reauthentication needed",
    sign_in_restored: "Account ready again"};
  return labels[event.event] || event.event;
}

async function loadHistory(append) {
  historyPaged = Boolean(append);
  const generation = ++historyGeneration;
  if (!append) {
    historyCursor = 0;
    historyQuery = element("history-account").value;
  }
  const button = element("history-more");
  button.disabled = true;
  try {
    const events = await request(`/api/auth/history?${new URLSearchParams({account: historyQuery, before: historyCursor})}`);
    if (generation !== historyGeneration) return;
    const target = element("history-rows");
    if (!append) target.replaceChildren();
    for (const event of events) {
      const row = node("tr");
      const source = {native:"Mac app", menu:"Mac menu", web:"Web UI", proxy:"Proxy"}[event.source] || "Proxy";
      const description = node("td");
      description.append(node("strong", historyEvent(event)));
      if (event.expires_at && !["access_token_expired", "interrupted"].includes(event.event)) {
        const kind = event.action === "observation" ? "Access token expiry" : "Sign-in window expiry";
        description.append(node("small", `${kind} ${stamp(event.expires_at)}`, "model-id"));
      }
      if (Math.abs(event.observed_at - event.occurred_at) > 30) {
        description.append(node("small", `Observed ${stamp(event.observed_at)}`, "model-id"));
      }
      row.append(node("td", stamp(event.occurred_at)), node("td", event.label), description, node("td", source));
      target.append(row);
    }
    if (events.length) historyCursor = events.at(-1).id;
    if (!append && !events.length) {
      const row = node("tr");
      const cell = node("td", "No sign-in events recorded yet.");
      cell.colSpan = 4;
      row.append(cell);
      target.append(row);
    }
    button.hidden = events.length < 50;
  } catch (error) { notice(error.message); }
  finally { if (generation === historyGeneration) button.disabled = false; }
}

element("history-account").addEventListener("change", () => loadHistory(false));
element("history-refresh").addEventListener("click", () => loadHistory(false));
element("history-more").addEventListener("click", () => loadHistory(true));
