"use strict";

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const element = (id) => document.getElementById(id);
const SVG_NS = "http://www.w3.org/2000/svg";

let snapshot = null;
const traffic = {"1h": null, "24h": null};
let routingWindow = "1h";
let routingFailed = false;
let routingFailedSince = null;
let hubDeviceName = "";
let selectedAccount = null;
let connectionLost = false;
let lastUpdated = 0;
let stats = null;
let refreshGeneration = 0;
const notices = new Map();
let signInSession = null;
let signInPoll;
let signInGeneration = 0;
let signInQueue = Promise.resolve();
let signInAccount = null;
let traceCursor = "";
let traceQuery = null;
let tracePages = 0;
let traceGeneration = 0;
let traceFilterTimer = null;
let traceLive = true;
let traceProvider = "";
let selectedTrace = null;
let detailGeneration = 0;
let detailReturnFocus = null;
let traceLinkGeneration = 0;
let historyGeneration = 0;
let historyCursor = 0;
let historyQuery = "";
let historyPaged = false;
let historyTokens = false;
let timelineEvents = null;
let timelineLoadedAt = 0;
let timelineRevision = 0;
const MAX_NOTICES = 10;
const ACTIVITY_CACHE_MAX = 20;
const VIRTUAL_WINDOW = 110;
const VIRTUAL_MARGIN = 15;
let traceItems = [];
const traceVirtual = {targetId: "trace-rows", cols: 7, rowHeight: 40, measuredHeight: false, start: 0, end: 0, rendered: false};
let historyItems = [];
const historyVirtual = {targetId: "history-rows", cols: 5, rowHeight: 44, measuredHeight: false, start: 0, end: 0, rendered: false};
let virtualFrame = 0;
let detailRaw = "";
const detailSections = new Map();
const detailCopyTimers = new Set();
const MODEL_PREFERENCES_KEY = "poolpilot.models.preferences";

function loadModelPreferences() {
  const fallback = {show: "all", filter: ""};
  try {
    const storage = globalThis.localStorage;
    const saved = storage ? JSON.parse(storage.getItem(MODEL_PREFERENCES_KEY) || "null") : null;
    return {
      show: ["all", "on", "off"].includes(saved?.show) ? saved.show : fallback.show,
      filter: typeof saved?.filter === "string" ? saved.filter : fallback.filter,
    };
  } catch { return fallback; }
}

function saveModelPreferences() {
  try { globalThis.localStorage?.setItem(MODEL_PREFERENCES_KEY, JSON.stringify({show: modelView.show, filter: modelView.filter})); }
  catch {}
}

// `kept`: models switched under the On or Off filter stay listed until the filter changes, so a row never vanishes under the pointer.
const modelView = {...loadModelPreferences(), scroll: new Map(), fallback: null, kept: new Set()};
const activityCache = new Map();
let resetArmed = null; // {id, kind, until}: a reset button asks once more before it spends a credit
let resetBusy = null;
const pendingReserve = new Map(); // account id -> reserve, shown while the move is on its way to the hub
const pendingPause = new Map(); // account id -> paused, shown while the change is on its way to the hub
const pendingModels = new Map(); // "provider/id" -> enabled, shown while the switch is on its way to the hub
let modelQueue = Promise.resolve(); // model toggles run one at a time, each with the revision the last one returned
let settling = 0;
let inspectorModelsOpen = false;
let inspectorMoreOpen = false; // the inspector's More menu // the inspector's model list stays open across the 15-second re-render

function h(tag, props, ...children) {
  const item = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") item.className = value;
    else if (key === "text") item.textContent = value;
    else if (key === "dataset") Object.assign(item.dataset, value);
    else if (key === "vars") for (const [name, setting] of Object.entries(value)) item.style.setProperty(name, setting);
    else if (key.startsWith("on")) item.addEventListener(key.slice(2), value);
    else item.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    item.append(child instanceof Node ? child : String(child));
  }
  return item;
}

function svg(tag, attributes) {
  const item = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attributes || {})) item.setAttribute(key, value);
  return item;
}

function icon(name, className = "i sm") {
  const item = svg("svg", {class: className, "aria-hidden": "true"});
  item.append(svg("use", {href: `#i-${name}`}));
  return item;
}

async function request(path, body, timeout = 15000) {
  const options = body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  };
  let response, text;
  try {
    response = await fetch(path, {...options, cache: "no-store", signal: AbortSignal.timeout(timeout)});
    text = await response.text();
  } catch (error) {
    if (error.name === "TimeoutError" || error.name === "AbortError") {
      throw new Error(body === undefined ? "The hub took too long to respond. Try again."
        : "The action timed out. It may still finish on the hub. Check its status before trying again.");
    }
    throw new Error("Can't reach the hub. Check your connection and Tailscale, then try again.");
  }
  let payload;
  try { payload = JSON.parse(text); } catch { payload = null; }
  if (!response.ok) {
    const fallback = [401, 403].includes(response.status) ? "Open PoolPilot from an authorized Tailscale device."
      : [502, 503, 504].includes(response.status) ? `The hub is temporarily unavailable (${response.status}). Try again shortly.`
        : `Request failed (${response.status}). Try again.`;
    const error = new Error(typeof payload?.error === "string" && payload.error.trim() ? payload.error : fallback);
    error.status = response.status;
    throw error;
  }
  if (!payload || typeof payload !== "object") {
    throw new Error(text.trim() ? "The hub returned an unexpected response. Reload the page and try again."
      : "The hub returned an empty response. Try again shortly.");
  }
  return payload;
}

function notice(message, tone = "info") {
  if (message instanceof Error) { tone = "error"; message = message.message; }
  if (!message || notices.has(message)) return;
  const box = element("notice");
  while (notices.size >= MAX_NOTICES) {
    let evictKey;
    for (const [key, existing] of notices) {
      if (existing._tone !== "error") { evictKey = key; break; }
    }
    if (evictKey === undefined) evictKey = notices.keys().next().value;
    const oldestItem = notices.get(evictKey);
    if (oldestItem?._dismiss) oldestItem._dismiss();
    else { notices.delete(evictKey); oldestItem?.remove?.(); }
  }
  let timer;
  let hovered = false;
  const dismiss = () => {
    clearTimeout(timer);
    notices.delete(message);
    item.remove();
    if (!notices.size) box.hidden = true;
  };
  const item = h("div", {class: `toast ${tone}`, role: tone === "error" ? "alert" : "status", "aria-atomic": "true"},
    h("span", {text: message}), h("button", {class: "toast-close", type: "button", "aria-label": "Dismiss notification", onclick: dismiss}, icon("x")));
  item._dismiss = dismiss;
  item._tone = tone;
  const expire = () => {
    clearTimeout(timer);
    if (tone !== "error" && !hovered && !item.contains(document.activeElement)) timer = setTimeout(dismiss, tone === "success" ? 4500 : 10000);
  };
  item.addEventListener("pointerenter", () => { hovered = true; clearTimeout(timer); });
  item.addEventListener("pointerleave", () => { hovered = false; expire(); });
  item.addEventListener("focusin", () => clearTimeout(timer));
  item.addEventListener("focusout", expire);
  notices.set(message, item);
  box.hidden = false;
  box.append(item);
  expire();
}

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const clamp = (value) => Math.max(0, Math.min(100, value));
const plural = (count, word, many = `${word}s`) => `${count} ${count === 1 ? word : many}`;
const formatCount = (value) => Number(value || 0).toLocaleString();
const percent = (value) => (value > 0 && value < 1 ? "<1%" : `${Math.round(value)}%`);
// One severity rule for every page: red when something is broken or needs the owner, amber when it's degraded.
const ERROR_RATE_ALERT = 2; // percent of requests failing
const DEGRADED_ALERT = 5; // percent of requests that didn't run as asked
const errorTone = (rate) => (rate > ERROR_RATE_ALERT ? "bad" : "");
const degradedTone = (rate) => (Number(rate) > DEGRADED_ALERT ? "warn" : "");

function toDate(value) {
  if (value === null || value === undefined || value === "") return null;
  const text = String(value);
  const iso = text.includes("T") ? text : text.replace(" ", "T");
  const date = typeof value === "number" || /^-?\d+(\.\d+)?$/.test(text) ? new Date(Number(value) * 1000)
    : new Date(/Z$|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`);
  return Number.isNaN(date.valueOf()) ? null : date;
}

const sameDay = (a, b) => a.toDateString() === b.toDateString();
const clockTime = (date) => date.toLocaleTimeString([], {hour: "numeric", minute: "2-digit"});

function when(date) {
  if (!date) return "—";
  const now = new Date();
  if (sameDay(date, now)) return clockTime(date);
  if (Math.abs(date - now) < 6 * 86400000) return `${date.toLocaleDateString([], {weekday: "short"})} ${clockTime(date)}`;
  return `${date.toLocaleDateString([], {month: "short", day: "numeric"})}, ${clockTime(date)}`;
}

// One style for "when it's back", on the cards, the diagram and the wires: relative within a day ("in 1 h 40 min"),
// otherwise the day and time ("Thu 9:00 AM"). Non-breaking, so the phrase never splits across lines.
function returnPhrase(date) {
  const ms = date - Date.now();
  return (ms > 0 && ms < 86400000 ? relative(date) : when(date)).replace(/\s/g, "\u00a0");
}

function dayLabel(date) {
  return date ? date.toLocaleDateString([], {month: "short", day: "numeric"}) : "—";
}

function span(seconds) {
  const total = Math.abs(seconds);
  // Non-breaking spaces keep "1 h 40 min" on one line.
  if (total < 3600) return `${Math.max(1, Math.floor(total / 60))}\u00a0min`;
  if (total < 86400) {
    const minutes = Math.floor((total % 3600) / 60);
    return `${Math.floor(total / 3600)}\u00a0h${minutes ? `\u00a0${minutes}\u00a0min` : ""}`;
  }
  const hours = Math.floor((total % 86400) / 3600);
  return `${Math.floor(total / 86400)}\u00a0d${hours ? `\u00a0${hours}\u00a0h` : ""}`;
}

function relative(date) {
  if (!date) return "";
  const seconds = (date - Date.now()) / 1000;
  if (Math.abs(seconds) < 60) return seconds > 0 ? "in a moment" : "just now";
  return seconds > 0 ? `in ${span(seconds)}` : `${span(seconds)} ago`;
}

function gigabytes(bytes) {
  const value = Number(bytes || 0);
  if (value >= 1e9) return [(value / 1e9).toFixed(1), "GB"];
  if (value >= 1e6) return [(value / 1e6).toFixed(0), "MB"];
  return [(value / 1e3).toFixed(0), "KB"];
}

// ---------------------------------------------------------------------------
// Account model
// ---------------------------------------------------------------------------

const PROVIDERS = {codex: {name: "Codex", glyph: "codex"}, claude: {name: "Claude", glyph: "claude"}, xai: {name: "xAI", glyph: "xai"}};
const PROVIDER_ORDER = ["codex", "claude", "xai"];
const SIGN_IN_PROVIDERS = ["codex", "claude"];
// Pools the devices depend on: one of these going fully down is worth a banner. Others (xAI) only list in Issues.
const ESSENTIAL_PROVIDERS = ["codex", "claude"];
const STATE_LABEL = {ready: "Ready", reserve: "Reserve", held: "Held out", limit: "At limit", signin: "Needs sign-in", down: "Unavailable", paused: "Paused"};
const PLAN_NAMES = {
  plus: "Plus", team: "Team", pro: "Pro", prolite: "Pro Lite", promax: "Pro Max", free: "Free", edu: "Edu",
  enterprise: "Enterprise", business: "Business", self_serve_business_prolite: "Business Pro Lite",
  max: "Max", max_5x: "Max 5×", max_20x: "Max 20×", team_premium: "Team Premium",
};
const WINDOW_ORDER = ["Session", "Weekly"];
// The Fable weekly limit, named as Claude Code names it. One hub setting shows or hides it here and in the menu.
const isFable = (name) => /^fable\b/i.test(name);
let pendingFable = null; // the Fable setting on its way to the hub
const fableShown = () => pendingFable ?? snapshot?.display?.show_fable !== false;

const providerInfo = (provider) => PROVIDERS[provider] || {name: provider ? provider[0].toUpperCase() + provider.slice(1) : "Other", glyph: "globe"};
const providerRank = (provider) => (PROVIDER_ORDER.indexOf(provider) + 1) || 99;

function glyph(provider, size = "") {
  return h("span", {class: `pg ${size}`.trim()}, icon(providerInfo(provider).glyph, ""));
}

function accounts(provider) {
  const all = snapshot?.accounts ?? [];
  return provider ? all.filter((account) => account.provider === provider) : all;
}

function providers() {
  return [...new Set(accounts().map((account) => account.provider))].sort((a, b) => providerRank(a) - providerRank(b) || a.localeCompare(b));
}

function sortAccounts(list) {
  // Claude accounts show in drain order: the one whose week resets soonest takes new work first.
  return [...list].sort((a, b) => Number(a.reserve) - Number(b.reserve)
    || (a.drain?.position ?? Infinity) - (b.drain?.position ?? Infinity)
    || (b.weight ?? -1) - (a.weight ?? -1) || a.label.localeCompare(b.label));
}

function findAccount(id) {
  return accounts().find((account) => account.id === id) ?? null;
}

function quotaWindows(account) {
  const rank = (name) => (WINDOW_ORDER.indexOf(name) + 1) || 9;
  return Object.entries(account.quota ?? {})
    .filter(([name, quota]) => quota && quota.used !== null && quota.used !== undefined && Number.isFinite(Number(quota.used))
      && (fableShown() || !isFable(name)))
    .map(([name, quota]) => ({name, left: clamp(100 - Number(quota.used)), reset: toDate(quota.reset)}))
    .sort((a, b) => rank(a.name) - rank(b.name) || a.name.localeCompare(b.name));
}

// Only the 5-hour and weekly windows stop an account; a spent per-model cap (Fable) leaves its other models running.
// With both used up, the one that resets last keeps it out.
function exhaustedWindow(account) {
  const resets = (window) => window.reset?.valueOf() ?? Infinity;
  return quotaWindows(account).filter((window) => WINDOW_ORDER.includes(window.name) && window.left <= 0)
    .sort((a, b) => resets(b) - resets(a))[0] ?? null;
}

// A paused account is out of routing whatever else is true of it, so that state wins.
const isPaused = (account) => account.enabled === false;

// The hub holds a Claude account out on purpose: a reserve that reached the part of its week it keeps, or an account
// that would be billed for extra usage while another can answer. It puts the account back by itself.
const heldOut = (account) => /held.?out/i.test(account.status || "");
// The hub's own words for why, e.g. "reserve keeps 75% of its week, 78% left · back in 1d 21h".
const heldReason = (account) => /^Held out · (.+)$/.exec(account.drain?.note ?? "")?.[1] ?? "";

function accountState(account) {
  if (isPaused(account)) return "paused";
  if (account.requires_sign_in) return "signin";
  // A held reserve waits for its week to reset, even when its 5-hour window is used up too.
  if (heldOut(account) && (account.reserve || !exhaustedWindow(account))) return "held";
  if (exhaustedWindow(account)) return "limit";
  if (!account.available) return "down";
  if (account.reserve) return "reserve";
  return "ready";
}

function planName(account) {
  const plan = (account.plan || "").toLowerCase();
  if (!plan) return "";
  return PLAN_NAMES[plan] || account.plan.replace(/_/g, " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function signInSince(account) {
  return toDate(account.auth?.sign_in_required_since ?? account.sign_in_required_at);
}

function tokenExpiry(account) {
  return toDate(account.auth?.access_token_expires_at ?? account.access_token_expires_at);
}

// Mirrors the menu: weighted remaining quota of the regular accounts, by plan weight when every weight is known.
function pool(provider) {
  const all = accounts(provider);
  const regular = all.filter((account) => !account.reserve && account.enabled !== false);
  const weighted = regular.length > 0 && regular.every((account) => account.capacity_known);
  const names = [...new Set(regular.flatMap((account) => quotaWindows(account).map((window) => window.name)))]
    .sort((a, b) => ((WINDOW_ORDER.indexOf(a) + 1) || 9) - ((WINDOW_ORDER.indexOf(b) + 1) || 9) || a.localeCompare(b));
  const now = Date.now();
  const windows = names.map((name) => {
    const rows = regular.map((account) => [account, quotaWindows(account).find((window) => window.name === name)]).filter(([, window]) => window);
    let total = 0;
    let sum = 0;
    for (const [account, window] of rows) {
      const weight = weighted ? Math.min(Math.max(Number(account.weight ?? 1), 0), 1e6) : 1;
      total += weight;
      sum += weight * window.left;
    }
    const next = rows.filter(([, window]) => window.left < 100 && window.reset && window.reset > now)
      .sort((a, b) => a[1].reset - b[1].reset)[0] ?? null;
    return {name, left: total ? sum / total : null, next: next ? {account: next[0], window: next[1]} : null};
  }).filter((window) => window.left !== null);
  const usableReserve = all.filter((account) => accountState(account) === "reserve");
  const ready = regular.filter((account) => accountState(account) === "ready");
  return {
    all, regular, weighted, windows, ready, usableReserve,
    reserve: all.filter((account) => account.reserve && !isPaused(account)),
    paused: all.filter(isPaused),
    signin: all.filter((account) => account.requires_sign_in && !isPaused(account)),
    level: !all.length ? "off" : !ready.length && !usableReserve.length ? "down" : ready.length < regular.length ? "degraded" : "ok",
  };
}

function failureCause(account) {
  const state = accountState(account);
  if (state === "signin") return "needs sign-in";
  if (state === "paused") return "is paused";
  if (state === "limit") {
    const back = exhaustedWindow(account)?.reset;
    return back ? `is at its quota limit until ${when(back)}` : "is at its quota limit";
  }
  if (state === "held") return heldReason(account) ? `is held out (${heldReason(account)})` : "is held out by the hub";
  const expiry = tokenExpiry(account);
  if (expiry && expiry < new Date()) return `is failing (token expired ${dayLabel(expiry)})`;
  return `is failing (the proxy says “${account.status || "error"}”)`;
}

// ---------------------------------------------------------------------------
// Traffic
// ---------------------------------------------------------------------------

const currentTraffic = () => traffic[routingWindow];
const windowWords = () => (routingWindow === "24h" ? "last 24 hours" : "last hour");

function accountTraffic(id) {
  return currentTraffic()?.accounts.find((entry) => entry.id === id) ?? null;
}

function providerRequests(provider) {
  const ids = new Set(accounts(provider).map((account) => account.id));
  return (currentTraffic()?.accounts ?? []).filter((entry) => ids.has(entry.id)).reduce((sum, entry) => sum + entry.requests, 0);
}

// Shares are within the account's own pool, so a quiet provider still shows how its work is split.
function poolShare(account) {
  const total = providerRequests(account.provider);
  return total ? ((accountTraffic(account.id)?.requests ?? 0) / total) * 100 : 0;
}

function trafficShare(provider) {
  const total = currentTraffic()?.total || 0;
  return total ? (providerRequests(provider) / total) * 100 : 0;
}

function busiest(provider) {
  const entries = accounts(provider).map((account) => [account, accountTraffic(account.id)?.requests ?? 0]).filter(([, count]) => count > 0);
  return entries.sort((a, b) => b[1] - a[1])[0]?.[0] ?? null;
}

function trafficTotals() {
  const data = currentTraffic();
  if (!data) return null;
  const clients = data.clients ?? [];
  return {
    requests: data.total,
    errors: clients.reduce((sum, client) => sum + client.errors, 0),
    last: clients.reduce((latest, client) => Math.max(latest, client.last_at), 0),
  };
}

function devices() {
  const groups = new Map();
  for (const client of currentTraffic()?.clients ?? []) {
    const key = client.device.key;
    if (!groups.has(key)) groups.set(key, {device: client.device, clients: [], requests: 0, last_at: 0});
    const group = groups.get(key);
    group.clients.push(client);
    group.requests += client.requests;
    group.last_at = Math.max(group.last_at, client.last_at);
  }
  return [...groups.values()].sort((a, b) => Number(a.device.key === "untracked") - Number(b.device.key === "untracked")
    || Number(a.device.self) - Number(b.device.self) || b.requests - a.requests);
}

function deviceIcon(device) {
  const name = `${device.name} ${device.os}`.toLowerCase();
  if (device.key === "untracked") return "history";
  if (name.includes("macbook") || name.includes("laptop")) return "laptop";
  if (name.includes("studio")) return "studio";
  if (name.includes("mini") || device.self) return "mini";
  return "device";
}

const appIcon = (app) => (app === "Codex desktop" ? "app" : app === "Earlier requests" ? "history" : "term");

// ---------------------------------------------------------------------------
// Issues: one ranked list drives the header pill and its list. Only `critical` ones (nothing can serve a
// main pool, or the hub itself is gone) also get a banner on the Pool page and a count in the tab title.
// ---------------------------------------------------------------------------

// A hub that just restarted answers before its first pass over the accounts is done: no accounts, and no word from the
// proxy yet. Once a pass has failed, the proxy really is out of reach.
const starting = (status) => status.updated_at === null && !status.passes_done;

function issues() {
  const list = [];
  const signInAction = (account) => (SIGN_IN_PROVIDERS.includes(account.provider)
    ? {label: "Sign in again", id: `attention-${account.id}`, run: () => openSignIn(account)} : null);
  const inspectAction = (account) => ({label: "Inspect", id: `attention-inspect-${account.id}`, run: () => openInspector(account.id)});
  if (connectionLost) {
    list.push({tone: "bad", critical: true, icon: "alert", title: "Can't reach the hub.", text: `${lastUpdated ? `Showing what it reported at ${clockTime(new Date(lastUpdated))}.` : "Check your connection and Tailscale."} This page retries every 15 seconds.`});
  }
  if (!snapshot) return list;
  if (!snapshot.proxy_ok && !starting(snapshot)) {
    list.push({tone: "bad", critical: true, icon: "alert", title: "The hub can't reach the proxy.", text: "Requests from your devices fail until it's back. Account details may be stale."});
  }
  const down = new Set();
  for (const provider of providers()) {
    const summary = pool(provider);
    if (summary.level !== "down") continue;
    down.add(provider);
    const name = providerInfo(provider).name;
    const failing = summary.all.filter((account) => account.enabled !== false);
    const first = failing[0] ?? summary.all[0];
    const text = summary.all.length === 1
      ? `Its only account, ${first.label}, ${failureCause(first)}. ${name} requests fail until it's fixed.`
      : !failing.length ? `All ${summary.all.length} of its accounts are paused. ${name} requests fail until you resume one.`
        : `None of its ${summary.all.length} accounts can take requests: ${summary.all.map((account) => `${account.label} ${failureCause(account)}`).join("; ")}.`;
    list.push({tone: "bad", critical: ESSENTIAL_PROVIDERS.includes(provider), icon: "alert", title: `${name} is down.`, text, action: first.requires_sign_in && !isPaused(first) ? signInAction(first) : inspectAction(first)});
  }
  const needing = accounts().filter((account) => account.requires_sign_in && !isPaused(account) && !down.has(account.provider))
    .sort((a, b) => (signInSince(a) ?? 0) - (signInSince(b) ?? 0));
  // Accounts that need sign-in share one issue, as on the Pool banner: the names, each with its own sign-in, and the
  // effect on each pool said once.
  if (needing.length === 1) {
    const [account] = needing;
    const since = signInSince(account);
    const summary = pool(account.provider);
    list.push({tone: "bad", icon: "key", title: `${account.label} needs sign-in.`,
      text: `It stopped working ${since ? relative(since) : "recently"}. ${providerInfo(account.provider).name} is serving on ${summary.ready.length} of ${plural(summary.regular.length, "regular account")}.`,
      action: signInAction(account)});
  } else if (needing.length > 1) {
    const effects = [...new Set(needing.map((account) => account.provider))].map((provider) => {
      const summary = pool(provider);
      return `${providerInfo(provider).name} is serving on ${summary.ready.length} of ${plural(summary.regular.length, "regular account")}`;
    });
    list.push({tone: "bad", icon: "key", title: `${needing.length} accounts need sign-in.`, text: `${effects.join("; ")}.`,
      accounts: needing.map((account) => ({label: account.label, since: signInSince(account), action: signInAction(account)}))});
  }
  const unavailable = accounts().filter((account) => accountState(account) === "down" && !down.has(account.provider));
  if (unavailable.length) {
    list.push({tone: "bad", icon: "alert", title: `${plural(unavailable.length, "account")} unavailable.`,
      text: `${unavailable.map((account) => `${account.label} ${failureCause(account)}`).join("; ")}. The hub routes around ${unavailable.length === 1 ? "it" : "them"}.`,
      action: inspectAction(unavailable[0])});
  }
  const standIns = accounts("codex").filter((account) => account.stand_in && account.enabled !== false);
  if (standIns.length) {
    const genuine = accounts("codex").filter((account) => !account.stand_in && ["ready", "reserve"].includes(accountState(account))).map((account) => account.label);
    const one = standIns.length === 1;
    list.push({tone: "warn", icon: "alert",
      title: `OpenAI is answering ${standIns.map((account) => account.label).join(" and ")} with a weaker model.`,
      text: genuine.length ? `Astra and Sol requests go to ${genuine.join(" and ")} instead. The hub tries ${one ? "it" : "them"} again every few hours, and ${one ? "it still serves" : "they still serve"} Luna and Terra.`
        : "No other account can take Astra and Sol requests right now, so the weaker answers are being used.",
      action: inspectAction(standIns[0])});
  }
  const seats = accounts("codex").filter((account) => account.ultrafast && account.enabled !== false);
  const seatNames = seats.map((account) => account.label).join(" and ");
  const slow = seats.filter((account) => !ultrafastDelivered(account));
  if (slow.length) {
    const others = seats.filter(canServeUltrafast).map((account) => account.label).join(" and ");
    list.push({tone: "warn", icon: "bolt",
      title: `${slow.map((account) => account.label).join(", ")} ${slow.length === 1 ? "isn't" : "aren't"} getting Ultrafast from OpenAI.`,
      text: `The last speed check ran at ${slow.map((account) => Math.round(account.ultrafast_check.tok_s ?? 0)).join(" and ")} tokens a second. Ultrafast requests ${others ? `go to ${others}` : fallbackOn() ? "run as Fast" : "are rejected"} until a check passes. The hub checks again every few hours.`,
      action: inspectAction(slow[0])});
  }
  if (seats.length && !seats.some((account) => ["ready", "reserve"].includes(accountState(account))) && !down.has("codex")) {
    list.push({tone: "warn", icon: "bolt", title: fallbackOn() ? "Ultrafast is running as Fast." : "Ultrafast requests are being rejected.",
      text: fallbackOn() ? `${seatNames} can't take requests, so Ultrafast requests run as Fast on other accounts. Each one is reported.`
        : `${seatNames} can't take requests, and fallback is off. Turn it on in Models to run them as Fast instead.`,
      action: {label: "Speed settings", run: () => { location.hash = "models"; }}});
  } else if (stats?.fallbacks > 0) {
    list.push({tone: "warn", icon: "bolt", title: `${plural(Number(stats.fallbacks), "Ultrafast request")} ran as Fast.`,
      text: `In the last 24 h, ${seatNames || "the Ultrafast account"} couldn't take ${Number(stats.fallbacks) === 1 ? "it" : "them"}, so another account served ${Number(stats.fallbacks) === 1 ? "it" : "them"} at Fast speed.`,
      action: {label: "Show traces", run: () => showFallbackTraces()}});
  }
  if (snapshot.proxy_ok && !snapshot.trace_storage_ok) {
    list.push({tone: "warn", icon: "alert", title: "Trace storage is unavailable.", text: "Requests still route. Traces and traffic resume when ClickHouse is back."});
  } else if (routingFailed && !connectionLost) {
    list.push({tone: "warn", icon: "alert", title: "Traffic data unavailable.", text: `Routing still works; the diagram can't show traffic${routingFailedSince ? ` since ${clockTime(routingFailedSince)}` : ""}.`});
  }
  return list.sort((a, b) => Number(Boolean(b.critical)) - Number(Boolean(a.critical)));
}

const criticalIssues = () => issues().filter((item) => item.critical);

// ---------------------------------------------------------------------------
// Header and freshness
// ---------------------------------------------------------------------------

function hubHost() {
  try { return new URL(snapshot.inference_url).hostname.split(".")[0]; } catch { return ""; }
}

function hubName() {
  return hubDeviceName || hubHost() || snapshot?.hub_name || "Hub";
}

function renderHeader() {
  const list = issues();
  const critical = list.filter((item) => item.critical).length;
  const health = element("health");
  // The one health indicator: the hub's name, and its issues. Non-critical issues stay quiet (an amber dot);
  // red is kept for the "everything's broken" kind.
  health.className = `pill health ${critical ? "bad" : ""}`.trim();
  const checking = !snapshot && !connectionLost;
  const label = list.length ? plural(list.length, "issue") : checking ? "Checking" : "All good";
  const name = snapshot ? hubName() : "";
  const needsOwner = list.some((item) => item.tone === "bad");
  health.replaceChildren(...(name ? [h("span", {class: "health-hub", text: name})] : []),
    h("span", {class: "health-label"}, h("span", {class: `sdot ${list.length ? (needsOwner ? "bad" : "limit") : checking ? "" : "ok"}`}), label),
    icon("chev", "i xs health-chev"));
  health.setAttribute("aria-label", `${name ? `${name}: ` : ""}${label}. Show hub health`);
  renderIssuesPop(list);
  document.title = critical ? `(${critical}) PoolPilot` : "PoolPilot";
  renderFreshness();
}

function renderFreshness() {
  const box = element("freshness");
  box.className = `fresh ${connectionLost ? "bad" : ""}`.trim();
  if (!lastUpdated) { box.textContent = connectionLost ? "Can't reach the hub" : "Connecting…"; return; }
  const age = (Date.now() - lastUpdated) / 1000;
  box.className = `fresh ${connectionLost ? "bad" : age > 60 ? "warn" : ""}`.trim();
  box.textContent = connectionLost ? `Connection lost · last update ${clockTime(new Date(lastUpdated))}`
    : settling ? "Updating…"
    : age < 60 ? "" : `Updated ${span(age)} ago`;
}

// ---------------------------------------------------------------------------
// Pool page
// ---------------------------------------------------------------------------

function renderPool() {
  if (!snapshot) return;
  renderStatusLine();
  renderAttention();
  renderSummary();
  renderAccounts();
  renderHub();
  renderDevices();
  renderRoutingChrome();
  scheduleWires();
}

// One sentence under the title: is the hub working, and when did it last route a request. Per-pool readiness lives on
// the pool cards and the error rate on the hub node, so neither repeats here.
function renderStatusLine() {
  const online = snapshot.proxy_ok && !connectionLost;
  const totals = trafficTotals();
  const parts = [h("span", {class: `st ${online ? "" : "bad-text"}`.trim()}, h("span", {class: `sdot ${online ? "ok" : "bad"}`}),
    online ? "Hub online" : connectionLost ? `Can't reach ${hubName()}` : "The hub can't reach the proxy")];
  if (online && totals?.last) parts.push(h("span", {class: "st muted"}, "last request ", poolTime(toDate(totals.last), "", "just now")));
  else if (online && totals) parts.push(h("span", {class: "st muted", text: `no requests in the ${windowWords()}`}));
  element("status-line").replaceChildren(...parts);
}

// The issues list under the header pill. Re-rendered on every refresh while open; focus stays on the same action.
function renderIssuesPop(list = issues()) {
  const pop = element("issues-pop");
  if (pop.hidden) return;
  const focused = pop.contains(document.activeElement) ? document.activeElement.id : null;
  const scroll = pop.scrollTop;
  const button = (action, label = action.label) => h("button", {class: "btn sm", type: "button", id: `issue-${action.id || action.label.toLowerCase().replace(/[^a-z0-9]+/g, "-")}`,
    onclick: () => { closeIssues(); action.run(); }}, label);
  const rows = list.map((item) => h("li", {class: `ipop-item ${item.tone}${item.accounts ? " group" : ""}`},
    h("span", {class: "ipop-ic"}, icon(item.icon, "i xs")),
    h("p", {class: "ipop-txt"}, h("b", {text: item.title}), ` ${item.text}`),
    item.action ? button(item.action) : null,
    item.accounts ? h("ul", {class: "ipop-accts"}, item.accounts.map((entry) => h("li", {},
      h("span", {class: "ipop-name", text: entry.label}), entry.since ? h("span", {class: "ipop-since", text: `since ${dayLabel(entry.since)}`}) : null,
      entry.action ? button(entry.action, "Sign in") : null))) : null));
  pop.replaceChildren(
    h("div", {class: "ipop-head"}, list.length ? plural(list.length, "issue") : snapshot ? "Nothing needs attention" : "Checking hub health"),
    list.length ? h("ul", {class: "ipop-list"}, ...rows) : h("p", {class: "ipop-empty", text: snapshot ? "Every pool is serving and the hub is reachable." : "Waiting for the hub's first status update."}));
  pop.scrollTop = scroll;
  if (focused) (document.getElementById(focused) ?? pop).focus({preventScroll: true});
}

function openIssues() {
  const pop = element("issues-pop");
  pop.hidden = false;
  document.body.classList.add("issues-open");
  element("health").setAttribute("aria-expanded", "true");
  renderIssuesPop();
  (pop.querySelector("button") ?? pop).focus({preventScroll: true});
}

function closeIssues(restoreFocus = false) {
  const pop = element("issues-pop");
  if (pop.hidden) return;
  pop.hidden = true;
  document.body.classList.remove("issues-open");
  element("health").setAttribute("aria-expanded", "false");
  if (restoreFocus) element("health").focus();
}

// The Pool page's one call to action. Critical issues each get a banner; otherwise accounts that need sign-in share a
// single quiet row. Everything else waits in the Issues list under the header pill.
function renderAttention() {
  const critical = criticalIssues();
  const rows = critical.map((item) => h("div", {class: `attn ${item.tone === "warn" ? "warn" : "bad"}`, role: item.tone === "bad" ? "alert" : "status"},
    h("span", {class: "attn-ic"}, icon(item.icon, "i sm")),
    h("p", {class: "attn-txt"}, h("b", {text: item.title}), ` ${item.text}`),
    item.action ? h("button", {class: `btn sm ${item.tone === "bad" || item.icon === "key" ? "primary" : ""}`.trim(), type: "button", id: item.action.id, onclick: item.action.run}, item.action.label) : null));
  const down = new Set(providers().filter((provider) => pool(provider).level === "down"));
  const needing = accounts().filter((account) => account.requires_sign_in && !isPaused(account) && !down.has(account.provider))
    .sort((a, b) => (signInSince(a) ?? 0) - (signInSince(b) ?? 0));
  if (!critical.length && needing.length) {
    const first = needing.find((account) => SIGN_IN_PROVIDERS.includes(account.provider));
    const names = needing.map((account) => account.label);
    rows.push(h("div", {class: "attn quiet signin", role: "status"},
      h("span", {class: "attn-ic"}, icon("key", "i sm")),
      h("p", {class: "attn-txt"}, h("b", {text: needing.length === 1 ? `${names[0]} needs sign-in.` : `${needing.length} accounts need sign-in.`}),
        needing.length === 1 ? " The hub skips it until you sign in again." : ` ${names.join(", ")}. The hub skips them until you sign in again.`),
      h("span", {class: "attn-acts"},
        first ? h("button", {class: "btn sm primary", type: "button", id: `attention-${first.id}`, onclick: () => openSignIn(first)},
          icon("key", "i sm"), needing.length === 1 ? "Sign in again" : `Sign in to ${first.label}`) : null)));
  }
  element("attention").replaceChildren(...rows);
}

function windowTitle(name) {
  return name === "Session" ? "Session · 5 h" : name === "Weekly" ? "Weekly" : `${name} weekly`;
}

function poolTime(date, prefix = "", recent = "") {
  return h("span", {dataset: {poolTime: date.toISOString(), prefix, recent}, title: when(date),
    text: `${prefix}${recent && Date.now() - date < 120000 ? recent : relative(date)}`});
}

function tickPoolTimes() {
  if (element("pool").hidden) return;
  for (const node of document.querySelectorAll("#pool [data-pool-time], #inspector [data-pool-time]")) {
    const date = new Date(node.dataset.poolTime);
    node.textContent = `${node.dataset.prefix}${node.dataset.recent && Date.now() - date < 120000 ? node.dataset.recent : relative(date)}`;
  }
}
setInterval(tickPoolTimes, 5000);

function windowCell(window) {
  const next = window.next;
  let line = h("span", {class: "muted", text: "No reset reported"});
  if (next) {
    const {account, window: own} = next;
    const soon = own.reset - Date.now() < 86400000;
    const phrase = soon ? poolTime(own.reset) : returnPhrase(own.reset);
    line = h("span", {title: `${account.label}'s ${windowTitle(window.name).toLowerCase()} window resets ${when(own.reset)}, ${relative(own.reset)}`},
      h("b", {text: account.label}), " ", h("span", {class: "nw"}, own.left <= 0 ? "back " : `+${Math.round(100 - own.left)}%${soon ? " " : " on "}`, phrase));
  }
  return h("div", {class: "win"},
    h("div", {class: "k", text: windowTitle(window.name)}),
    h("div", {class: "v num"}, percent(window.left), h("small", {text: "left"})),
    h("div", {class: "bar"}, h("i", {class: window.left < 20 ? "low" : "", vars: {"--w": `${window.left}%`}})),
    h("div", {class: "r"}, line));
}

function renderSummary() {
  const cards = providers().map((provider) => {
    const summary = pool(provider);
    const main = summary.windows.filter((window) => WINDOW_ORDER.includes(window.name));
    const caps = summary.windows.filter((window) => !WINDOW_ORDER.includes(window.name));
    const signedOut = (summary.regular.length ? summary.regular : summary.all).every((account) => account.requires_sign_in);
    const cells = main.length ? main.slice(0, 2).map((window) => windowCell(window))
      : [h("div", {class: "win"}, h("div", {class: "k", text: "Quota"}),
        h("div", {class: "v na", text: signedOut ? "Sign in to see quota" : "Not reported"}),
        h("div", {class: "r muted", text: signedOut ? "" : "This provider doesn't report quota"}))];
    const tone = {ok: "ok", degraded: "limit", down: "bad", off: "off"}[summary.level];
    const ready = summary.level === "down" ? "Down"
      : summary.regular.length ? `${summary.ready.length} of ${summary.regular.length} ready`
        : summary.reserve.length ? "Reserve only" : "Paused";
    const foot = [
      summary.reserve.length ? h("span", {text: plural(summary.reserve.length, "reserve account")}) : null,
      summary.paused.length ? h("span", {text: `${summary.paused.length} paused`}) : null,
      ...caps.map((window) => h("span", {}, `${window.name} weekly `, h("b", {class: "num", text: percent(window.left)}))),
      !summary.weighted && summary.regular.length > 1 && main.length ? h("span", {text: "Weighted equally (plans unknown)"}) : null,
    ].filter(Boolean);
    return h("div", {class: `card sum ${summary.level}`},
      h("div", {class: "sum-h"}, glyph(provider), h("h3", {text: providerInfo(provider).name}),
        h("span", {class: `sum-ready ${tone}`}, h("span", {class: `sdot ${tone}`}), ready)),
      h("div", {class: `windows n${cells.length}`}, cells),
      foot.length ? h("div", {class: "caps"}, foot) : null);
  });
  const box = element("summary");
  box.style.setProperty("--pools", String(Math.max(1, Math.min(3, cards.length))));
  box.replaceChildren(...cards);
}

// "Fable limit" switch on the Claude pool card. The hub keeps it, so the menu on every Mac follows it too.
function fableControl() {
  const on = fableShown();
  const toggle = h("button", {class: "switch", type: "button", role: "switch", id: "fable-switch", "aria-checked": String(on),
    "aria-busy": pendingFable === null ? null : "true", "aria-label": "Show the Fable weekly limit",
    title: "Show each Claude account's Fable weekly limit here and in the menu bar"});
  toggle.addEventListener("click", () => setFable(!on));
  return h("div", {class: "fable-ctl"}, h("label", {for: "fable-switch"}, h("b", {text: "Show the Fable weekly limit"}),
    h("span", {text: "On every Claude account, here and in the menu bar"})), toggle);
}

async function setFable(show) {
  if (pendingFable !== null || fableShown() === show) return;
  const previous = snapshot.display;
  pendingFable = show;
  renderPage();
  try {
    snapshot.display = await request("/api/display", {show_fable: show});
    notice(show ? "Showing the Fable weekly limit here and in the menu bar." : "Hiding the Fable weekly limit here and in the menu bar.", "success");
  } catch (error) {
    snapshot.display = previous;
    notice(error);
  }
  pendingFable = null;
  ++refreshGeneration; // a status read that left before the change would show it undone
  renderPage();
  document.getElementById("fable-switch")?.focus();
}

const meterLabel = (name) => (name === "Session" ? "5 h" : name === "Weekly" ? "Week" : isFable(name) ? "Fable" : name);

// The quota columns a provider's accounts share on the diagram, labelled once in the group header.
function meterColumns(provider) {
  const names = new Set();
  for (const account of accounts(provider)) {
    if (accountState(account) === "signin") continue;
    for (const window of quotaWindows(account)) names.add(window.name);
  }
  const rank = (name) => (name === "Session" ? 0 : name === "Weekly" ? 1 : isFable(name) ? 2 : 3);
  return [...names].sort((a, b) => rank(a) - rank(b) || a.localeCompare(b)).slice(0, 3);
}

function meter(label, window) {
  if (!window) return h("span", {class: "mm empty", "aria-hidden": "true"});
  const low = window.left < 20;
  return h("span", {class: `mm ${low ? "low" : ""}`.trim(), title: `${label}: ${percent(window.left)} left`},
    h("span", {class: "v", text: percent(window.left)}),
    h("span", {class: "b"}, h("i", {vars: {"--w": `${window.left}%`}})));
}

function trafficPhrase(account) {
  const usage = accountTraffic(account.id);
  if (!currentTraffic()) return "traffic unknown";
  return usage ? `${percent(poolShare(account))} of ${providerInfo(account.provider).name} requests, ${windowWords()}` : `no requests, ${windowWords()}`;
}

// What's wrong with an unavailable account, in plain words for a one-line slot.
function shortCause(account) {
  return failureCause(account).replace(/^is /, "").replace(/^failing \((.*)\)$/, "$1");
}

// An account on the diagram is one tight row: state dot, name, and its quota meters under the group's column labels.
// Accounts that need something get a second line saying what, in the colour of the problem. Plan, weight, resets and
// every date live in the inspector; the only reset hint here is on an account at its limit, where a reset is the fix.
function accountNode(account) {
  const state = accountState(account);
  const windows = quotaWindows(account);
  const columns = meterColumns(account.provider);
  const metered = !["signin", "down", "paused"].includes(state) && windows.length > 0 && columns.length > 0;
  const note = (tone, label, detail, title, aside) => h("span", {class: `acct-line ${tone}`, title},
    h("span", {class: "acct-state", text: label}), detail ? h("span", {class: "acct-detail", text: detail}) : null, aside);
  let line = null;
  let aside = null;
  const spoken = [];
  if (state === "signin") {
    const since = signInSince(account);
    line = note("bad", "Needs sign-in", since ? `since ${dayLabel(since)}` : "", since ? `Signed out ${when(since)}` : "");
  } else if (state === "down") {
    line = note("bad", "Unavailable", shortCause(account), failureCause(account));
  } else if (state === "held") {
    const reason = heldReason(account);
    if (reason) spoken.push(reason);
    line = note("held", "Held out", reason, `${account.label} ${failureCause(account)}`);
  } else if (state === "limit") {
    const back = exhaustedWindow(account)?.reset;
    const resets = bankedResets(account);
    const fables = fableShown() && fableRefills(account).length ? fableResets(account) : null;
    const hint = resets || fables ? h("span", {class: "acct-reset", title: [resets ? resetTitle(account) : "", fables ? fableTitle(account) : ""].filter(Boolean).join("\n")}, "Reset available") : null;
    if (resets) spoken.push(plural(resets.available, "banked reset") + " available");
    if (fables) spoken.push(plural(fables.available, "Fable reset") + " available");
    line = note("warn", "At limit", back ? `back ${returnPhrase(back)}` : "", back ? `Back ${relative(back)}, ${when(back)}` : "", hint);
  } else if (state === "paused") {
    aside = h("span", {class: "acct-aside", text: "Paused"});
  } else if (!metered) {
    aside = h("span", {class: "acct-aside", text: "No quota reported"});
  }
  return h("button", {
    class: `acct ${state}${line ? " two" : ""}`, type: "button", id: `account-${account.id}`, dataset: {account: account.id},
    "aria-pressed": String(selectedAccount === account.id),
    "aria-label": [`${account.label}, ${STATE_LABEL[state]}${account.ultrafast ? ", Ultrafast" : ""}`,
      metered ? columns.map((name) => { const window = windows.find((item) => item.name === name); return window ? `${meterLabel(name)} ${percent(window.left)} left` : null; }).filter(Boolean).join(", ") : null,
      ...spoken, trafficPhrase(account)].filter(Boolean).join(", ") + ". Inspect account",
    title: `${account.label}${planName(account) ? ` · ${planName(account)}` : ""} · ${STATE_LABEL[state]}`,
    onclick: () => (selectedAccount === account.id ? closeInspector() : openInspector(account.id)),
  },
  h("span", {class: "acct-top"}, h("span", {class: `sdot ${state}`}), h("span", {class: "acct-name", text: account.label}),
    metered ? h("span", {class: `mms n${columns.length}`}, columns.map((name) => meter(meterLabel(name), windows.find((window) => window.name === name)))) : aside),
  line);
}

function renderAccounts() {
  const groups = providers().map((provider) => {
    const list = sortAccounts(accounts(provider));
    const regular = list.filter((account) => !account.reserve && !isPaused(account));
    const reserve = list.filter((account) => account.reserve && !isPaused(account));
    const paused = list.filter(isPaused);
    const columns = meterColumns(provider);
    return h("div", {class: "group", dataset: {provider}},
      h("div", {class: "colcap"}, glyph(provider, "tiny"), h("span", {class: "cn", text: providerInfo(provider).name}),
        h("span", {class: "n", text: String(list.length), title: plural(list.length, "account")}),
        columns.length ? h("span", {class: `mcols n${columns.length}`, "aria-hidden": "true"}, columns.map((name) => h("span", {text: meterLabel(name)}))) : null),
      regular.map(accountNode),
      reserve.length ? h("div", {class: "rsv", title: provider === "claude" ? "Reserve accounts take work in their last 2 days before the weekly reset, or when regular accounts are out"
        : "Reserve accounts take work only when regular accounts are out"},
        h("span", {text: "Reserve"}), h("span", {class: "rsv-note", text: "when regular accounts run out"})) : null,
      reserve.map(accountNode),
      paused.length ? h("div", {class: "rsv"}, h("span", {text: "Paused"}), h("span", {class: "rsv-note", text: "never used for requests"})) : null,
      paused.map(accountNode));
  });
  element("accounts").replaceChildren(...(groups.length ? groups : [h("div", {class: "empty-col"}, h("b", {text: "No accounts yet"}), "Add a Codex or Claude account to start the pool.")]));
}

function renderHub() {
  const online = snapshot.proxy_ok && !connectionLost;
  element("hub-name").textContent = hubName();
  element("hub-node-host").textContent = hubHost();
  const badge = element("hub-online");
  badge.className = `online ${online ? "" : "bad"}`.trim();
  badge.title = online ? "Online" : connectionLost ? "Unreachable" : "Proxy down";
  badge.replaceChildren(h("span", {class: `sdot ${online ? "ok pulse" : "bad"}`}), h("span", {class: "online-t", text: online ? "Online" : connectionLost ? "Unreachable" : "Proxy down"}));
  // Shown without the scheme so the host fits; the copy button copies the full URL.
  let endpoint;
  try {
    const url = new URL(snapshot.inference_url);
    endpoint = [url.hostname, url.port ? h("span", {text: `:${url.port}`}) : null];
  } catch { endpoint = [snapshot.inference_url || "—"]; }
  element("endpoint").replaceChildren(...endpoint);
  element("endpoint").title = snapshot.inference_url || "";
  const known = Boolean(currentTraffic());
  element("routes").replaceChildren(...providers().map((provider) => {
    const top = known ? busiest(provider) : null;
    const level = pool(provider).level;
    const name = providerInfo(provider).name;
    const target = level === "down" ? h("span", {class: "to bad", text: "down"})
      : !known ? h("span", {class: "to idle", text: "traffic unknown"})
        : top ? h("span", {class: "to", text: top.label}) : h("span", {class: "to idle", text: "idle"});
    const own = top ? accountTraffic(top.id)?.requests ?? 0 : 0;
    const total = known ? providerRequests(provider) : 0;
    const lastId = known ? currentTraffic()?.current?.[provider] : null;
    const lastAccount = lastId ? findAccount(lastId) : null;
    return h("div", {class: "route", id: `route-${provider}`, title: top ? `${top.label} took ${formatCount(own)} of ${formatCount(total)} ${name} requests (${percent(poolShare(top))}). ${name} was ${percent(trafficShare(provider))} of all requests.${lastAccount ? ` The last ${name} request went to ${lastAccount.label}.` : ""}` : ""},
      glyph(provider, "tiny"), h("span", {class: "pn", text: name}),
      icon("arrow", "i xs arrow"), target, h("span", {class: "r2 num", text: own ? formatCount(own) : ""}));
  }));
  element("stats-window").textContent = routingWindow === "24h" ? "Last 24 hours" : "Last hour";
  const totals = trafficTotals();
  const rate = totals?.requests ? (totals.errors / totals.requests) * 100 : 0;
  element("stat-requests").replaceChildren(totals ? formatCount(totals.requests) : "—");
  element("stat-errors").className = `v num ${errorTone(rate) === "bad" ? "bad-text" : ""}`.trim();
  element("stat-errors").replaceChildren(totals ? formatCount(totals.errors) : "—", totals?.requests ? h("small", {text: `${rate.toFixed(1)}%`}) : "");
  const tracesOk = snapshot.trace_storage_ok && !routingFailed;
  element("hub-footer").replaceChildren(
    h("span", {class: snapshot.proxy_ok ? "" : "bad-text"}, h("span", {class: `sdot ${snapshot.proxy_ok ? "ok" : "bad"}`}), snapshot.proxy_ok ? "Proxy" : "Proxy down"),
    h("span", {class: tracesOk ? "" : "warn-text"}, h("span", {class: `sdot ${tracesOk ? "ok" : "limit"}`}), tracesOk ? "Traces" : "Traces not answering"),
    snapshot.deferred_oversize_traces ? h("span", {class: "push", title: "Traces over 32 MiB wait in the spool until there's room to store them",
      text: `${formatCount(snapshot.deferred_oversize_traces)} large ${snapshot.deferred_oversize_traces === 1 ? "trace" : "traces"} queued`}) : "");
}

// Apps are listed in the order of the hub rows they draw from (Codex first), so the hub-to-app wires don't cross.
function clientOrder() {
  const split = clientProviderRequests();
  return (client) => {
    const byProvider = split.get(client.key);
    if (!byProvider?.size) return 99;
    let sum = 0;
    let count = 0;
    for (const [provider, requests] of byProvider) { sum += providerRank(provider) * requests; count += requests; }
    return count ? sum / count : 99;
  };
}

function renderDevices() {
  const column = element("devices");
  const data = currentTraffic();
  const score = clientOrder();
  // A device sits where its traffic comes from on average, weighted by requests, so a Codex-only device goes above
  // one that is mostly Claude and its wires don't cut across.
  const deviceScore = (group) => {
    const weight = group.clients.reduce((sum, client) => sum + client.requests, 0) || 1;
    return group.clients.reduce((sum, client) => sum + score(client) * client.requests, 0) / weight;
  };
  const groups = devices().map((group) => ({...group, clients: [...group.clients].sort((a, b) => score(a) - score(b) || b.requests - a.requests)}))
    .sort((a, b) => Number(a.device.key === "untracked") - Number(b.device.key === "untracked") || deviceScore(a) - deviceScore(b) || b.requests - a.requests);
  const total = data?.total || 0;
  const clientCount = groups.reduce((sum, group) => sum + group.clients.length, 0);
  const caption = h("div", {class: "colcap"}, h("span", {class: "cn", text: "Devices"}), h("span", {class: "n", text: clientCount ? plural(clientCount, "app") : ""}));
  if (!data) {
    column.replaceChildren(caption, h("div", {class: "empty-col"}, h("b", {text: routingFailed ? "Traffic unknown" : "Loading traffic…"}),
      routingFailed ? "Devices appear once trace storage answers again." : ""));
    return;
  }
  if (!groups.length) {
    column.replaceChildren(caption, h("div", {class: "empty-col"}, h("b", {text: `No requests in the ${windowWords()}`}),
      "Devices appear here as soon as Codex or Claude Code sends a request through the hub."));
    return;
  }
  const cards = groups.slice(0, 6).map((group) => {
    const seen = group.device.key === "untracked" ? "" : group.device.self ? "this hub"
      : poolTime(toDate(group.last_at), "", "now");
    return h("div", {class: "dev", dataset: {device: group.device.key}},
      h("div", {class: "dev-h"}, icon(deviceIcon(group.device), "i sm"), h("b", {text: group.device.name, title: group.device.key === "untracked" ? "Requests recorded before client tracking began" : group.device.key}), h("span", {class: "seen"}, seen)),
      group.clients.map((client) => h("div", {class: "cli", dataset: {client: client.key}},
        h("span", {class: "ci"}, icon(appIcon(client.app), "i")), h("span", {class: "n", text: client.app}),
        h("span", {class: "sh", title: `${formatCount(client.requests)} requests`, text: total ? percent((client.requests / total) * 100) : ""}))));
  });
  if (groups.length > 6) cards.push(h("div", {class: "empty-col", text: `${groups.length - 6} more devices with lighter traffic`}));
  column.replaceChildren(caption, ...cards);
}

function renderRoutingChrome() {
  const data = currentTraffic();
  const loading = poolWindowLoads.has(routingWindow);
  element("window-seg").setAttribute("aria-busy", String(loading));
  element("routing-meta").textContent = data ? "Accounts → hub → devices" : routingFailed ? "Traffic unknown" : "Loading traffic…";
  for (const button of element("window-seg").querySelectorAll("button")) {
    button.setAttribute("aria-pressed", String(button.dataset.window === routingWindow));
    button.setAttribute("aria-busy", String(loading && button.dataset.window === routingWindow));
  }
  const note = element("canvas-note");
  note.hidden = Boolean(data) || !routingFailed;
  note.textContent = `Traffic data unavailable${routingFailedSince ? ` since ${clockTime(routingFailedSince)}` : ""}. Routing still works; this view can't show it right now.`;
  element("routing-foot").textContent = `Line weight is each account's share of its pool, ${windowWords()}`;
}

// Wires: each account runs into its provider's row on the hub; each client leaves from the rows of the providers it used.
let wireFrame = 0;
let wireScrollOnly = false;
let lastHubRel = null;
let lastDevsRel = null;
function scheduleWires(scrollOnly = false) {
  if (!scrollOnly) wireScrollOnly = false;
  if (wireFrame) return;
  wireScrollOnly = scrollOnly;
  wireFrame = requestAnimationFrame(() => {
    const onlyScroll = wireScrollOnly;
    wireFrame = 0;
    wireScrollOnly = false;
    if (onlyScroll && lastHubRel && lastDevsRel) {
      const canvas = element("canvas");
      const hubEl = element("hub");
      const devsEl = element("devices");
      if (canvas && hubEl && devsEl
        && typeof hubEl.getBoundingClientRect === "function"
        && typeof devsEl.getBoundingClientRect === "function") {
        const box = canvas.getBoundingClientRect();
        const hubRect = hubEl.getBoundingClientRect();
        const devsRect = devsEl.getBoundingClientRect();
        if (Math.abs((hubRect.top - box.top) - lastHubRel.t) < 0.5 && Math.abs((hubRect.left - box.left) - lastHubRel.l) < 0.5
          && Math.abs((devsRect.top - box.top) - lastDevsRel.t) < 0.5 && Math.abs((devsRect.left - box.left) - lastDevsRel.l) < 0.5
          && Math.abs(box.width - lastHubRel.w) < 0.5 && Math.abs(box.height - lastHubRel.h) < 0.5) {
          return;
        }
      }
    }
    drawWires();
  });
}

function bezier(x1, y1, x2, y2) {
  const k = (x2 - x1) * 0.5;
  return [[x1, y1], [x1 + k, y1], [x2 - k, y2], [x2, y2]];
}

const pathData = (p) => `M${p[0][0].toFixed(1)},${p[0][1].toFixed(1)} C${p[1][0].toFixed(1)},${p[1][1].toFixed(1)} ${p[2][0].toFixed(1)},${p[2][1].toFixed(1)} ${p[3][0].toFixed(1)},${p[3][1].toFixed(1)}`;
const strokeFor = (share) => Math.min(4.5, 1.25 + share * 0.035);

function selectedClients() {
  if (!selectedAccount) return new Set();
  return new Set((currentTraffic()?.edges ?? []).filter((edge) => edge.account === selectedAccount).map((edge) => edge.client));
}

function clientProviderRequests() {
  const owner = new Map(accounts().map((account) => [account.id, account.provider]));
  const split = new Map();
  for (const edge of currentTraffic()?.edges ?? []) {
    const provider = owner.get(edge.account);
    if (!provider) continue;
    if (!split.has(edge.client)) split.set(edge.client, new Map());
    const byProvider = split.get(edge.client);
    byProvider.set(provider, (byProvider.get(provider) ?? 0) + edge.requests);
  }
  return split;
}

function drawWires() {
  const canvas = element("canvas");
  const wires = element("wires");
  const labels = element("wire-labels");
  if (!snapshot || element("pool").hidden) return;
  const highlight = selectedClients();
  const rows = [...element("devices").querySelectorAll(".cli")];
  for (const row of rows) row.classList.toggle("hl", highlight.has(row.dataset.client));
  for (const card of element("devices").querySelectorAll(".dev")) card.classList.toggle("hl", Boolean(card.querySelector(".cli.hl")));
  element("devices").classList.toggle("dim", Boolean(selectedAccount) && highlight.size > 0);
  if (getComputedStyle(wires).display === "none") return;
  const box = canvas.getBoundingClientRect();
  const rel = (target) => {
    const rect = target.getBoundingClientRect();
    return {l: rect.left - box.left, r: rect.right - box.left, t: rect.top - box.top, b: rect.bottom - box.top, cy: (rect.top + rect.bottom) / 2 - box.top};
  };
  wires.setAttribute("viewBox", `0 0 ${box.width} ${box.height}`);
  const hub = rel(element("hub"));
  lastHubRel = {l: hub.l, t: hub.t, w: box.width, h: box.height};
  const devsEl = element("devices");
  if (devsEl && typeof devsEl.getBoundingClientRect === "function") {
    const devs = rel(devsEl);
    lastDevsRel = {l: devs.l, t: devs.t};
  } else {
    lastDevsRel = null;
  }
  const known = Boolean(currentTraffic());
  const paths = [];
  const ports = [];
  const tags = [];
  // A negative delay keeps the dash phase continuous across the 15-second re-render.
  const phase = `${-(Date.now() % 2800)}ms`;
  const wire = (className, points, width, lit) => paths.push(svg("path", {class: `w ${className}${lit ? " hl" : ""}`, d: pathData(points), "stroke-width": width.toFixed(2)}));
  const flow = (points, width, active, lit) => {
    const path = svg("path", {class: `flow${active ? " active" : ""}${lit ? " hl" : ""}`, d: pathData(points), "stroke-width": Math.max(1, width - 2).toFixed(2)});
    path.style.animationDelay = phase;
    paths.push(path);
  };
  const place = (item, x, y) => {
    item.style.left = `${x}px`;
    item.style.top = `${y}px`;
    tags.push(item);
    return item;
  };
  const tag = (className, x, y, title, ...content) => place(h("span", {class: `wlabel ${className}`.trim(), title}, ...content), x, y);
  const tip = (item, title) => { const text = svg("title", {}); text.textContent = title; item.append(text); return item; };

  // A row's port: a dot, or a short bar when several wires arrive at slightly different heights.
  const port = (x, ys, active) => {
    const top = Math.min(...ys);
    const bottom = Math.max(...ys);
    ports.push(bottom - top < 1 ? svg("circle", {class: `port ${active ? "active" : ""}`.trim(), cx: x, cy: top, r: 3})
      : svg("rect", {class: `port ${active ? "active" : ""}`.trim(), x: x - 2.5, y: top - 2.5, width: 5, height: bottom - top + 5, rx: 2.5}));
  };
  const SLOT = 5;

  // Left side: every wire runs from the account column to its provider's row on the hub with the same control points,
  // so wires are offset copies of one another and, arriving in the same top-to-bottom order as their accounts, never
  // cross. A traffic wire has its own slot; each run of neighbouring idle, reserve or at-limit accounts shares one slot,
  // where its wires converge into a single bundle.
  for (const provider of providers()) {
    const row = element(`route-${provider}`);
    if (!row) continue;
    const rowY = rel(row).cy;
    const name = providerInfo(provider).name;
    const wired = [];
    for (const account of sortAccounts(accounts(provider))) {
      const nodeElement = element(`account-${account.id}`);
      if (!nodeElement) continue;
      const state = accountState(account);
      if (state === "paused") continue;
      const n = rel(nodeElement);
      const lit = selectedAccount === account.id;
      const gutter = hub.l - n.r;
      if (state === "signin" || state === "down") {
        // A broken route is a short faint stub that stops well short of the hub: it isn't connected. The node says why.
        const reach = Math.min(44, gutter * 0.22);
        const head = bezier(n.r, n.cy, n.r + reach, n.cy + (rowY - n.cy) * 0.04);
        wire("broken", head, 1.25, lit);
        if (gutter >= 96) place(h("span", {class: `breakmark${lit ? " hl" : ""}`, title: state === "signin" ? `${account.label} needs sign-in` : failureCause(account)}, icon("x", "i")), head[3][0], head[3][1]);
        continue;
      }
      const usage = accountTraffic(account.id);
      const share = poolShare(account);
      const active = known && ["ready", "reserve"].includes(state) && share > 0;
      wired.push({account, state, n, lit, gutter, share, active, usage});
    }
    if (!wired.length) continue;
    wired.sort((x, y) => x.n.cy - y.n.cy);
    const slots = [];
    for (const item of wired) {
      const run = slots.at(-1);
      if (!item.active && run && !run.active) run.push(item);
      else slots.push(Object.assign([item], {active: item.active}));
    }
    const slotY = (index) => rowY + (index - (slots.length - 1) / 2) * SLOT;
    const ys = [];
    slots.forEach((group, index) => {
      const y2 = slotY(index);
      ys.push(y2);
      if (group.active) {
        const {account, state, n, lit, share, usage} = group[0];
        const points = bezier(n.r, n.cy, hub.l, y2);
        const width = strokeFor(share);
        wire(state === "reserve" ? "reserve busy" : "active", points, width, lit);
        tip(paths.at(-1), `${account.label}: ${percent(share)} of ${name} requests · ${formatCount(usage?.requests ?? 0)} req`);
        if (state === "ready") flow(points, width, true, lit);
        return;
      }
      for (const {account, state, n, lit} of group) {
        wire(!known ? "unknown" : state === "limit" ? "limit" : ["reserve", "held"].includes(state) ? "reserve" : "base", bezier(n.r, n.cy, hub.l, y2), 1, lit);
        tip(paths.at(-1), state === "held" ? `${account.label} ${failureCause(account)}` : state === "limit" ? `${account.label} is at its limit${exhaustedWindow(account)?.reset ? `, back ${returnPhrase(exhaustedWindow(account).reset)}` : ""}`
          : known ? `${account.label}: no ${name} requests in the ${windowWords()}` : "Traffic unknown");
      }
    });
    port(hub.l, ys, wired.some((item) => item.active));
  }

  // Right side: each app's wire leaves from the row of each provider it used, weighted by its share of all requests.
  // At each row the legs leave in the order of the apps they reach, so legs from one row never cross; apps are listed
  // in source-row order (renderDevices) to keep crossings between rows to the few that device grouping forces.
  const total = currentTraffic()?.total || 0;
  const split = clientProviderRequests();
  const legs = new Map();
  for (const row of rows) {
    const client = currentTraffic()?.clients.find((entry) => entry.key === row.dataset.client);
    if (!client) continue;
    const byProvider = split.get(client.key);
    for (const [provider, count] of byProvider?.size ? [...byProvider.entries()] : [[null, client.requests]]) {
      if (!legs.has(provider)) legs.set(provider, []);
      legs.get(provider).push({row, client, count, target: rel(row), card: rel(row.closest(".dev"))});
    }
  }
  for (const [provider, list] of legs) {
    const anchor = provider ? element(`route-${provider}`) : null;
    const rowY = anchor ? rel(anchor).cy : (hub.t + hub.b) / 2;
    list.sort((x, y) => x.target.cy - y.target.cy);
    const ys = [];
    list.forEach(({client, count, target, card}, index) => {
      const y1 = rowY + (index - (list.length - 1) / 2) * Math.min(SLOT, 14 / Math.max(1, list.length - 1));
      ys.push(y1);
      wire("client", bezier(hub.r, y1, card.l, target.cy), strokeFor(total ? (count / total) * 100 : 0), highlight.has(client.key));
      tip(paths.at(-1), `${client.app} · ${client.device.name}: ${formatCount(count)} ${provider ? `${providerInfo(provider).name} ` : ""}requests`);
    });
    port(hub.r, ys, true);
  }
  wires.replaceChildren(...paths, ...ports);
  wires.classList.toggle("dim", Boolean(selectedAccount));
  labels.replaceChildren(...tags);
}

// ---------------------------------------------------------------------------
// Inspector
// ---------------------------------------------------------------------------

function quotaBlock(window) {
  const low = window.left < 20;
  return h("div", {class: "qw"},
    h("div", {class: "qw-top"}, h("b", {text: windowTitle(window.name)}), h("span", {class: "val num"}, percent(window.left), h("small", {text: " left"}))),
    h("div", {class: "bar"}, h("i", {class: low ? "low" : "", vars: {"--w": `${window.left}%`}})),
    h("div", {class: "qw-r"}, window.reset ? poolTime(window.reset, "Resets ") : h("span", {text: "No reset reported"}), h("span", {class: "num", text: window.reset ? when(window.reset) : ""})));
}

function callout(tone, iconName, title, text) {
  return h("div", {class: `callout ${tone}`.trim()}, icon(iconName, "i sm"), h("div", {}, h("b", {text: title}), ` ${text}`));
}

function openInspector(id) {
  const account = findAccount(id);
  if (!account) return;
  const opening = selectedAccount !== id;
  selectedAccount = id;
  if (opening) { resetArmed = null; inspectorMoreOpen = false; }
  if (element("pool").hidden) location.hash = "pool";
  for (const button of document.querySelectorAll(".acct")) button.setAttribute("aria-pressed", String(button.dataset.account === id));
  renderInspector();
  element("inspector").classList.add("open");
  document.body.classList.add("inspecting");
  if (opening) {
    element("inspector").querySelector(".insp-b").scrollTop = 0;
    element("inspector").focus({preventScroll: true});
  }
  scheduleWires();
  setTimeout(scheduleWires, 320);
}

function closeInspector() {
  if (!selectedAccount) return;
  const previous = selectedAccount;
  selectedAccount = null;
  resetArmed = null;
  element("inspector").classList.remove("open");
  document.body.classList.remove("inspecting");
  for (const button of document.querySelectorAll(".acct")) button.setAttribute("aria-pressed", "false");
  element(`account-${previous}`)?.focus({preventScroll: true});
  scheduleWires();
  setTimeout(scheduleWires, 320);
}

// A value and, beneath it, its secondary fact as a muted line: never "value · fact" inline, where the separator could
// end up at the start or end of a wrapped line.
const sub = (text, title) => (text ? h("span", {class: "kv-sub", title, text}) : null);

// One Ultrafast mark everywhere: indigo when the seat delivers it, struck through and muted when OpenAI isn't.
function ultrafastBadge(account) {
  const delivered = ultrafastDelivered(account);
  const tps = Math.round(account.ultrafast_check?.tok_s ?? 0);
  return h("span", {class: `uf wide ${delivered ? "" : "off"}`.trim(), title: delivered ? ULTRAFAST_SOURCE[account.ultrafast_source] || "Ultrafast account"
    : `Entitled to Ultrafast, but the last speed check ran at ${tps} tokens a second, so Ultrafast requests go elsewhere`}, icon("bolt", ""), delivered ? "Ultrafast" : "Ultrafast not delivered");
}

// One primary action for the account's state; the rest wait in a More menu, so the footer reads at a glance.
function inspectorFooter(account, state, {resetButton, fableButton, reserveButton, pauseButton, canSignIn, movable, openHistory}) {
  const signInButton = canSignIn ? h("button", {class: "btn", type: "button", id: `inspector-${account.id}-signin`, onclick: () => openSignIn(account)}, icon("key", "i sm"), "Sign in again") : null;
  const armed = resetArmed?.id === account.id && resetArmed.until > Date.now() ? (resetArmed.kind === "fable" ? fableButton : resetButton) : null;
  const primary = armed ? armed
    : ["signin", "down"].includes(state) && signInButton ? signInButton
    : state === "limit" && resetButton ? resetButton
      : state === "limit" && fableButton && fableRefills(account).length ? fableButton
        : state === "paused" ? pauseButton : null;
  if (primary) primary.classList.add("primary");
  const rest = [resetButton, fableButton, signInButton, reserveButton, pauseButton].filter((button) => button && button !== primary);
  const menu = h("div", {class: "more-menu", role: "group", "aria-label": "More actions", hidden: !inspectorMoreOpen}, rest);
  // An action closes the menu; the render it triggers then draws it shut.
  // A reset asks twice; its confirming render moves it to the primary slot, so the menu can close either way.
  menu.addEventListener("click", (event) => { if (event.target.closest?.("button")) inspectorMoreOpen = false; }, true);
  return h("div", {class: "insp-f"},
    primary,
    canSignIn ? h("a", {class: "btn ghost", id: "inspector-history", href: "#signins", onclick: openHistory}, icon("history", "i sm"), "History") : null,
    rest.length ? h("div", {class: "more"},
      h("button", {class: "btn ghost", type: "button", id: "inspector-more", "aria-haspopup": "true", "aria-expanded": String(inspectorMoreOpen),
        onclick: () => { inspectorMoreOpen = !inspectorMoreOpen; renderInspector(); }}, "More", icon("chev", "i xs")),
      menu) : null,
    !canSignIn && !movable ? h("p", {class: "note-p", text: "Fix this account on the hub."}) : null);
}

function renderInspector() {
  const account = selectedAccount ? findAccount(selectedAccount) : null;
  if (!account) {
    if (selectedAccount) closeInspector();
    return;
  }
  const inspector = element("inspector");
  const focused = inspector.contains(document.activeElement) ? document.activeElement.id : null;
  const scroll = inspector.querySelector(".insp-b")?.scrollTop ?? 0;
  const state = accountState(account);
  const name = providerInfo(account.provider).name;
  const summary = pool(account.provider);
  const windows = quotaWindows(account);
  const usage = accountTraffic(account.id);
  const share = poolShare(account);
  const canSignIn = SIGN_IN_PROVIDERS.includes(account.provider);
  const totalWeight = summary.regular.reduce((sum, item) => sum + Number(item.weight ?? 0), 0);
  const expiry = tokenExpiry(account);
  let banner = null;
  if (state === "signin") {
    const since = signInSince(account);
    banner = callout("bad", "alert", `Needs sign-in${since ? ` since ${when(since)}` : ""}.`, "The provider rejected this account's token. The hub skips it until you sign in again.");
  } else if (state === "down") {
    const cause = expiry && expiry < new Date() ? `Its access token expired ${when(expiry)}, ${relative(expiry)}.`
      : `The proxy says “${account.status || "error"}”.`;
    const fix = canSignIn ? "If it keeps failing, sign in again." : "Re-add this account's key on the hub to restore it.";
    banner = callout("bad", "alert", summary.level === "down" ? `${name} is down because of this account.` : "Unavailable.", `${cause} ${fix}`);
  } else if (state === "held") {
    const reason = heldReason(account);
    banner = callout("plain", "pause", "Held out.", `${reason ? `${reason[0].toUpperCase()}${reason.slice(1)}. ` : ""}The hub puts it back by itself.`);
  } else if (state === "limit") {
    const back = exhaustedWindow(account);
    banner = callout("warn", "clock", `${windowTitle(back.name)} used up.`, `Back ${back.reset ? `${relative(back.reset)}, at ${when(back.reset)}` : "when the window resets"}. Other ${name} accounts take its requests meanwhile.${bankedResets(account) ? " A banked reset brings it back now." : ""}`);
  } else if (state === "reserve") {
    banner = callout("plain", "archive", "Reserve account.", account.provider === "claude"
      ? "Joins the drain queue in the last 2 days before its weekly reset, and before that waits until every regular Claude account is out. The hub always keeps 75% of its week."
      : `Takes work only when every regular ${name} account is out of quota or signed out.`);
  } else if (state === "paused") {
    banner = callout("plain", "pause", "Paused.", `Never takes requests, even when every other ${name} account is out. Resume puts it back${account.reserve ? " in reserve" : " in the pool"}.${account.requires_sign_in ? " It also needs sign-in." : ""}`);
  }
  const main = windows.filter((window) => WINDOW_ORDER.includes(window.name));
  const caps = windows.filter((window) => !WINDOW_ORDER.includes(window.name));
  const quota = [state === "signin" ? h("p", {class: "note-p", text: "Quota is unknown until you sign in again."})
    : windows.length ? [main.map(quotaBlock), caps.length ? h("div", {class: "caps-grid"}, caps.map(quotaBlock)) : null]
      : h("p", {class: "note-p", text: "The provider hasn't reported quota for this account."}),
  account.provider === "claude" ? fableControl() : null];
  const catalog = snapshot.models?.[account.provider] ?? [];
  const enabled = new Map(catalog.map((model) => [model.slug ?? model.id, model.enabled]));
  const offered = account.models ?? [];
  const onCount = offered.filter((model) => enabled.get(model)).length;
  const lastSignIn = toDate(account.auth?.last_sign_in_at);
  const edges = (currentTraffic()?.edges ?? []).filter((edge) => edge.account === account.id).sort((a, b) => b.requests - a.requests);
  const clients = new Map((currentTraffic()?.clients ?? []).map((client) => [client.key, client]));
  const movable = !["signin", "down"].includes(state);
  const reserveButton = movable ? h("button", {class: "btn", type: "button", id: `inspector-${account.id}-reserve`, "aria-pressed": String(account.reserve),
    "aria-busy": pendingReserve.has(account.id) ? "true" : null, disabled: pendingReserve.has(account.id), onclick: () => toggleReserve(account.id)},
    icon("archive", "i sm"), account.reserve ? "Move to regular" : "Move to reserve") : null;
  const openHistory = () => { historyQuery = account.id; historyPaged = false; };
  const resetButton = bankedResets(account) && !["signin", "paused"].includes(state) ? resetControl(account, state) : null;
  const fableButton = fableResets(account) && !["signin", "paused"].includes(state) ? fableResetControl(account) : null;
  const paused = isPaused(account);
  const pauseButton = h("button", {class: "btn", type: "button", id: `inspector-${account.id}-pause`, "aria-pressed": String(paused),
    "aria-busy": pendingPause.has(account.id) ? "true" : null, disabled: pendingPause.has(account.id), onclick: () => togglePause(account.id)},
    icon(paused ? "play" : "pause", "i sm"), paused ? "Resume" : "Pause");

  element("inspector").replaceChildren(
    h("div", {class: "insp-h"},
      h("div", {class: "insp-top"}, glyph(account.provider, "tiny"), `${name} account`,
        h("button", {class: "btn ghost sm icon", type: "button", id: "close-inspector", "aria-label": "Close inspector", onclick: closeInspector}, icon("x", "i sm"))),
      h("div", {class: "insp-title"}, h("span", {class: `sdot ${state}`}), h("h2", {text: account.label}),
        h("span", {class: `chip ${state}`, text: STATE_LABEL[state]}),
        account.ultrafast ? ultrafastBadge(account) : null),
      h("p", {class: "insp-sub", title: account.weight !== null && account.weight !== undefined ? `Plan weight ${account.weight}${totalWeight ? ` of ${totalWeight} across regular ${name} accounts` : ""}` : ""},
        planName(account) ? `${planName(account)} plan` : "Plan unknown",
        paused ? ", not counted while paused" : account.reserve ? ", not counted while in reserve"
          : account.weight !== null && account.weight !== undefined && totalWeight ? `, ${percent((Number(account.weight) / totalWeight) * 100)} of the ${name} pool's capacity`
            : ", plan size unknown"),
      banner),
    h("div", {class: "insp-b"},
      h("div", {class: "isec"}, h("h3", {text: "Quota windows"}), quota),
      h("div", {class: "isec"}, h("h3", {text: "Account"}),
        h("dl", {class: "kv"},
          account.drain ? [h("dt", {text: "Drain order"}), h("dd", {text: account.drain.note})] : null,
          canSignIn ? [h("dt", {text: "Last sign-in"}), h("dd", {}, lastSignIn ? [when(lastSignIn), h("span", {class: "kv-sub"}, poolTime(lastSignIn))] : h("span", {class: "muted", text: "Not recorded yet"}))] : null,
          h("dt", {text: "Access token"}), h("dd", {}, state === "signin" ? h("span", {class: "bad-text", text: "Rejected by the provider"})
            : expiry ? [h("span", {class: expiry < new Date() ? "bad-text" : "", text: `${expiry < new Date() ? "Expired" : "Expires"} ${when(expiry)}`}), h("span", {class: "kv-sub"}, poolTime(expiry))] : h("span", {class: "muted", text: "Unknown"})),
          canSignIn ? [h("dt", {text: "Sign-ins · 30 days"}), h("dd", {class: "num", text: String(account.auth?.reauth_count_30d ?? 0)})] : null,
          ["codex", "claude"].includes(account.provider) ? [h("dt", {text: "Banked resets"}), h("dd", {}, resetLine(account))] : null,
          account.provider === "claude" ? [h("dt", {text: "Fable resets"}), h("dd", {}, fableLine(account))] : null,
          account.stand_in ? [h("dt", {text: "Astra and Sol"}), h("dd", {}, h("span", {class: "bad-text", text: "Answered by a weaker model"}),
            sub(`Since ${when(new Date(account.stand_in.since))}, last seen ${when(new Date(account.stand_in.last_seen))}`))] : null,
          account.ultrafast_check?.checked_at ? [h("dt", {text: "Ultrafast check"}), h("dd", {},
            `${Math.round(account.ultrafast_check.tok_s ?? 0)} tokens a second`, sub(`Checked ${when(new Date(account.ultrafast_check.checked_at * 1000))}`))] : null,
          h("dt", {text: "Models"}), h("dd", {}, offered.length ? h("details", {class: "models-fold", open: inspectorModelsOpen, ontoggle: (event) => { inspectorModelsOpen = event.currentTarget.open; }},
            h("summary", {}, h("span", {}, `${offered.length} offered`, catalog.length ? h("span", {class: "muted", text: onCount === offered.length ? ", all on" : `, ${onCount} on`}) : null), icon("chev", "i xs chev")),
            h("div", {class: "modelchips"}, offered.slice(0, 24).map((model) => h("span", {class: enabled.get(model) === false ? "off" : "", title: enabled.get(model) === false ? "Off in the catalog" : "", text: model})),
              offered.length > 24 ? h("span", {text: `+${offered.length - 24}`}) : null))
            : h("span", {class: "muted", text: "None offered"})))),
      h("div", {class: "isec"}, h("h3", {text: routingWindow === "24h" ? "Last 24 hours" : "Last hour"}),
        !currentTraffic() ? h("p", {class: "note-p", text: poolWindowLoads.has(routingWindow) ? "Loading traffic…" : "Traffic data is unavailable right now."})
          : usage ? [
            h("div", {class: "stats three"},
              h("div", {class: "stat"}, h("div", {class: "k", text: "Requests"}), h("div", {class: "v num", text: formatCount(usage.requests)}), h("div", {class: "d", text: `${percent(share)} of ${name}`})),
              h("div", {class: "stat"}, h("div", {class: "k", text: "Errors"}), h("div", {class: `v num ${errorTone(usage.requests ? (usage.errors / usage.requests) * 100 : 0) === "bad" ? "bad-text" : ""}`.trim(), text: formatCount(usage.errors)})),
              h("div", {class: "stat"}, h("div", {class: "k", text: "Last request"}), h("div", {class: "v mono-v", text: usage.last_model || "—"}), h("div", {class: "d", text: when(toDate(usage.last_at))}))),
            edges.length ? h("div", {class: "mini-ev gap-top"}, edges.slice(0, 6).map((edge) => {
              const client = clients.get(edge.client);
              if (!client) return null;
              return h("div", {class: "cl"}, h("span", {class: "ci"}, icon(appIcon(client.app), "i")), h("span", {text: client.app}),
                h("span", {class: "muted dname", text: `${client.device.name} · ${formatCount(edge.requests)}`}));
            })) : null,
          ] : h("p", {class: "note-p", text: state === "reserve" ? "No requests. Reserve accounts wait until regular accounts run out."
            : state === "paused" ? "No requests. Paused accounts take none." : `No requests in the ${windowWords()}.`})),
      canSignIn ? h("div", {class: "isec"}, h("h3", {}, h("span", {text: "Recent sign-in events"}), h("a", {href: "#signins", id: "inspector-view-activity", class: "muted", onclick: openHistory}, "View all")),
        h("div", {id: "inspector-activity"}, activityList(account.id))) : null),
    inspectorFooter(account, state, {resetButton, fableButton, reserveButton, pauseButton, canSignIn, movable, openHistory}));
  inspector.querySelector(".insp-b").scrollTop = scroll;
  if (focused) {
    const target = element(focused);
    (target && !target.disabled ? target : inspector).focus({preventScroll: true});
  }
  if (canSignIn) loadActivity(account.id);
}

function getActivityCache(id) {
  const cached = activityCache.get(id);
  if (!cached) return undefined;
  activityCache.delete(id);
  activityCache.set(id, cached);
  return cached;
}

function setActivityCache(id, entry) {
  activityCache.delete(id);
  activityCache.set(id, entry);
  while (activityCache.size > ACTIVITY_CACHE_MAX) {
    const oldest = activityCache.keys().next().value;
    activityCache.delete(oldest);
  }
}

function activityList(id) {
  const cached = getActivityCache(id);
  if (!cached) return h("p", {class: "note-p", role: "status", text: "Loading sign-in activity…"});
  if (cached.error) return h("div", {},
    h("p", {class: "note-p", role: "status", text: "Could not load sign-in activity."}),
    h("button", {class: "btn sm", id: "inspector-retry-activity", type: "button", onclick: () => loadActivity(id, true)}, "Try again"));
  const events = cached.events.filter((event) => !isTokenUpdate(event));
  if (!events.length) {
    // The list reads the latest page of the log, so say that rather than "never".
    return h("p", {class: "note-p", text: "None in the recent log."});
  }
  return h("div", {class: "mini-ev"}, events.slice(0, 5).map((event) => h("div", {},
    h("i", {class: `evd ${eventTone(event)}`}), h("span", {text: historyEvent(event)}), h("span", {class: "muted", text: when(toDate(event.occurred_at))}))));
}

const poolActivityLoads = new Set();
async function loadActivity(id, retry = false) {
  const cached = getActivityCache(id);
  if (poolActivityLoads.has(id) || (cached && !retry && Date.now() - cached.at < 60000)) return;
  poolActivityLoads.add(id);
  if (!cached || cached.error) {
    activityCache.delete(id);
    if (selectedAccount === id) {
      const retryFocused = document.activeElement?.id === "inspector-retry-activity";
      element("inspector-activity")?.replaceChildren(activityList(id));
      if (retryFocused) element("inspector-view-activity")?.focus({preventScroll: true});
    }
  }
  try {
    const events = await request(`/api/auth/history?${new URLSearchParams({account: id, before: 0})}`);
    setActivityCache(id, {at: Date.now(), events});
  } catch {
    setActivityCache(id, {at: Date.now(), error: true});
  } finally { poolActivityLoads.delete(id); }
  if (selectedAccount === id) element("inspector-activity")?.replaceChildren(activityList(id));
}

function bankedResets(account) {
  return ["codex", "claude"].includes(account.provider) && account.resets?.available > 0 ? account.resets : null;
}

function resetTitle(account) {
  const resets = bankedResets(account);
  const expiry = toDate(resets.next_expiry);
  return `${plural(resets.available, "banked reset")}${expiry ? `, the soonest expires ${when(expiry)}` : ""}. Select the account to use one.`;
}

function resetLine(account) {
  const resets = bankedResets(account);
  if (!resets) return h("span", {class: "muted", text: account.resets ? "None" : "Not read yet"});
  const expiry = toDate(resets.next_expiry);
  const day = expiry?.toLocaleDateString(undefined, {month: "short", day: "numeric"});
  return [h("span", {class: "num", text: String(resets.available)}), day ? sub(`Next expires ${day}`, `The soonest expires ${when(expiry)}`) : null];
}

function fableResets(account) {
  return account.provider === "claude" && account.fable_resets?.available > 0 ? account.fable_resets : null;
}

// What a Fable reset would give back now, from the account's last usage read: the Fable cap and, on Team seats, the
// 5-hour window. The hub checks Anthropic's live figures again before it claims one.
function fableRefills(account) {
  const resets = fableResets(account);
  if (!resets) return [];
  const used = (name) => Number(account.quota?.[name]?.used ?? NaN);
  const fable = Object.keys(account.quota ?? {}).find(isFable);
  const refills = [];
  if (!fable || !(used(fable) <= 0)) refills.push("fable");
  if (resets.clears_session && !(used("Session") <= 0)) refills.push("session");
  return refills;
}

function fableEffect(account) {
  const refills = fableRefills(account);
  const fable = Object.keys(account.quota ?? {}).find(isFable);
  const fableUsed = fable ? Math.round(Number(account.quota[fable].used)) : null;
  if (!refills.length) return fableResets(account)?.clears_session ? "Nothing to refill: no Fable used this week and the 5-hour window isn't spent" : "Nothing to refill: no Fable used this week";
  const parts = [];
  if (refills.includes("fable")) parts.push(`refills Fable${Number.isFinite(fableUsed) ? ` (${fableUsed}% used)` : ""} and returns what Fable used to the week`);
  if (refills.includes("session")) parts.push("resets the 5-hour window");
  return parts.join(", ");
}

function fableTitle(account) {
  const resets = fableResets(account);
  const expiry = toDate(resets.next_expiry);
  return `${plural(resets.available, "Fable reset")}${expiry ? `, the soonest expires ${when(expiry)}` : ""}. Using one ${fableEffect(account).replace(/^Nothing/, "would do nothing now. Nothing")}.`;
}

function fableLine(account) {
  const resets = fableResets(account);
  if (!resets) return h("span", {class: "muted", text: account.fable_resets ? "None" : "Not read yet"});
  const expiry = toDate(resets.next_expiry);
  const day = expiry?.toLocaleDateString(undefined, {month: "short", day: "numeric"});
  return [h("span", {class: "num", text: String(resets.available)}), day ? sub(`Next expires ${day}`, `The soonest expires ${when(expiry)}`) : null,
    h("span", {class: `muted fab-effect${fableRefills(account).length ? "" : " idle"}`, text: fableEffect(account)})];
}

function fableResetControl(account) {
  const resets = fableResets(account);
  const useful = fableRefills(account).length > 0;
  const armed = resetArmed?.id === account.id && resetArmed.kind === "fable" && resetArmed.until > Date.now();
  const busy = resetBusy === account.id;
  return h("button", {
    class: `btn reset fable${armed ? " primary" : ""}`, type: "button", id: `inspector-${account.id}-fable-reset`,
    title: useful ? `Uses 1 of ${plural(resets.available, "Fable reset")}: ${fableEffect(account)}. Your weekly reset day stays the same.` : fableEffect(account),
    disabled: Boolean(resetBusy) || !useful, "aria-busy": busy ? "true" : null, onclick: () => useReset(account, "fable"),
  }, icon("reset", "i sm"), busy ? "Resetting…" : resetBusy ? "Reset in progress…" : !useful ? `Fable reset: nothing to refill (${resets.available})`
    : armed ? `Confirm: use 1 of ${plural(resets.available, "Fable reset")}` : `Use Fable reset (${resets.available})`);
}

function resetControl(account, state) {
  const resets = bankedResets(account);
  const armed = resetArmed?.id === account.id && resetArmed.kind === "standard" && resetArmed.until > Date.now();
  const busy = resetBusy === account.id;
  const button = h("button", {
    class: `btn reset${armed || state === "limit" ? " primary" : ""}`, type: "button", id: `inspector-${account.id}-reset`,
    title: `Puts ${account.label}'s usage limits back to full now. Uses 1 of ${plural(resets.available, "banked reset")}; it never buys one.`,
    disabled: Boolean(resetBusy), "aria-busy": busy ? "true" : null, onclick: () => useReset(account, "standard"),
  }, icon("reset", "i sm"), busy ? "Resetting…" : resetBusy ? "Reset in progress…" : armed ? `Confirm: use 1 of ${resets.available}` : `Use reset (${resets.available})`);
  return button;
}

async function useReset(account, kind = "standard") {
  if (resetBusy) return;
  if (!(resetArmed?.id === account.id && resetArmed.kind === kind && resetArmed.until > Date.now())) {
    const armed = resetArmed = {id: account.id, kind, until: Date.now() + 5000};
    renderInspector();
    setTimeout(() => { if (resetArmed === armed) { resetArmed = null; renderInspector(); } }, 5100);
    return;
  }
  resetArmed = null;
  resetBusy = account.id;
  renderInspector();
  try {
    const result = await request(`/api/accounts/${account.id}/reset`, kind === "fable" ? {kind} : {}, 90000);
    const noun = kind === "fable" ? "Fable reset" : "banked reset";
    notice(`${result.message} ${result.available ? `${plural(result.available, noun)} left.` : `No ${noun}s left.`}`, "success");
    await settle(result.settle);
  } catch (error) { notice(error); }
  finally { resetBusy = null; renderInspector(); }
}

// Moves the account on screen at once, then asks the hub; a failure puts it back.
async function toggleReserve(id) {
  const account = findAccount(id);
  if (!account || pendingReserve.has(id)) return;
  const reserve = !account.reserve;
  pendingReserve.set(id, reserve);
  account.reserve = reserve;
  renderPage();
  let result = null;
  try {
    result = await request(`/api/accounts/${id}/reserve`, {reserve});
    notice(`${account.label} moved to ${reserve ? "reserve" : "the regular pool"}.`, "success");
  } catch (error) {
    notice(error);
  }
  pendingReserve.delete(id);
  const current = findAccount(id);
  if (current && !result) current.reserve = !reserve;
  ++refreshGeneration; // a status read that left before the move would show it undone
  renderPage();
  if (result) settle(result.settle); else refresh(true);
}

// Pauses or resumes the account on screen at once, then asks the hub; a failure puts it back.
async function togglePause(id) {
  const account = findAccount(id);
  if (!account || pendingPause.has(id)) return;
  const paused = !isPaused(account);
  pendingPause.set(id, paused);
  account.enabled = !paused;
  renderPage();
  let result = null;
  try {
    result = await request(`/api/accounts/${id}/pause`, {paused});
    notice(paused ? `${account.label} paused. It takes no requests until you resume it.` : `${account.label} resumed.`, "success");
  } catch (error) {
    notice(error);
  }
  pendingPause.delete(id);
  const current = findAccount(id);
  if (current && !result) current.enabled = paused;
  ++refreshGeneration; // a status read that left before the change would show it undone
  renderPage();
  if (result) settle(result.settle); else refresh(true);
}

// ---------------------------------------------------------------------------
// Models page: one table per provider, with only that provider's accounts as columns.
// ---------------------------------------------------------------------------

function ultrafastAccounts(provider, id) {
  return accounts(provider).filter((account) => account.enabled !== false && (account.ultrafast_models ?? []).includes(id));
}

// Whether the hub's morning speed check found the account is really served at Ultrafast. Unchecked counts as yes.
function ultrafastDelivered(account) {
  return account.ultrafast_check?.verdict !== "not_delivering";
}

const canServeUltrafast = (account) => ["ready", "reserve"].includes(accountState(account)) && ultrafastDelivered(account);

function speedPill(kind, label, title, glyphPath) {
  const pill = h("span", {class: `speed ${kind}`, title});
  if (glyphPath === "bolt") pill.append(icon("bolt", ""));
  else if (glyphPath) {
    const mark = svg("svg", {viewBox: "0 0 16 16", "aria-hidden": "true"});
    mark.append(svg("path", {d: glyphPath}));
    pill.append(mark);
  }
  pill.append(label);
  return pill;
}

// Every speed a model can run at, left to right: Standard always, Fast when the catalog offers priority,
// Ultrafast when the hub routes it to an entitled account.
function modelSpeeds(provider, id, model) {
  // Standard is implied (every model runs at it, as the legend says); only the extra speeds are tagged.
  const pills = [];
  if ((model.service_tiers ?? []).some((tier) => tier.id === "priority")) {
    pills.push(speedPill("fast", "Fast", `Fast (priority processing) · any ${providerInfo(provider).name} account`, "M3 4.5 7 8l-4 3.5M8.5 4.5l4 3.5-4 3.5"));
  }
  const entitled = ultrafastAccounts(provider, id);
  if (entitled.length) {
    const names = entitled.map((account) => account.label).join(", ");
    const states = entitled.map(accountState);
    if (states.every((state) => state === "signin")) {
      // The hub drops the tier from the Codex catalog until the account signs in again.
      pills.push(speedPill("uf blocked", "Ultrafast", `Hidden from the Codex speed menu until ${names} signs in again`, "bolt"));
    } else {
      const serving = entitled.filter(ultrafastDelivered).map((account) => account.label).join(", ");
      const usable = entitled.some(canServeUltrafast);
      const paused = fallbackOn() ? `${names} isn't ready, so Ultrafast requests run as Fast on another account`
        : `Still in the speed menu, but requests are rejected until ${names} is ready`;
      pills.push(speedPill(usable ? "uf" : "uf paused", usable ? "Ultrafast" : fallbackOn() ? "Ultrafast → Fast" : "Ultrafast rejected",
        usable ? `Ultrafast · served by ${serving}` : paused, "bolt"));
    }
  }
  if (!pills.length) return null;
  return h("span", {class: "speeds", "aria-label": `Speeds: ${pills.map((pill) => pill.textContent).join(", ")}`}, pills);
}

// How the hub decided this account has Ultrafast.
const ULTRAFAST_SOURCE = {catalog: "Ultrafast detected from the account's own catalog", plan: "Ultrafast included in the plan", operator: "Ultrafast set by the operator"};

const fallbackOn = () => modelView.fallback?.enabled ?? snapshot?.speed_policy?.ultrafast_fallback !== false;

// "When FD_MF can't take an Ultrafast request": run it as Fast elsewhere, or reject it.
function fallbackControl(names) {
  const policy = snapshot.speed_policy ?? {};
  const on = fallbackOn();
  const busy = Boolean(modelView.fallback);
  const control = h("span", {class: "fallback-ctl", "aria-busy": busy ? "true" : null},
    h("span", {class: "lead", text: `When ${names.join(" and ")} can't take an Ultrafast request`}));
  const seg = h("span", {class: "seg sm", role: "group", "aria-busy": busy ? "true" : null,
    "aria-label": `When ${names.join(", ")} can't take an Ultrafast request`});
  for (const [value, label, hint] of [[true, "Run as Fast", "Serve it as Fast on another account and report the fallback"],
    [false, "Reject", "Fail the request so the client sees an error"]]) {
    const button = h("button", {type: "button", "aria-pressed": String(on === value), title: hint, text: label});
    if (!policy.editable || busy) {
      button.disabled = true;
      button.title = busy ? "Updating the Ultrafast fallback policy…" : "Set tier_policy_path in the hub config to change this.";
    }
    button.addEventListener("click", () => setFallback(value));
    seg.append(button);
  }
  control.append(seg);
  return control;
}

async function setFallback(enabled) {
  if (modelView.fallback || fallbackOn() === enabled) return;
  const previous = {...(snapshot.speed_policy ?? {})};
  modelView.fallback = {enabled, previous};
  snapshot.speed_policy = {...previous, ultrafast_fallback: enabled};
  renderModels();
  try {
    snapshot.speed_policy = await request("/api/speed-policy", {ultrafast_fallback: enabled});
    notice(enabled ? "Ultrafast requests will run as Fast when they can't be served. Each fallback is reported."
      : "Ultrafast requests will be rejected when they can't be served.");
  } catch (error) {
    snapshot.speed_policy = previous;
    notice(`${error.message} Try again when the policy is available.`, "error");
  } finally {
    modelView.fallback = null;
    renderModels();
  }
}

// A card's footer holds only its speed policy: who to fall back to when Ultrafast can't be served, and where speed is chosen.
// Every mark is explained once, in the page legend below the cards.
function speedLegend(provider, models) {
  const fast = models.some((model) => (model.service_tiers ?? []).some((tier) => tier.id === "priority"));
  const entitled = [...new Set(models.flatMap((model) => ultrafastAccounts(provider, model.slug ?? model.id).map((account) => account.label)))];
  if (!fast && !entitled.length) return null;
  const client = provider === "codex" ? "Choose the speed per request in Codex's speed menu." : "Choose the speed per request in your client.";
  return h("div", {class: "speed-legend"},
    entitled.length ? fallbackControl(entitled) : null,
    h("span", {class: "note", text: client}));
}

// The page's one legend: each key is drawn with the same element as the mark it explains. Tags are generic; the
// matrix cells name the accounts. Keys for marks the page doesn't draw are left out.
function renderModelLegend(providerList, catalogs) {
  const every = providerList.flatMap((provider) => catalogs[provider].filter((model) => (model.slug ?? model.id) && model.enabled).map((model) => [provider, model]));
  const fast = every.some(([, model]) => (model.service_tiers ?? []).some((tier) => tier.id === "priority"));
  const seatsFor = ([provider, model]) => ultrafastAccounts(provider, model.slug ?? model.id);
  const served = every.some((entry) => seatsFor(entry).some(canServeUltrafast));
  const stuck = every.some((entry) => { const seats = seatsFor(entry); return seats.length && !seats.some(canServeUltrafast) && !seats.every((seat) => accountState(seat) === "signin"); });
  const lacking = providerList.some((provider) => accounts(provider).some((account) => account.ultrafast && ["ready", "reserve"].includes(accountState(account)) && !ultrafastDelivered(account)));
  const key = (mark, text, kind) => h("div", {class: `lg-item ${kind}`}, h("span", {class: "lg-k"}, mark), h("span", {class: "lg-v", text}));
  const cell = (className, glyph = false) => h("span", {class: `cell ${className}`}, glyph ? icon("bolt", "") : null);
  element("mx-legend").replaceChildren(
    h("div", {class: "lg-group"}, h("div", {class: "lg-h", text: "Speeds"}),
      key(h("span", {class: "speed std", text: "Standard"}), "Every model, on every account. Only extra speeds are tagged", "tag"),
      fast ? key(speedPill("fast", "Fast", "", "M3 4.5 7 8l-4 3.5M8.5 4.5l4 3.5-4 3.5"), "Priority processing, on every account", "tag") : null,
      served ? key(speedPill("uf", "Ultrafast", "", "bolt"), "At least one account serves it", "tag") : null,
      stuck ? key(speedPill("uf paused", fallbackOn() ? "Ultrafast → Fast" : "Ultrafast rejected", "", "bolt"),
        fallbackOn() ? "No account can serve it right now, so it runs as Fast" : "No account can serve it right now, so it's rejected", "tag") : null),
    h("div", {class: "lg-group cells"}, h("div", {class: "lg-h", text: "Accounts"}),
      key(cell("on"), "Ready and offers the model", "cell-key"),
      key(cell("on reserve"), "Reserve account that offers it", "cell-key"),
      key(cell("hollow"), "Offers it but can't serve right now", "cell-key"),
      key(cell("none"), "Doesn't offer it", "cell-key"),
      served ? key(cell("on uf-cell", true), "Serves Ultrafast", "cell-key") : null,
      lacking ? key(cell("on uf-cell off", true), "Entitled to Ultrafast, but OpenAI isn't delivering it", "cell-key") : null),
    h("p", {class: "lg-note"}, icon("info", "i sm"), "Changes apply to every device. Restart apps with a cached model picker, such as Codex desktop."));
}

// Re-renders keep the row being looked at (`anchorId`, else the focused control, else the first switch on screen)
// at the same height on screen, so rows above it changing size or leaving the view don't move the page.
function renderModels(anchorId = "") {
  if (!snapshot) return;
  const focusedId = document.activeElement && element("models").contains(document.activeElement)
    ? document.activeElement.id : "";
  const anchor = element("models").hidden ? null : (anchorId && element(anchorId)) || (focusedId && element(focusedId))
    || [...element("matrices").querySelectorAll("button.switch")].find((toggle) => toggle.getBoundingClientRect().bottom > 0);
  const anchorTop = anchor?.id ? anchor.getBoundingClientRect().top : null;
  for (const wrap of element("matrices").querySelectorAll(".mx-wrap")) {
    const provider = wrap.closest(".mx-card")?.dataset.provider;
    if (provider) modelView.scroll.set(provider, {left: wrap.scrollLeft, top: wrap.scrollTop});
  }
  const catalogs = snapshot.models ?? {};
  const providerList = Object.keys(catalogs).sort((a, b) => providerRank(a) - providerRank(b));
  const all = providerList.flatMap((provider) => catalogs[provider].filter((model) => model.slug ?? model.id));
  const on = all.filter((model) => model.enabled).length;
  element("models-subtitle").textContent = `One catalog for every device. ${on} of ${plural(all.length, "model")} ${on === 1 ? "is" : "are"} on.`;
  const catalogTime = toDate(snapshot.last_catalog_refresh);
  element("catalog-time").textContent = catalogTime ? `Catalog refreshed ${when(catalogTime)}` : "";
  element("model-show").replaceChildren(...[["all", `All ${all.length}`], ["on", `On ${on}`], ["off", `Off ${all.length - on}`]].map(([value, label]) =>
    h("button", {type: "button", id: `model-show-${value}`, "aria-pressed": String(modelView.show === value),
      onclick: () => { modelView.show = value; modelView.kept.clear(); saveModelPreferences(); renderModels(); }}, label)));
  const term = modelView.filter.toLowerCase().trim();
  const cards = [];
  // Under "All", models that are off fold away below the ones that are on. A model switched in this view keeps the
  // group it was drawn in until the filter changes, so its row never jumps into or out of the fold under the pointer.
  modelView.open ??= new Set();
  const lastGroup = modelView.groups ?? new Map();
  modelView.groups = new Map();
  for (const provider of providerList) {
    const columns = sortAccounts(accounts(provider));
    const models = catalogs[provider].filter((model) => model.slug ?? model.id);
    // The availability most on models share is said once, in the card header; a row says it only when it differs.
    const availabilityOf = (id) => {
      const offering = columns.filter((account) => (account.models ?? []).includes(id));
      const ready = offering.filter((account) => accountState(account) === "ready").length;
      const reserve = offering.filter((account) => accountState(account) === "reserve").length;
      return !offering.length ? "No account offers it" : ready || reserve ? `${ready} ready${reserve ? ` + ${reserve} reserve` : ""}` : "None ready";
    };
    const tally = new Map();
    for (const model of models) if (model.enabled) { const key = availabilityOf(model.slug ?? model.id); tally.set(key, (tally.get(key) ?? 0) + 1); }
    const common = [...tally.entries()].sort((a, b) => b[1] - a[1])[0]?.[0] ?? null;
    const notReady = columns.filter((account) => !["ready", "reserve"].includes(accountState(account)));
    let differs = false;
    let tagged = false;
    const rows = [];
    const folded = [];
    const grouping = modelView.show === "all" && !term;
    for (const model of models) {
      const id = model.slug ?? model.id;
      const offering = columns.filter((account) => (account.models ?? []).includes(id));
      const kept = modelView.kept.has(`${provider}/${id}`);
      const group = kept && lastGroup.has(`${provider}/${id}`) ? lastGroup.get(`${provider}/${id}`) : model.enabled ? "on" : "off";
      modelView.groups.set(`${provider}/${id}`, group);
      if (modelView.show === "on" && !model.enabled && !kept) continue;
      if (modelView.show === "off" && model.enabled && !kept) continue;
      if (term && ![id, model.display_name, provider, ...offering.map((account) => account.label)].join(" ").toLowerCase().includes(term)) continue;
      const ready = offering.filter((account) => accountState(account) === "ready").length;
      const entitled = ultrafastAccounts(provider, id);
      const reserve = offering.filter((account) => accountState(account) === "reserve").length;
      const toggle = h("button", {class: "switch", type: "button", role: "switch", id: `model-${provider}-${id}`, "aria-checked": String(Boolean(model.enabled)),
        "aria-busy": pendingModels.has(`${provider}/${id}`) ? "true" : null, "aria-label": `${model.display_name || id} on every device`});
      toggle.addEventListener("click", () => toggleModel(provider, id, model, toggle));
      const cells = columns.map((account) => {
        const state = accountState(account);
        const mark = !(account.models ?? []).includes(id) ? h("span", {class: "cell none", title: `${account.label} doesn't offer ${id}`})
          : entitled.includes(account) && ["ready", "reserve"].includes(state) && !ultrafastDelivered(account)
            ? h("span", {class: "cell on uf-cell off", title: `${account.label} is entitled to Ultrafast but isn't getting it from OpenAI, so it serves Standard and Fast`}, icon("bolt", ""))
          : entitled.includes(account) && ["ready", "reserve"].includes(state)
            ? h("span", {class: "cell on uf-cell", title: `${account.label}${state === "reserve" ? " (reserve)" : ""} serves Standard, Fast and Ultrafast`}, icon("bolt", ""))
          : state === "ready" ? h("span", {class: "cell on", title: `${account.label} is ready`})
            : state === "reserve" ? h("span", {class: "cell on reserve", title: `${account.label} is in reserve`})
              : h("span", {class: "cell hollow", title: `${account.label}: ${STATE_LABEL[state]}`});
        return h("td", {class: `acc dimmable${notReady.includes(account) ? " idle" : ""}`}, mark);
      });
      const phrase = model.enabled ? availabilityOf(id) : null;
      const availability = !model.enabled || phrase === common ? null
          : phrase === "None ready" ? h("span", {class: "bad-text", text: phrase})
            : !offering.length ? h("span", {class: "muted", text: phrase})
              : [h("b", {text: `${ready} ready`}), reserve ? h("span", {class: "muted", text: ` + ${reserve} reserve`}) : null];
      const row = h("tr", {class: model.enabled ? "" : "off"},
        h("td", {class: "stick s1"}, toggle),
        h("td", {class: "stick s2 dimmable"}, h("div", {class: "mname"}, h("b", {text: model.display_name || id}), h("span", {class: "mono", text: id}))),
        h("td", {class: "dimmable speeds-cell"}, model.enabled ? modelSpeeds(provider, id, model) : null),
        cells,
        h("td", {class: "served dimmable"}, availability));
      if (availability) differs = true;
      if (row.querySelector(".speeds-cell")?.children.length) tagged = true;
      (grouping && group === "off" ? folded : rows).push(row);
    }
    if (!rows.length && !folded.length) continue;
    const span = columns.length + 4;
    const open = modelView.open.has(provider);
    if (folded.length) {
      rows.push(h("tr", {class: "fold-row"}, h("td", {colspan: span},
        h("button", {class: "fold-btn", type: "button", id: `models-fold-${provider}`, "aria-expanded": String(open),
          onclick: () => { if (modelView.open.has(provider)) modelView.open.delete(provider); else modelView.open.add(provider); renderModels(`models-fold-${provider}`); }},
        icon("chev", "i xs chev"), open ? `Hide ${plural(folded.length, "model")} that ${folded.length === 1 ? "is" : "are"} off` : `${plural(folded.length, "more model")}, off on every device`))));
      if (open) rows.push(...folded);
    }
    const head = h("thead", {}, h("tr", {},
      h("th", {class: "stick s1 w-on", text: "On"}), h("th", {class: "stick s2", text: "Model"}), h("th", {class: "w-speed", text: "Extra speeds"}),
      columns.map((account) => {
        const state = accountState(account);
        // Accounts that can't serve right now are dimmed, and their state is said here once rather than on every row.
        return h("th", {class: `acc${notReady.includes(account) ? " idle" : ""}`, title: `${account.label} · ${STATE_LABEL[state]}`},
          h("span", {class: "an"}, h("span", {class: `sdot ${state}`}), h("span", {class: "an-t", text: account.label})),
          notReady.includes(account) ? h("span", {class: `an-s ${state}`, text: STATE_LABEL[state]}) : h("span", {class: `as ${state}`, text: STATE_LABEL[state]}));
      }),
      h("th", {class: "w-avail", text: "Availability"})));
    const onCount = models.filter((model) => model.enabled).length;
    cards.push(h("div", {class: "card mx-card", dataset: {provider}},
      h("div", {class: "cardh"}, glyph(provider, "tiny"), h("h2", {text: providerInfo(provider).name}),
        h("span", {class: "meta", text: `${onCount} of ${plural(models.length, "model")} on, ${plural(columns.length, "account")}`}),
        common && onCount ? h("span", {class: "mx-common"}, h("span", {class: "muted", text: "Models that are on: "}), h("b", {text: common}), h("span", {class: "muted", text: tally.get(common) < onCount ? " unless noted" : ""})) : null),
      h("div", {class: "mx-wrap"}, h("table", {class: `mx${differs ? "" : " same-avail"}${tagged ? "" : " no-speeds"}`}, head, h("tbody", {}, rows))),
      speedLegend(provider, models)));
  }
  if (!cards.length) {
    const empty = !all.length ? "The catalog is empty. Refresh it to load models."
      : term ? "No models match this filter."
      : modelView.show === "on" ? "No models are on."
        : modelView.show === "off" ? "No models are off."
          : "No models match the current view.";
    cards.push(h("div", {class: "card empty-card", text: empty}));
  }
  element("matrices").replaceChildren(...cards);
  renderModelLegend(providerList, catalogs);
  for (const wrap of element("matrices").querySelectorAll(".mx-wrap")) {
    const provider = wrap.closest(".mx-card")?.dataset.provider;
    const position = provider && modelView.scroll.get(provider);
    if (position) { wrap.scrollLeft = position.left; wrap.scrollTop = position.top; }
  }
  if (focusedId) element(focusedId)?.focus({preventScroll: true});
  const moved = anchorTop === null ? null : element(anchor.id);
  if (moved) window.scrollBy(0, moved.getBoundingClientRect().top - anchorTop);
}

function catalogModel(provider, id) {
  return (snapshot?.models?.[provider] ?? []).find((model) => (model.slug ?? model.id) === id) ?? null;
}

// Flips the switch at once. Toggles queue so each one sends the revision the previous one returned,
// letting several models be switched in a row without a conflict or a wait for the whole status.
function toggleModel(provider, id, model, toggle) {
  const key = `${provider}/${id}`;
  if (toggle.getAttribute("aria-busy") === "true" || pendingModels.has(key)) return;
  const enabled = toggle.getAttribute("aria-checked") !== "true";
  const entry = catalogModel(provider, id);
  if (entry) entry.enabled = enabled;
  pendingModels.set(key, enabled);
  modelView.kept.add(key);
  renderModels(toggle.id);
  modelQueue = modelQueue.then(async () => {
    let result = null;
    let failure = null;
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        result = await request("/api/models", {provider, id, enabled, revision: snapshot.model_revision});
        if (result.revision) snapshot.model_revision = result.revision;
        break;
      } catch (error) {
        failure = error;
        if (error.status !== 409 || attempt > 0) break;
        await refresh(true);
      }
    }
    pendingModels.delete(key);
    if (result) {
      notice(`${model.display_name || id} ${enabled ? "is on" : "is off"} for every device.`, "success");
    } else {
      // The hub kept the old setting, so show it even if the read below fails too.
      const current = catalogModel(provider, id);
      if (current) current.enabled = !enabled;
      await refresh(true);
      notice(failure?.status === 409
        ? `${model.display_name || id} changed on another device. The current setting is shown; try again if needed.`
        : `${failure?.message || "The model setting could not be saved."} Refresh and try again.`);
    }
    ++refreshGeneration; // drop a status read that left before this change
    if (page === "models") renderModels(toggle.id);
  });
  modelQueue.then(() => refresh(true));
}

// ---------------------------------------------------------------------------
// Sign-ins page
// ---------------------------------------------------------------------------

const authAccounts = () => sortAccounts(accounts().filter((account) => SIGN_IN_PROVIDERS.includes(account.provider)))
  .sort((a, b) => providerRank(a.provider) - providerRank(b.provider));
const historyView = {pending: null, rowsKey: "", loadedQuery: "", chipsKey: "", tilesKey: "", timelineKey: "", timelineRequest: null, ids: new Set()};
const ATTEMPT_EVENTS = ["started", "completed", "cancelled", "expired", "failed", "interrupted"];

function renderSignins() {
  if (!snapshot) return;
  const list = authAccounts();
  const needing = list.filter((account) => account.requires_sign_in);
  const completed = list.reduce((total, account) => total + (account.auth?.reauth_count_30d || 0), 0);
  const started = toDate(snapshot.auth_tracking_started_at);
  element("signins-subtitle").textContent = `Sign-ins and token renewals for every account${started ? `, tracked since ${dayLabel(started)}` : ""}.`;
  const attempt = (timelineEvents ?? []).find((event) => ATTEMPT_EVENTS.includes(event.event));
  const attemptWords = {started: "started", completed: attempt?.action === "add" ? "added" : "signed in", cancelled: "cancelled", expired: "window expired", failed: "failed", interrupted: "interrupted"};
  const renewedEvents = timelineEvents ? timelineEvents.filter((event) => event.event === "token_refreshed") : null;
  const renewals = renewedEvents ? renewedEvents.length : null;
  const renewedAccounts = renewedEvents ? new Set(renewedEvents.map((event) => event.account_id)).size : 0;
  const lastRenewal = renewedEvents?.[0] ? toDate(renewedEvents[0].occurred_at) : null;
  const tilesKey = JSON.stringify([needing.map((account) => [account.id, account.label]), completed,
    attempt ? [attempt.id, attempt.event, attempt.occurred_at, attempt.action, attempt.label] : null,
    renewals, Boolean(timelineEvents), new Date().toDateString()]);
  if (tilesKey !== historyView.tilesKey) {
    historyView.tilesKey = tilesKey;
    element("signin-tiles").replaceChildren(
      h("div", {class: `kpi ${needing.length ? "alert" : ""}`.trim()}, h("div", {class: "k", text: "Needs sign-in now"}),
        h("div", {class: "kpi-row"}, h("div", {class: "v num", text: String(needing.length)}),
          needing.length ? h("button", {class: "btn sm primary", type: "button", onclick: () => openSignIn(needing[0])}, icon("key", "i sm"), needing.length > 1 ? `Sign in to ${needing[0].label}` : "Sign in again") : null),
        h("div", {class: "d", text: needing.length ? needing.map((account) => account.label).join(", ") : "Every account is signed in"})),
      h("div", {class: "kpi"}, h("div", {class: "k", text: "Token renewals\u00a0·\u00a07\u00a0days"}),
        h("div", {class: "v num", text: renewals === null ? "—" : formatCount(renewals)}),
        h("div", {class: "d", text: !timelineEvents ? "Loading…" : renewals ? `Across ${plural(renewedAccounts, "account")}, last at ${when(lastRenewal)}` : "None this week"})),
      h("div", {class: "kpi"}, h("div", {class: "k", text: "Signed in again\u00a0·\u00a030\u00a0days"}),
        h("div", {class: "v num", text: String(completed)}),
        h("div", {class: "d", text: attempt ? `Last attempt: ${attempt.label}, ${attemptWords[attempt.event]} ${when(toDate(attempt.occurred_at))}` : timelineEvents ? "No sign-in attempts this week" : "Loading…"})));
  }
  // With no sign-ins or sign-outs to list, the log would open empty: show the token renewals instead, until the owner
  // chooses for themselves.
  if (!historyView.tokensChosen && !historyTokens && timelineEvents?.length && !timelineEvents.some((event) => !isTokenUpdate(event))) {
    historyTokens = true;
    historyView.tokensAuto = true;
    loadHistory(false);
  }
  renderHistoryChips();
  renderTimeline();
}

function eventTone(event) {
  if (["completed", "sign_in_restored"].includes(event.event)) return "good";
  if (event.event === "sign_in_required") return "bad";
  if (["started", "native_opened", "callback_received"].includes(event.event)) return "acc";
  if (["cancelled", "expired", "failed", "interrupted"].includes(event.event)) return "warn";
  return "hollow";
}

function historyEvent(event) {
  const labels = {started: event.action === "add" ? "Account sign-in started" : "Sign-in started",
    completed: event.action === "add" ? "Account added" : "Signed in again",
    native_opened: "Opened in PoolPilot for Mac", callback_received: "Provider sign-in received",
    cancelled: "Sign-in cancelled", expired: "Sign-in window expired", failed: "Sign-in failed",
    interrupted: "Interrupted by a restart", observed: "Account first seen",
    token_expiry_updated: "Token expiry reported", access_token_expired: "Access token expired",
    token_refreshed: "Token renewed", sign_in_required: "Needs sign-in",
    sign_in_restored: "Account ready again"};
  return labels[event.event] || event.event;
}

// What the provider said when it refused the token, and how the sign-out sits against earlier events.
function signOutLines(event) {
  const detail = event.detail;
  if (event.event !== "sign_in_required" || !detail) return [];
  const company = {codex: "OpenAI", claude: "Anthropic"}[event.provider] || "Provider";
  const gap = (from) => {
    const seconds = event.occurred_at - from;
    return seconds < 60 ? `${Math.max(0, Math.round(seconds))} s` : span(seconds);
  };
  const said = [detail.message && `“${detail.message}”`, detail.code && `(${detail.code})`].filter(Boolean).join(" ");
  const timing = [
    detail.last_good_request_at && `last good request ${gap(detail.last_good_request_at)} before`,
    detail.signed_in_at && `${gap(detail.signed_in_at)} after sign-in`,
    detail.last_refresh_at && `${gap(detail.last_refresh_at)} after token renewal`,
    detail.previous_sign_out_at && `${gap(detail.previous_sign_out_at)} after the previous sign-out`,
  ].filter(Boolean);
  return [said && `${company}: ${said}`, timing.length && timing.join(" · ").replace(/^./, (c) => c.toUpperCase())].filter(Boolean);
}

const SOURCES = {native: ["Mac app", "app"], menu: ["Mac menu", "menu"], web: ["Web UI", "globe"], proxy: ["Proxy", "hub"]};
function isTokenUpdate(event) {
  return event.action === "observation" && !["sign_in_required", "sign_in_restored"].includes(event.event);
}

function loadTimeline(force) {
  if (historyView.timelineRequest) return historyView.timelineRequest;
  if (!force && timelineEvents && Date.now() - timelineLoadedAt < 60000) return Promise.resolve();
  historyView.timelineRequest = (async () => {
    const since = Date.now() / 1000 - 7 * 86400;
    const events = [];
    let before = 0;
    element("timeline").setAttribute("aria-busy", "true");
    try {
      for (let index = 0; index < 6; index += 1) {
        const batch = await request(`/api/auth/history?${new URLSearchParams({account: "", before})}`);
        events.push(...batch);
        if (batch.length < 50 || batch.at(-1).occurred_at < since) break;
        before = batch.at(-1).id;
      }
      timelineEvents = events;
      timelineRevision += 1;
      timelineLoadedAt = Date.now();
    } catch (error) { notice(`Could not refresh the sign-in timeline. ${error.message}`, "error"); }
    finally {
      historyView.timelineRequest = null;
      element("timeline").removeAttribute("aria-busy");
    }
    if (page === "signins") renderSignins();
  })();
  return historyView.timelineRequest;
}

function renderTimeline() {
  const box = element("timeline");
  if (!snapshot) return;
  const key = JSON.stringify([Math.floor(Date.now() / 60000), box.clientWidth, snapshot.auth_tracking_started_at,
    authAccounts().map((account) => [account.id, account.label, accountState(account), signInSince(account)?.getTime()]),
    timelineRevision, timelineEvents ? timelineEvents.length : -1, timelineEvents?.[0]?.id ?? 0]);
  if (key === historyView.timelineKey) return;
  historyView.timelineKey = key;
  const end = Date.now() / 1000;
  const tracking = Number(snapshot.auth_tracking_started_at) || 0;
  const start = Math.max(end - 7 * 86400, Math.min(tracking, end - 3600));
  const short = end - start < 48 * 3600;
  element("timeline-title").textContent = start > end - 7 * 86400 + 60 ? "Since tracking began" : "Last 7 days";
  element("timeline-range").textContent = `${when(toDate(start))} – now`;
  const position = (time) => `${(((time - start) / (end - start)) * 100).toFixed(3)}%`;
  const maxTicks = Math.max(2, Math.floor(((box.clientWidth || 900) - 150) / 90));
  const ticks = [];
  if (short) {
    const step = [1, 2, 3, 4, 6, 12].find((hours) => (end - start) / (hours * 3600) <= maxTicks) ?? 24;
    const first = new Date(start * 1000);
    first.setMinutes(0, 0, 0);
    first.setHours(Math.ceil((first.getHours() + 1) / step) * step);
    for (const tick = first; tick.getTime() / 1000 < end - 1800; tick.setHours(tick.getHours() + step)) ticks.push([new Date(tick), clockTime(tick)]);
  } else {
    const day = new Date(start * 1000);
    day.setHours(24, 0, 0, 0);
    const days = [];
    for (; day.getTime() / 1000 < end - 3 * 3600; day.setDate(day.getDate() + 1)) days.push(new Date(day));
    const every = Math.ceil(days.length / maxTicks);
    days.forEach((date, index) => { if (index % every === 0) ticks.push([date, dayLabel(date)]); });
  }
  const axis = h("div", {class: "tl-axis"}, h("span", {}), h("div", {class: "ticks"},
    ticks.map(([date, label]) => h("span", {vars: {"--x": position(date.getTime() / 1000)}, text: label})),
    h("span", {class: "now", vars: {"--x": "100%"}, text: "now"})));
  const grid = h("div", {class: "gridlines"}, ticks.map(([date]) => h("i", {vars: {"--x": position(date.getTime() / 1000)}})), h("i", {class: "now"}));
  const events = (timelineEvents ?? []).filter((event) => event.occurred_at >= start);
  const byAccount = new Map();
  for (const event of events) {
    if (!byAccount.has(event.account_id)) byAccount.set(event.account_id, []);
    byAccount.get(event.account_id).push(event);
  }
  const lanes = authAccounts().map((account) => {
    const own = (byAccount.get(account.id) ?? []).sort((a, b) => a.occurred_at - b.occurred_at);
    const marks = [];
    let open = null;
    for (const event of own) {
      if (event.event === "sign_in_required") open = event.occurred_at;
      if (open !== null && ["sign_in_restored", "completed"].includes(event.event)) {
        marks.push(h("span", {class: "need", vars: {"--x": position(open), "--r": `${(100 - parseFloat(position(event.occurred_at))).toFixed(3)}%`}}));
        open = null;
      }
    }
    if (account.requires_sign_in) {
      const since = Math.max(start, open ?? (signInSince(account)?.getTime() ?? end * 1000) / 1000);
      // Signed out before the window began: the band runs in from the left edge rather than starting mid-way.
      marks.push(h("span", {class: `need${since <= start + 60 ? " open" : ""}`, vars: {"--x": position(since)}}));
      marks.push(h("span", {class: "flag", text: `Needs sign-in · ${span(end - (signInSince(account)?.getTime() ?? since * 1000) / 1000)}`}));
    }
    // Routine token updates closer than a few pixels merge into one dot (the tooltip counts them), so a busy day never
    // smears into "••••" on a narrow screen.
    const trackWidth = Math.max(120, (box.clientWidth || 900) - (box.clientWidth < 600 ? 160 : 196));
    const near = (8 / trackWidth) * (end - start);
    let cluster = null;
    for (const event of own) {
      const tone = eventTone(event);
      if (tone === "hollow" && cluster && event.occurred_at - cluster.last <= near) {
        cluster.last = event.occurred_at;
        cluster.count += 1;
        cluster.node.title = `${cluster.count} token updates · ${when(toDate(cluster.first))} – ${clockTime(toDate(cluster.last))}`;
        continue;
      }
      const node = h("span", {class: `ev ${tone}`, vars: {"--x": position(event.occurred_at)}, title: [`${historyEvent(event)} · ${when(toDate(event.occurred_at))}`, ...signOutLines(event)].join("\n")});
      cluster = tone === "hollow" ? {first: event.occurred_at, last: event.occurred_at, count: 1, node} : null;
      marks.push(node);
    }
    if (!own.length && !account.requires_sign_in) marks.push(h("span", {class: "empty-lane", text: timelineEvents ? "No events" : ""}));
    return h("div", {class: "lane"},
      h("div", {class: "ln"}, h("span", {class: `sdot ${accountState(account)}`}), h("span", {class: "lname", text: account.label})),
      h("div", {class: "track"}, marks));
  });
  box.replaceChildren(axis, h("div", {class: "lanes"}, grid, lanes.length ? lanes : h("p", {class: "note-p", text: "No Codex or Claude accounts yet."})));
  // The legend keys only the marks drawn in this range, as on Models.
  const drawn = new Set([...box.querySelectorAll(".ev")].map((mark) => [...mark.classList].find((name) => name !== "ev")));
  if (box.querySelector(".need")) drawn.add("bar");
  const keys = [["good", "Signed in"], ["acc", "Sign-in step"], ["warn", "Cancelled or expired"], ["bar", "Needs sign-in"], ["hollow", "Token update"], ["bad", "Signed out"]];
  element("timeline-legend").replaceChildren(...keys.filter(([tone]) => drawn.has(tone)).map(([tone, label]) => h("span", {}, h("i", {class: `evd ${tone}`}), label)));
}

function renderHistoryChips() {
  const list = authAccounts();
  if (historyQuery && !list.some((account) => account.id === historyQuery)) {
    historyQuery = "";
    loadHistory(false);
  }
  const key = JSON.stringify(list.map((account) => [account.id, account.label]));
  const box = element("history-chips");
  // The menu's button names the current filter, so the open menu is the only place the full account list appears.
  const chosen = list.find((account) => account.id === historyQuery);
  element("history-filter-label").textContent = chosen ? chosen.label : "All accounts";
  element("history-filter-extra").hidden = !historyTokens;
  if (key === historyView.chipsKey) {
    for (const button of box.querySelectorAll("button[data-account]")) button.setAttribute("aria-pressed", String(historyQuery === button.dataset.account));
    const toggle = box.querySelector(".toggle");
    toggle.setAttribute("aria-pressed", String(historyTokens));
    toggle.querySelector("use").setAttribute("href", `#i-${historyTokens ? "check" : "plus"}`);
    return;
  }
  historyView.chipsKey = key;
  element("history-chips").replaceChildren(
    ...[["", "All accounts"], ...list.map((account) => [account.id, account.label])].map(([id, label]) =>
      h("button", {class: "fchip", type: "button", dataset: {account: id}, "aria-pressed": String(historyQuery === id), onclick: () => { if (historyQuery === id) return; historyQuery = id; renderHistoryChips(); loadHistory(false); }}, label)),
    h("button", {class: "fchip toggle", type: "button", "aria-pressed": String(historyTokens), onclick: () => { historyView.tokensChosen = true; historyView.tokensAuto = false; historyTokens = !historyTokens; renderHistoryChips(); loadHistory(false); }},
      icon(historyTokens ? "check" : "plus", "i xs"), "Include token updates"));
}

function virtualSpacer(height, cols) {
  const td = h("td", {colspan: cols});
  td.style.height = `${Math.max(0, Math.round(height))}px`;
  return h("tr", {class: "vspacer", "aria-hidden": "true", dataset: {spacer: "true"}}, td);
}

function renderVirtualTable(state, items, renderItem, force = false) {
  const target = element(state.targetId);
  if (!target) return;
  const total = items.length;
  if (!total) {
    state.start = 0;
    state.end = 0;
    state.rendered = false;
    return;
  }
  let start = 0;
  let end = total;
  if (total > VIRTUAL_WINDOW) {
    const rect = typeof target.getBoundingClientRect === "function" ? target.getBoundingClientRect() : null;
    const viewportH = typeof window.innerHeight === "number" && window.innerHeight > 0 ? window.innerHeight : 900;
    const rowH = Math.max(24, state.rowHeight);
    if (rect && Number.isFinite(rect.top)) {
      const topPx = Math.max(0, -rect.top);
      const botPx = Math.max(0, viewportH - rect.top);
      const firstVis = Math.max(0, Math.min(total - 1, Math.floor(topPx / rowH)));
      const lastVis = Math.max(firstVis + 1, Math.min(total, Math.ceil(botPx / rowH)));
      if (!force && state.rendered
        && (state.start === 0 || firstVis >= state.start + VIRTUAL_MARGIN)
        && (state.end === total || lastVis <= state.end - VIRTUAL_MARGIN)) {
        return;
      }
      const center = Math.floor((firstVis + lastVis) / 2);
      start = Math.max(0, Math.min(total - VIRTUAL_WINDOW, center - Math.floor(VIRTUAL_WINDOW / 2)));
      end = Math.min(total, start + VIRTUAL_WINDOW);
    } else {
      start = 0;
      end = VIRTUAL_WINDOW;
    }
  }
  if (!force && state.rendered && start === state.start && end === state.end) return;
  const nodes = [];
  const rowH = Math.max(24, state.rowHeight);
  if (start > 0) nodes.push(virtualSpacer(start * rowH, state.cols));
  for (let i = start; i < end; i++) nodes.push(renderItem(items[i]));
  if (end < total) nodes.push(virtualSpacer((total - end) * rowH, state.cols));
  target.replaceChildren(...nodes);
  state.start = start;
  state.end = end;
  state.rendered = true;
  if (!state.measuredHeight && end > start) {
    const firstRow = start > 0 ? nodes[1] : nodes[0];
    const lastRow = end < total ? nodes[nodes.length - 2] : nodes[nodes.length - 1];
    if (typeof firstRow?.getBoundingClientRect === "function" && typeof lastRow?.getBoundingClientRect === "function") {
      const span = lastRow.getBoundingClientRect().bottom - firstRow.getBoundingClientRect().top;
      if (span > 0) {
        state.rowHeight = Math.max(24, span / (end - start));
        state.measuredHeight = true;
      }
    }
  }
}

function scheduleVirtualTable() {
  if (virtualFrame) return;
  virtualFrame = requestAnimationFrame(() => {
    virtualFrame = 0;
    if (page === "traces" && traceItems.length > VIRTUAL_WINDOW) renderVirtualTable(traceVirtual, traceItems, traceRow, false);
    else if (page === "signins" && historyItems.length > VIRTUAL_WINDOW) renderVirtualTable(historyVirtual, historyItems, historyRow, false);
  });
}

function historyRow(item) {
  const {event, finished, actionable} = item;
  const account = findAccount(event.account_id);
  const [source] = SOURCES[event.source] || SOURCES.proxy;
  const tone = eventTone(event);
  const subs = [];
  if (event.expires_at && event.action === "observation" && event.event !== "access_token_expired") subs.push(`Access token expires ${when(toDate(event.expires_at))}`);
  if (event.expires_at && event.event === "started" && !finished) subs.push(`Sign-in window closes ${when(toDate(event.expires_at))}`);
  subs.push(...signOutLines(event));
  if (Math.abs(event.observed_at - event.occurred_at) > 30) subs.push(`Observed ${when(toDate(event.observed_at))}`);
  // The proxy is the usual source, so only the others are named.
  if (event.source && event.source !== "proxy") subs.push(`Via ${source}`);
  // A routine row (a token update) is one quiet line: its detail sits in a muted column on the right on desktop and
  // in the tooltip on a phone. Other events keep their detail as lines under the event.
  const routine = tone === "hollow";
  return h("tr", {dataset: {event: event.id}, class: routine ? "routine" : "", title: subs.length ? subs.join("\n") : null},
    h("td", {class: "t", text: when(toDate(event.occurred_at))}),
    h("td", {}, h("span", {class: "acc-cell"}, glyph(event.provider || account?.provider, "tiny"), h("span", {text: event.label || account?.label || "Account"}))),
    h("td", {class: "ev-cell"}, h("span", {class: `evtag ${tone}`}, h("i", {class: `evd ${tone}`}), h("b", {text: historyEvent(event)})),
      routine ? null : subs.map((text) => h("span", {class: "ev-sub", text}))),
    h("td", {class: "det"}, routine ? subs.join(". ") : null),
    h("td", {class: "act"}, actionable && account ? h("button", {class: "btn sm primary", type: "button", onclick: () => openSignIn(account)}, "Sign in again") : null));
}

function clearHistoryTable() {
  ++historyGeneration;
  historyView.pending = null;
  historyView.ids = new Set();
  historyView.rowsKey = "";
  historyView.loadedQuery = "";
  historyItems = [];
  historyCursor = 0;
  historyPaged = false;
  historyVirtual.start = 0;
  historyVirtual.end = 0;
  historyVirtual.rendered = false;
  const target = element("history-rows");
  if (target) {
    target.replaceChildren();
    target.removeAttribute("aria-busy");
  }
  const button = element("history-more");
  if (button) {
    button.disabled = false;
    button.removeAttribute("aria-busy");
  }
}

function loadHistory(append) {
  const query = JSON.stringify([historyQuery, historyTokens]);
  if (query !== historyView.loadedQuery) append = false;
  if (historyView.pending?.query === query) return historyView.pending.promise;
  const generation = ++historyGeneration;
  const before = append ? historyCursor : 0;
  const button = element("history-more");
  const target = element("history-rows");
  const pending = {query};
  historyView.pending = pending;
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  button.textContent = append ? "Loading earlier activity…" : "Loading activity…";
  target.setAttribute("aria-busy", "true");
  element("history-status").textContent = append ? "Loading earlier activity…" : "Loading activity…";
  pending.promise = (async () => {
    try {
      const events = await request(`/api/auth/history?${new URLSearchParams({account: historyQuery, before})}`);
      if (generation !== historyGeneration) return;
      const newItems = [];
      const ids = append ? new Set(historyView.ids) : new Set();
      const latestRequired = new Map();
      for (const event of events) if (event.event === "sign_in_required" && !latestRequired.has(event.account_id)) latestRequired.set(event.account_id, event.id);
      const shown = events.filter((event) => historyTokens || !isTokenUpdate(event));
      const key = JSON.stringify([query, shown.map((event) => [event.id, event.event, event.occurred_at, event.expires_at ?? 0]),
        Boolean(events.length), new Date().toDateString(),
        authAccounts().map((account) => [account.id, account.label, account.requires_sign_in])]);
      // Events arrive newest first: once an attempt has ended, its "window closes" note is noise.
      const settled = new Set();
      // Token updates shown on the owner's behalf stay a short list; "Load earlier activity" continues after them.
      const cap = historyView.tokensAuto && !append ? 8 : Infinity;
      // A renewal arrives as two events, "Token renewed" and "Token expiry reported", with the same new expiry; one row says it.
      const absorbed = new Set(shown.filter((event) => event.event === "token_expiry_updated" && shown.some((other) => other.event === "token_refreshed"
        && other.account_id === event.account_id && Math.abs(other.occurred_at - event.occurred_at) < 120 && other.expires_at === event.expires_at)).map((event) => event.id));
      let lastShown = null;
      for (const event of shown) {
        if (newItems.length >= cap) break;
        if (ids.has(event.id)) continue;
        if (absorbed.has(event.id)) { ids.add(event.id); lastShown = event.id; continue; }
        lastShown = event.id;
        ids.add(event.id);
        const finished = settled.has(event.account_id);
        if (["completed", "cancelled", "expired", "failed", "interrupted"].includes(event.event)) settled.add(event.account_id);
        if (event.event === "started") settled.delete(event.account_id);
        const account = findAccount(event.account_id);
        const actionable = Boolean(account?.requires_sign_in && latestRequired.get(event.account_id) === event.id && SIGN_IN_PROVIDERS.includes(account.provider));
        newItems.push({event, finished, actionable});
      }
      const capped = newItems.length >= cap && lastShown !== null;
      historyCursor = capped ? lastShown : events.length ? events.at(-1).id : before;
      historyPaged = Boolean(append);
      historyView.ids = ids;
      historyView.loadedQuery = query;
      if (!append && !newItems.length) {
        historyItems = [];
        historyVirtual.start = 0;
        historyVirtual.end = 0;
        historyVirtual.rendered = false;
        target.replaceChildren(h("tr", {dataset: {empty: "true"}}, h("td", {class: "empty", colspan: 5, text: events.length
          ? "Only token updates on this page. Choose Include token updates under Show to see them." : "No sign-in events recorded yet."})));
      } else if (append) {
        if (newItems.length) {
          historyItems.push(...newItems);
          renderVirtualTable(historyVirtual, historyItems, historyRow, true);
        }
      } else if (key !== historyView.rowsKey || !historyVirtual.rendered) {
        historyItems = newItems;
        renderVirtualTable(historyVirtual, historyItems, historyRow, true);
      }
      historyView.rowsKey = append ? "" : key;
      button.hidden = !capped && events.length < 50;
      element("history-status").textContent = `${plural(historyItems.length, "event")} shown${button.hidden ? "." : ". Earlier activity is available."}`;
    } catch (error) {
      if (generation !== historyGeneration) return;
      element("history-status").textContent = `Could not load ${append ? "earlier " : ""}activity. Try again.`;
      notice(`Could not load sign-in activity. ${error.message}`, "error");
    } finally {
      if (generation === historyGeneration) {
        historyView.pending = null;
        button.disabled = false;
        button.removeAttribute("aria-busy");
        button.textContent = "Load earlier activity";
        target.removeAttribute("aria-busy");
      }
    }
  })();
  return pending.promise;
}

// ---------------------------------------------------------------------------
// Traces page
// ---------------------------------------------------------------------------

// The Traces page's one KPI row: live token rate, the last hour's requests, and the share of requests that ran at a
// different speed, model or effort than asked (from /api/stats). Each cell guards its own source; any may be missing.
function renderTraceKpis() {
  const kpi = (label, value, unit, detail, title, tone = "") => h("div", {class: `kpi ${tone}`.trim(), title},
    h("div", {class: "k"}, ...[label].flat()), h("div", {class: "v num"}, value, unit ? h("small", {text: unit}) : null), [detail].flat().map((line) => h("div", {class: "d", text: line})));
  const live = stats?.live_burn;
  const cached = live?.input_tokens ? Math.round(100 * live.cached_input_tokens / live.input_tokens) : 0;
  const liveCell = live
    ? kpi(`Tokens\u00a0·\u00a0last\u00a0${live.seconds / 60}\u00a0min`, rateCount(live.per_second), "tokens/s",
      live.turns ? [`${compactCount(live.tokens)} in ${plural(live.turns, "turn")}`, `${rateCount(live.output_tokens_per_second)}/s out, ${cached}%\u00a0cached`] : "Idle, no turns finished", live.message)
    : kpi("Tokens\u00a0·\u00a0last\u00a05\u00a0min", "—", "", stats ? "Unavailable right now" : "Loading…");
  const hour = traffic["1h"];
  const hourErrors = hour ? (hour.clients ?? []).reduce((sum, client) => sum + client.errors, 0) : 0;
  const rate = hour?.total ? (hourErrors / hour.total) * 100 : 0;
  const hourCell = hour
    ? kpi("Requests\u00a0·\u00a0last\u00a0hour", formatCount(hour.total), "", hour.total ? `${plural(hourErrors, "error")}, ${rate.toFixed(1)}%` : "No requests", "", errorTone(rate) ? "bad-d" : "")
    : kpi("Requests\u00a0·\u00a0last\u00a0hour", "—", "", routingFailed ? "Traffic unknown" : "Loading…");
  // One tile for requests that didn't run as asked: Ultrafast falling back to Fast is most of it, so it's this tile's
  // caption rather than a second tile in the same warning colour. The 30-day figure is in its tooltip.
  const fidelity = stats?.request_fidelity;
  const share = (value) => value === null || value === undefined ? "—" : `${value}%`;
  const askedLabel = "Didn't run as asked\u00a0·\u00a07\u00a0days";
  let asked;
  if (fidelity) {
    const {"7d": week, "30d": month} = fidelity.windows;
    const since = toDate(fidelity.since);
    const partial = since && Date.now() - since.getTime() < 29 * 86400000;
    const ultra = Number(week.ultrafast_fell_back) || 0;
    const mostly = ultra > (Number(week.fell_back) || 0) / 2;
    asked = kpi(askedLabel, share(week.percent), "", [
      ultra ? `${mostly ? "Mostly" : "Including"} Ultrafast\u00a0→\u00a0Fast: ${formatCount(ultra)} of ${formatCount(week.fell_back)}` : `${formatCount(week.fell_back)} of ${formatCount(week.requests)} requests`,
      ultra ? `${share(week.ultrafast_percent)} of Ultrafast requests ran as Fast` : null].filter(Boolean),
      [`${formatCount(week.fell_back)} of ${formatCount(week.requests)} requests in 7 days.`, week.message,
        `30 days: ${share(month.percent)}, ${formatCount(month.fell_back)} of ${formatCount(month.requests)} requests${partial ? ` since ${dayLabel(since)}` : ""}.`].filter(Boolean).join("\n"),
      degradedTone(week.percent));
  } else {
    asked = kpi(askedLabel, "—", "", stats ? "Unavailable right now" : "Loading…");
  }
  element("trace-kpis").replaceChildren(liveCell, hourCell, asked);
}

// Generation speed by model and requested speed, from /api/stats. The measured rate is what shows whether a speed
// was delivered: OpenAI reports "default" as the served tier even for Ultrafast responses that ran at full speed.
const SPEED_NAME = {standard: "Standard", fast: "Fast", ultrafast: "Ultrafast", flex: "Flex", "": "Not reported"};

function renderSpeeds() {
  const card = element("speed-card");
  const report = stats?.speeds;
  card.hidden = !report?.groups?.length;
  if (card.hidden) return;
  const rate = (window) => window.tps !== null ? h("span", {text: window.tps.toFixed(1)})
    : window.end_to_end_tps !== null ? h("span", {title: "End to end, including time before the first token. HTTP traces don't time the first token.", text: `${window.end_to_end_tps.toFixed(1)}*`})
    : h("span", {class: "muted", text: "—"});
  const seconds = (ms) => ms === null ? h("span", {class: "muted", text: "—"}) : h("span", {text: `${(ms / 1000).toFixed(1)} s`});
  element("speed-meta").textContent = `Output tokens a second on turns of ${report.min_tokens}+ tokens`;
  // The footnote for starred rates sits inside the fold, under the table it explains.
  element("speed-note").hidden = !report.groups.some((group) => Object.values(group.windows).some((window) => window.tps === null && window.end_to_end_tps !== null));
  element("speed-rows").replaceChildren(...report.groups.map((group) => {
    const day = group.windows["24h"], week = group.windows["7d"];
    return h("tr", {title: group.message},
      h("td", {}, h("span", {class: "mono", text: group.model})),
      h("td", {text: SPEED_NAME[group.requested] ?? group.requested}),
      h("td", {class: "num"}, day.turns ? rate(day) : h("span", {class: "muted", text: "—"})),
      h("td", {class: "num"}, rate(week)),
      h("td", {class: "num"}, seconds(week.ttft_ms)),
      h("td", {class: "num", text: formatCount(week.turns)}));
  }));
}

// Average tokens a day (input plus output) per window, from /api/stats. Windows longer than the pool's history are averaged over
// the time since recording started, and the hour is extrapolated to a day.
const BURN_WINDOWS = [["1h", "Last hour"], ["24h", "Last 24 h"], ["7d", "Last 7 days"], ["30d", "Last 30 days"]];

function compactCount(value) {
  const number = Number(value || 0);
  if (number >= 1e9) return `${(number / 1e9).toFixed(number >= 1e10 ? 0 : 1)}B`;
  if (number >= 1e6) return `${(number / 1e6).toFixed(number >= 1e7 ? 0 : 1)}M`;
  if (number >= 1e4) return `${Math.round(number / 1e3)}K`;
  return formatCount(number);
}

function setupSpan(seconds) {
  if (seconds < 2 * 86400) {
    const hours = Math.max(1, Math.round(seconds / 3600));
    return plural(hours, "hour");
  }
  return `${Number((seconds / 86400).toFixed(1))} days`;
}

// Tokens a second (input plus output) over the turns that finished in the last five minutes, from /api/stats.
function rateCount(value) {
  const number = Number(value || 0);
  return number < 100 ? number.toFixed(number < 10 ? 1 : 0) : compactCount(Math.round(number));
}

function renderBurn() {
  const target = element("burn-stats");
  const meta = element("burn-meta");
  const burn = stats?.token_burn;
  const note = (text) => target.replaceChildren(h("p", {class: "note-p", text}));
  if (!burn) {
    meta.textContent = "";
    note(snapshot?.trace_storage_ok === false || !stats
      ? "Token counts are unavailable: trace storage (ClickHouse) isn't responding."
      : "Token counts are unavailable right now.");
    return;
  }
  meta.textContent = "Average tokens a day, input plus output";
  if (burn.first_at === null) {
    note("No tokens recorded yet. Averages start with the first completed request.");
    return;
  }
  target.replaceChildren(...BURN_WINDOWS.map(([key, label]) => {
    const window = burn.windows[key];
    const basis = window.since_setup ? `since setup, ${setupSpan(window.covered_seconds)}` : key === "1h" ? "hour × 24" : "";
    const cached = window.input_tokens ? Math.round(100 * window.cached_input_tokens / window.input_tokens) : 0;
    return h("div", {class: "stat", title: window.message},
      h("div", {class: "k", text: label}),
      h("div", {class: "v num"}, compactCount(window.per_day), h("small", {text: `/ day${basis ? ` · ${basis}` : ""}`})),
      h("div", {class: "d", text: window.tokens
        ? `In ${compactCount(window.input_tokens_per_day)} (${cached}% cached) · out ${compactCount(window.output_tokens_per_day)}`
        : "No turns"}),
      h("div", {class: "d", text: window.tokens ? `${compactCount(window.tokens)} in ${plural(window.turns, "turn")}` : ""}));
  }));
}

function renderTraceChrome() {
  if (!snapshot) return;
  const [size, unit] = gigabytes(stats?.bytes);
  element("traces-subtitle").textContent = stats
    ? `Every request through the hub, with its full payload: ${formatCount(stats.requests)} traced in the last 24 h, ${formatCount(stats.ultrafast)} of them Ultrafast, and ${size}\u00a0${unit} stored.`
    : snapshot.trace_storage_ok ? "Every request through the hub, captured with its full payload." : "Trace storage is unavailable right now.";
  element("live-pill").replaceChildren(h("span", {class: `sdot ${traceLive ? "ok pulse" : ""}`.trim()}), traceLive ? "Live" : "Paused");
  const toggle = element("live-toggle");
  toggle.setAttribute("aria-pressed", String(!traceLive));
  toggle.setAttribute("aria-label", traceLive ? "Pause live updates" : "Resume live updates");
  toggle.replaceChildren(icon(traceLive ? "pause" : "play", "i sm"));
  for (const button of element("trace-provider").querySelectorAll("button")) button.setAttribute("aria-pressed", String(button.dataset.provider === traceProvider));
  renderTraceKpis();
  renderBurn();
  renderSpeeds();
  renderStrip();
}

function renderStrip() {
  const data = traffic["1h"];
  const bars = element("bars");
  const axis = element("bars-x");
  if (!data) {
    element("strip-meta").textContent = routingFailed ? "· traffic unknown" : "· loading";
    bars.replaceChildren();
    axis.replaceChildren();
    return;
  }
  const step = data.bucket_seconds || 60;
  const now = Math.floor(Date.now() / 1000 / step) * step;
  const counts = new Map(data.buckets.map((bucket) => [bucket.t, bucket]));
  const slots = Array.from({length: 60}, (_, index) => {
    const t = now - (59 - index) * step;
    return {t, ...(counts.get(t) ?? {requests: 0, errors: 0})};
  });
  const max = Math.max(4, ...slots.map((slot) => slot.requests));
  const errors = slots.reduce((sum, slot) => sum + slot.errors, 0);
  element("strip-meta").textContent = "Last 60 minutes";
  element("bars").setAttribute("aria-label", `${plural(data.total, "request")} and ${plural(errors, "error")} in the last 60 minutes`);
  bars.replaceChildren(...slots.map((slot, index) => h("div", {class: index === 59 ? "last" : "", title: `${clockTime(new Date(slot.t * 1000))} · ${plural(slot.requests, "request")}${slot.errors ? `, ${plural(slot.errors, "error")}` : ""}`},
    slot.errors ? h("i", {class: "err", vars: {"--h": `${(slot.errors / max) * 100}%`}}) : null,
    h("i", {vars: {"--h": `${((slot.requests - slot.errors) / max) * 100}%`}}))));
  axis.replaceChildren(...[0, 15, 30, 45, 59].map((index) => h("span", {text: clockTime(new Date(slots[index].t * 1000))})));
}

function traceTime(value) {
  const date = toDate(value);
  if (!date) return "—";
  const time = date.toLocaleTimeString([], {hour: "numeric", minute: "2-digit", second: "2-digit"});
  return sameDay(date, new Date()) ? time : `${dayLabel(date)} ${time}`;
}

const statusClass = (status) => (!status ? "na" : status >= 500 ? "e5" : status >= 400 ? "e4" : "");
const upstreamTier = (row) => row.response_tier || row.effective_tier || "";

function traceRow(row) {
  const requested = row.requested_tier || "";
  const upstream = upstreamTier(row);
  const downgraded = requested && upstream && requested !== upstream && requested !== "auto";
  const websocket = row.downstream_transport === "websocket";
  const item = h("tr", {tabindex: "0", class: selectedTrace === row.trace_id ? "sel" : "", dataset: {trace: row.trace_id}},
    h("td", {class: "t", text: traceTime(row.started_at)}),
    h("td", {}, h("span", {class: "mp"}, row.model ? h("span", {class: "mono", text: row.model}) : null, h("span", {class: "mono path", text: row.path || "—"}))),
    // The account's current state is on Pool; a trace row records only which account served it.
    h("td", {}, row.account ? h("span", {class: "acc-cell", text: row.account_label || "Account"}) : h("span", {class: "muted", text: "n/a"})),
    h("td", {}, h("span", {class: `code ${statusClass(row.status)}`.trim()}, h("i", {}), String(row.status || "—"))),
    // Defaults stay blank: a tier shows only when one was asked for, and transport only when it isn't plain HTTP.
    h("td", {class: "tier-cell"}, row.fallback
      ? h("span", {class: "tier fell", title: `Requested Ultrafast; ran as ${tierName(row.fallback)}`}, icon("bolt", "i xs"), h("span", {class: "nw", text: `Ultrafast → ${tierName(row.fallback)}`}))
      : requested ? h("span", {class: `tier nw ${downgraded ? "down" : ""}`.trim(), title: `Requested ${tierName(requested)}${upstream ? `, upstream reported ${tierName(upstream)}` : ""}`},
        upstream && upstream !== requested ? `${tierName(requested)} → ${tierName(upstream)}` : tierName(requested)) : null),
    h("td", {}, websocket ? h("span", {class: "tport", title: `${websocket ? "WebSocket" : "HTTP"} → ${row.upstream_transport === "websocket" ? "WebSocket" : "HTTP"}`}, icon("ws", "i sm"), "WebSocket") : null),
    h("td", {class: "client-cell"}, row.client?.app ? [row.client.app, h("span", {class: "muted", text: ` on ${row.client.self ? "this hub" : row.client.device}`})] : null));
  item.addEventListener("click", () => { item.focus({preventScroll: true}); showDetail(row, item); });
  item.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); showDetail(row); } });
  return item;
}

// Tier names as the Tier filter spells them.
function tierName(tier) {
  return {auto: "Auto", default: "Default", priority: "Fast", fast: "Fast", ultrafast: "Ultrafast", standard: "Standard", flex: "Flex", scale: "Scale"}[String(tier).toLowerCase()]
    || String(tier).replace(/^\w/, (letter) => letter.toUpperCase());
}

function setTraceLoading(loading, quiet = false) {
  const card = element("trace-list-card");
  const status = element("trace-status");
  if (card) {
    card.setAttribute("aria-busy", String(loading));
    card.classList.toggle("loading", loading && !quiet);
  }
  if (status) {
    status.hidden = !loading || quiet;
    status.textContent = quiet ? "" : "Loading traces…";
  }
}

function traceEmptyMessage() {
  return snapshot?.trace_storage_ok === false ? "Trace storage is unavailable right now." : "No matching traces.";
}

function scheduleTraceSearch() {
  clearTimeout(traceFilterTimer);
  traceGeneration++;
  setTraceLoading(true);
  traceFilterTimer = setTimeout(() => {
    traceFilterTimer = null;
    if (page !== "traces") { setTraceLoading(false); return; }
    loadTraces(false);
  }, 250);
}

function clearTraceTable() {
  clearTimeout(traceFilterTimer);
  traceFilterTimer = null;
  ++traceGeneration;
  traceItems = [];
  traceCursor = "";
  tracePages = 0;
  traceQuery = null;
  traceVirtual.start = 0;
  traceVirtual.end = 0;
  traceVirtual.rendered = false;
  element("trace-rows")?.replaceChildren();
  setTraceLoading(false);
}

async function loadTraces(append, quiet) {
  clearTimeout(traceFilterTimer);
  traceFilterTimer = null;
  const generation = ++traceGeneration;
  if (!append || !traceQuery) {
    traceCursor = "";
    tracePages = 0;
    traceQuery = {provider: traceProvider, tier: element("trace-tier").value, model: element("trace-model").value.trim()};
  }
  const more = element("more");
  const target = element("trace-rows");
  const table = target.closest?.(".tbl-wrap");
  const focusedTrace = document.activeElement?.closest?.("tr[data-trace]")?.dataset.trace || "";
  const scrollTop = table?.scrollTop ?? 0;
  setTraceLoading(true, quiet);
  more.disabled = true;
  if (!append) more.hidden = true;
  if (append) more.textContent = "Loading earlier traces…";
  try {
    const rows = await request(`/api/traces?${new URLSearchParams({...traceQuery, before: traceCursor})}`);
    if (generation !== traceGeneration) return;
    if (!append) {
      traceItems = rows.slice();
      traceVirtual.start = 0;
      traceVirtual.end = 0;
      traceVirtual.rendered = false;
    } else if (rows.length) {
      traceItems.push(...rows);
    }
    if (!traceItems.length) {
      target.replaceChildren(h("tr", {}, h("td", {class: "empty", colspan: 7, text: traceEmptyMessage()})));
    } else {
      renderVirtualTable(traceVirtual, traceItems, traceRow, true);
    }
    tracePages += 1;
    if (rows.length) traceCursor = rows.at(-1).trace_id;
    more.hidden = rows.length < 50;
    if (table) table.scrollTop = append ? scrollTop : 0;
    if (focusedTrace) target.querySelector(`tr[data-trace="${focusedTrace}"]`)?.focus({preventScroll: true});
  } catch (error) {
    if (generation !== traceGeneration || quiet) return;
    notice(error);
    // A failed "Load more" keeps the rows already shown; a failed fresh load says why in the table.
    if (!append) {
      traceItems = [];
      traceVirtual.start = 0;
      traceVirtual.end = 0;
      traceVirtual.rendered = false;
      target.replaceChildren(h("tr", {}, h("td", {class: "empty trace-error", colspan: 7, text: error.message})));
      more.hidden = true;
    }
  }
  finally {
    if (generation === traceGeneration) {
      more.disabled = false;
      more.textContent = "Load earlier traces";
      setTraceLoading(false);
    }
  }
}

function isSpaceCode(code) {
  return code === 32 || code === 10 || code === 13 || code === 9 || code === 12 || code === 11 || code === 160
    || (code > 160 && /\s/.test(String.fromCharCode(code)));
}

function traceSectionRanges(text) {
  const found = [...text.matchAll(/^=== (.+?) ===\r?$/gm)];
  if (!found.length) return [["Trace", 0, text.length]];
  return found.map((match, index) => {
    let start = match.index + match[0].length;
    let end = index + 1 < found.length ? found[index + 1].index : text.length;
    while (start < end && (text.charCodeAt(start) === 10 || text.charCodeAt(start) === 13)) start++;
    while (end > start && isSpaceCode(text.charCodeAt(end - 1))) end--;
    return [match[1], start, end];
  });
}

// Bodies first; transport metadata last and folded away.
function sectionRank(title) {
  if (title === "REQUEST BODY") return 0;
  if (title === "RESPONSE" || title === "WEBSOCKET TIMELINE") return 1;
  if (title.startsWith("API RESPONSE") || title === "API WEBSOCKET TIMELINE") return 2;
  if (title.startsWith("API REQUEST")) return 3;
  if (title === "HEADERS") return 4;
  return 5;
}

const SECTION_LIMIT = 200000;

function clearDetailBody() {
  detailRaw = "";
  detailSections.clear();
  for (const timer of detailCopyTimers) clearTimeout(timer);
  detailCopyTimers.clear();
  element("trace-body")?.replaceChildren();
  element("detail-facts")?.replaceChildren();
  element("detail-meta")?.replaceChildren();
}

function sectionBlock(index, title, start, end, folded) {
  const totalLength = Math.max(0, end - start);
  const truncated = totalLength > SECTION_LIMIT;
  const pre = h("pre", {tabindex: "0", text: truncated ? `${detailRaw.slice(start, start + SECTION_LIMIT)}\n…` : detailRaw.slice(start, end)});
  detailSections.set(index, {start, end});
  const copy = h("button", {class: "btn ghost icon sm copy-sec", type: "button", "aria-label": `Copy ${title.toLowerCase()}`, title: "Copy"}, icon("copy", "i xs"));
  let copyTimer;
  copy.addEventListener("click", async (event) => {
    event.preventDefault();
    try {
      const range = detailSections.get(index);
      const fullText = range ? detailRaw.slice(range.start, range.end) : pre.textContent;
      await navigator.clipboard.writeText(fullText);
      if (copyTimer) { clearTimeout(copyTimer); detailCopyTimers.delete(copyTimer); }
      copy.replaceChildren(icon("check", "i xs"));
      copy.setAttribute("aria-label", "Copied");
      copy.title = "Copied";
      copyTimer = setTimeout(() => {
        detailCopyTimers.delete(copyTimer);
        copyTimer = null;
        copy.replaceChildren(icon("copy", "i xs"));
        copy.setAttribute("aria-label", `Copy ${title.toLowerCase()}`);
        copy.title = "Copy";
      }, 1600);
      detailCopyTimers.add(copyTimer);
    } catch { notice("Copying isn't available in this browser."); }
  });
  const expand = truncated ? h("button", {class: "btn sm", type: "button", onclick: (event) => {
    event.preventDefault();
    const range = detailSections.get(index);
    if (range) pre.textContent = detailRaw.slice(range.start, range.end);
    expand.remove();
  }}, "Show all") : null;
  const name = title.toLowerCase().replace(/^api /, "upstream ").replace(/^\w/, (letter) => letter.toUpperCase());
  const size = totalLength >= 1048576 ? `${(totalLength / 1048576).toFixed(1)} MB` : `${(totalLength / 1024).toFixed(totalLength > 10240 ? 0 : 1)} KB`;
  const header = [h("span", {class: "pl-name", text: name}), h("span", {class: "muted", text: size}), expand, copy];
  return folded
    ? h("details", {class: "pl"}, h("summary", {}, icon("chev", "i xs"), ...header), pre)
    : h("div", {class: "pl"}, h("h4", {}, ...header), pre);
}

async function showDetail(row, trigger = document.activeElement) {
  const generation = ++detailGeneration;
  clearDetailBody();
  detailReturnFocus = trigger && typeof trigger.focus === "function" && trigger !== element("detail") ? trigger : null;
  selectedTrace = row.trace_id;
  for (const item of element("trace-rows").querySelectorAll("tr")) item.classList.toggle("sel", item.dataset.trace === row.trace_id);
  const requested = row.requested_tier || "—";
  const upstream = upstreamTier(row) || "—";
  const code = element("detail-code");
  code.className = `code ${statusClass(row.status)}`.trim();
  code.lastElementChild.textContent = String(row.status || "—");
  element("detail-title").textContent = row.model || row.path || "Trace";
  // Facts sit side by side with gaps, not "·" separators, so a wrap never strands a dot.
  element("detail-meta").replaceChildren(...[when(toDate(row.started_at)), `${row.method || ""} ${row.path || ""}`.trim(), row.trace_id.slice(0, 12)].filter(Boolean)
    .map((text, index) => h("span", {class: index === 2 ? "mono" : "", text})));
  const fact = (key, value, extra, className = "") => h("div", {class: className}, h("div", {class: "k", text: key}), h("div", {class: "v"}, value), extra ? sub(extra) : null);
  element("detail-facts").replaceChildren(...[
    fact("Account", row.account_label || "n/a"),
    // Like the rows, the tier shows only when one was asked for (or the request fell back).
    row.fallback ? fact("Tier", `Ultrafast → ${tierName(row.fallback)}`, "Fell back") : requested !== "—"
      ? fact("Tier", upstream !== "—" && upstream !== requested ? `${tierName(requested)} → ${tierName(upstream)}` : tierName(requested), upstream === "—" ? "Upstream didn't report a tier" : "") : null,
    fact("Transport", `${row.downstream_transport === "websocket" ? "WebSocket" : "HTTP"} → ${row.upstream_transport === "websocket" ? "WebSocket" : "HTTP"}`),
    fact("Client", row.client?.app || "Unknown", row.client?.app ? (row.client.self ? "This hub" : row.client.device) : "")].filter(Boolean));
  const body = element("trace-body");
  const seatLabels = accounts("codex").filter((account) => account.ultrafast).map((account) => account.label);
  const seatNames = seatLabels.join(" and ") || "The Ultrafast account";
  // A WebSocket session can end on the Ultrafast account after an earlier turn fell back on another.
  const served = seatLabels.includes(row.account_label) ? "it ran" : `${row.account_label || "another account"} served it`;
  const note = row.fallback
    ? callout("warn flush", "bolt", `Fell back from Ultrafast to ${tierName(row.fallback)}.`, `${seatNames} couldn't take it, so ${served} at ${tierName(row.fallback)} speed${row.status >= 400 ? " and it still failed" : ". The request succeeded"}.`)
    : row.requested_tier === "ultrafast" && upstream !== "ultrafast" && upstream !== "—"
      ? callout("warn flush", "info", `Requested Ultrafast, upstream reported ${tierName(upstream)}.`, "The scheduler still routed it to the Ultrafast account.") : null;
  body.replaceChildren(...[note, h("p", {class: "loading", text: "Loading trace…"})].filter(Boolean));
  element("detail").classList.add("open");
  element("scrim").classList.add("on");
  element("detail").setAttribute("aria-busy", "true");
  element("detail").focus({preventScroll: true});
  try {
    const trace = await request(`/api/traces/${encodeURIComponent(row.trace_id)}`);
    if (generation !== detailGeneration || !element("detail").classList.contains("open")) return;
    detailRaw = String(trace.trace ?? "");
    trace.trace = "";
    const sections = traceSectionRanges(detailRaw).map((section, index) => [...section, index])
      .sort((a, b) => sectionRank(a[0]) - sectionRank(b[0]) || a[3] - b[3]);
    const blocks = sections.map(([title, start, end], index) => sectionBlock(index, title, start, end, sectionRank(title) >= 3));
    sections.length = 0;
    body.replaceChildren(...[note, ...blocks].filter(Boolean));
    element("detail").removeAttribute("aria-busy");
  } catch (error) {
    if (generation === detailGeneration) {
      body.replaceChildren(...[note, h("p", {class: "loading", text: error.message})].filter(Boolean));
      element("detail").removeAttribute("aria-busy");
    }
  }
}

function closeDetail() {
  if (!element("detail").classList.contains("open")) return;
  ++detailGeneration;
  clearDetailBody();
  element("detail").classList.remove("open");
  element("scrim").classList.remove("on");
  element("detail").removeAttribute("aria-busy");
  const previous = selectedTrace;
  selectedTrace = null;
  for (const item of element("trace-rows").querySelectorAll("tr.sel")) item.classList.remove("sel");
  const returnFocus = detailReturnFocus;
  detailReturnFocus = null;
  if (page === "traces" && returnFocus?.isConnected) returnFocus.focus({preventScroll: true});
  else element("trace-rows").querySelector(`tr[data-trace="${previous}"]`)?.focus({preventScroll: true});
}

// ---------------------------------------------------------------------------
// Pages, refresh loop and wiring
// ---------------------------------------------------------------------------

const PAGES = ["pool", "models", "signins", "traces"];
const pageScroll = new Map();
const refreshReads = new Map();
const trafficReads = new Map();
let page = "";
let pageGeneration = 0;
let introTimer;

function playIntro() {
  clearTimeout(introTimer);
  document.body.classList.add("intro");
  introTimer = setTimeout(() => document.body.classList.remove("intro"), 1100);
}

function renderPage() {
  // Periodic re-renders replace nodes; keep keyboard focus and the inspector's scroll position where they were.
  const focused = document.activeElement && document.activeElement !== document.body ? document.activeElement.id : "";
  const inspectorScroll = element("inspector").querySelector(".insp-b")?.scrollTop ?? 0;
  renderHeader();
  if (page === "pool") { renderPool(); renderInspector(); }
  if (page === "models") renderModels();
  if (page === "signins") renderSignins();
  if (page === "traces") renderTraceChrome();
  const inspectorBody = element("inspector").querySelector(".insp-b");
  if (inspectorBody) inspectorBody.scrollTop = inspectorScroll;
  if (focused && (!document.activeElement || document.activeElement === document.body)) element(focused)?.focus({preventScroll: true});
}

function showFallbackTraces() {
  element("trace-tier").value = "ultrafast";
  location.hash = "traces";
  loadTraces(false);
}

async function openTraceLink(identifier, pageGen = pageGeneration) {
  if (!/^[A-Za-z0-9_.:-]{1,110}$/.test(identifier)) return;
  const generation = ++traceLinkGeneration;
  const trigger = document.activeElement;
  try {
    const row = await request(`/api/traces/${encodeURIComponent(identifier)}`);
    if (generation !== traceLinkGeneration || pageGen !== pageGeneration || page !== "traces") return;
    showDetail(row, trigger);
  } catch (error) { if (generation === traceLinkGeneration && pageGen === pageGeneration) notice(error); }
}

function selectPage(name) {
  const generation = ++pageGeneration;
  const [base, link] = String(name).split("/");
  if (link) {
    history.replaceState(null, "", `#${base}`);
    if (base === "traces") openTraceLink(link, generation);
    name = base;
  }
  const next = PAGES.includes(name) ? name : "pool";
  const changed = next !== page;
  const previous = page;
  if (changed && previous) pageScroll.set(previous, window.scrollY);
  page = next;
  for (const view of PAGES) {
    const section = element(view);
    const show = view === page;
    if (show && section.hidden && changed) {
      section.classList.remove("anim");
      section.classList.add("anim");
    }
    section.hidden = !show;
  }
  for (const tab of document.querySelectorAll(".tab")) {
    if (tab.dataset.page === page) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  }
  if (page !== "pool" && selectedAccount) closeInspector();
  if (page !== "traces") closeDetail();
  if (changed && previous === "traces") clearTraceTable();
  if (changed && previous === "signins") clearHistoryTable();
  if (changed) { closeIssues(); modelView.kept.clear(); }
  if (snapshot) renderPage();
  // The first page opens at the top, title visible, whatever the URL's hash would scroll to.
  if (changed && !previous) window.scrollTo(0, 0);
  if (changed && previous) {
    const heading = element(`${page}-title`);
    heading.setAttribute("tabindex", "-1");
    heading.focus({preventScroll: true});
    window.scrollTo(0, pageScroll.get(page) ?? 0);
  }
  if (changed && page === "traces") loadTraces(false);
  if (changed && page === "signins") { loadHistory(false); loadTimeline(false); }
  if (changed && snapshot && ((page === "traces" && !traffic["1h"]) || (page === "pool" && !traffic[routingWindow]))) {
    loadTraffic().then(() => { if (snapshot) renderPage(); });
  }
}

async function loadTraffic() {
  const windows = [...new Set(["1h", routingWindow])];
  const results = await Promise.allSettled(windows.map((window) => {
    if (!trafficReads.has(window)) {
      const read = request(`/api/routing?window=${window}`).finally(() => trafficReads.delete(window));
      trafficReads.set(window, read);
    }
    return trafficReads.get(window);
  }));
  let failed = false;
  results.forEach((result, index) => {
    if (result.status === "fulfilled") {
      traffic[windows[index]] = result.value;
      if (result.value.hub_device) hubDeviceName = result.value.hub_device;
    } else {
      traffic[windows[index]] = null;
      failed = true;
    }
  });
  if (failed && !routingFailed) routingFailedSince = new Date();
  if (!failed) routingFailedSince = null;
  routingFailed = failed;
}

// Renders as soon as the status lands; traffic and stats follow in a second render. `statusOnly` skips them.
function refresh(statusOnly = false) {
  const active = refreshReads.get(statusOnly);
  if (active?.generation === refreshGeneration) return active.promise;
  const read = {generation: refreshGeneration};
  read.promise = performRefresh(statusOnly, read.generation).finally(() => {
    if (refreshReads.get(statusOnly) === read) refreshReads.delete(statusOnly);
  });
  refreshReads.set(statusOnly, read);
  return read.promise;
}

async function performRefresh(statusOnly, generation) {
  if (!statusOnly) {
    if (!await refresh(true) || generation !== refreshGeneration) return false;
    const [statsResult] = await Promise.allSettled([snapshot.trace_storage_ok ? request("/api/stats") : Promise.resolve(null), loadTraffic()]);
    if (generation !== refreshGeneration) return false;
    stats = statsResult.status === "fulfilled" ? statsResult.value : null;
    renderPage();
    if (page === "traces" && traceLive && tracePages === 1 && !selectedTrace) loadTraces(false, true);
    if (page === "signins" && !historyPaged) loadHistory(false);
    if (page === "signins") loadTimeline(false);
    return true;
  }
  try {
    const data = await request("/api/status");
    if (generation !== refreshGeneration) return false;
    for (const [id, reserve] of pendingReserve) {
      const account = data.accounts?.find((item) => item.id === id);
      if (account) account.reserve = reserve;
    }
    for (const [id, paused] of pendingPause) {
      const account = data.accounts?.find((item) => item.id === id);
      if (account) account.enabled = !paused;
    }
    for (const [key, enabled] of pendingModels) {
      const [provider, id] = [key.slice(0, key.indexOf("/")), key.slice(key.indexOf("/") + 1)];
      const model = (data.models?.[provider] ?? []).find((item) => (item.slug ?? item.id) === id);
      if (model) model.enabled = enabled;
    }
    connectionLost = false;
    if (!snapshot && starting(data)) {
      renderHeader();
      element("status-line").textContent = "The hub is starting. Its accounts will appear here shortly.";
      return false;
    }
    if (snapshot && data.updated_at === null) {
      // The lists stay empty until a pass succeeds, so keep the last ones.
      data.accounts = snapshot.accounts;
      data.models = snapshot.models;
      if (starting(data)) data.proxy_ok = snapshot.proxy_ok;
    }
    const first = !snapshot;
    snapshot = data;
    lastUpdated = Date.now();
    if (first) playIntro();
    renderPage();
    return true;
  } catch {
    if (generation !== refreshGeneration) return false;
    connectionLost = true;
    if (snapshot) renderPage();
    else { renderHeader(); element("status-line").textContent = "Can't reach the hub. Check your connection and Tailscale. Retrying automatically."; }
    return false;
  }
}

const poolWindowLoads = new Map();
element("window-seg").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-window]");
  if (!button) return;
  const window = button.dataset.window;
  routingWindow = window;
  if (!traffic[window] && !poolWindowLoads.has(window)) {
    const loading = request(`/api/routing?window=${window}`).then((data) => {
      traffic[window] = data;
      if (data.hub_device) hubDeviceName = data.hub_device;
      if (routingWindow === window) {
        routingFailed = false;
        routingFailedSince = null;
      }
    }).catch(() => {
      if (routingWindow === window) { routingFailed = true; routingFailedSince ??= new Date(); }
    }).finally(() => {
      poolWindowLoads.delete(window);
      if (page === "pool") renderPage();
    });
    poolWindowLoads.set(window, loading);
    routingFailed = false;
    routingFailedSince = null;
  } else if (traffic[window]) {
    routingFailed = false;
    routingFailedSince = null;
  }
  renderPage();
});
element("health").addEventListener("click", () => {
  if (element("issues-pop").hidden) openIssues(); else closeIssues();
});
document.addEventListener("pointerdown", (event) => {
  if (!event.target.closest("#issues-pop, #health")) closeIssues();
});
let poolCopyTimer;
element("copy-endpoint").addEventListener("click", async () => {
  const button = element("copy-endpoint");
  const endpoint = snapshot?.inference_url;
  if (!endpoint || button.disabled) return;
  clearTimeout(poolCopyTimer);
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  try {
    await navigator.clipboard.writeText(endpoint);
    button.replaceChildren(icon("check", "i sm"));
    button.setAttribute("aria-label", "Inference endpoint copied");
    button.title = "Copied";
    notice("Inference endpoint copied.");
  } catch {
    button.replaceChildren(icon("x", "i sm"));
    button.setAttribute("aria-label", "Copy failed. Try again.");
    button.title = "Copy failed. Try again.";
    notice("Copying isn't available in this browser.");
  } finally {
    button.disabled = false;
    button.removeAttribute("aria-busy");
    poolCopyTimer = setTimeout(() => {
      button.replaceChildren(icon("copy", "i sm"));
      button.setAttribute("aria-label", "Copy inference endpoint");
      button.title = "Copy inference endpoint";
    }, 2000);
  }
});
// Re-reads the status until the hub's inventory pass `target` is done, so a change the hub applies on
// that pass shows the moment it lands instead of on the next 15-second poll.
async function settle(target) {
  settling++;
  renderFreshness();
  try {
    if (!Number.isFinite(target)) return await refresh(true);
    for (const deadline = Date.now() + 45000; Date.now() < deadline;) {
      await refresh(true);
      if (snapshot && !connectionLost && (snapshot.passes_done ?? Infinity) >= target) return true;
      await pause(700);
    }
    notice(connectionLost ? "Can't confirm the update while the hub is unreachable. The page will retry automatically."
      : "The hub is still updating. Its latest status will appear automatically.", "error");
    return false;
  } finally {
    settling--;
    refresh();
    renderFreshness();
  }
}

// Asks the hub to read its accounts now and shows the result once it has, e.g. right after a sign-in.
async function catchUp() {
  try { await settle((await request("/api/refresh", {})).settle); }
  catch (error) { notice(error); refresh(); }
}

async function queueRefresh(event) {
  const button = event.currentTarget;
  if (button.getAttribute("aria-busy") === "true") return;
  const buttons = [element("refresh-pool"), element("refresh")];
  for (const item of buttons) item.setAttribute("aria-busy", "true");
  try {
    const result = await request("/api/refresh", {});
    if (await settle(result.settle)) notice("Accounts and quota are up to date. The model catalog refreshes in the background.", "success");
  } catch (error) { notice(error); }
  finally { for (const item of buttons) item.removeAttribute("aria-busy"); }
}
element("refresh-pool").addEventListener("click", queueRefresh);
element("refresh").addEventListener("click", queueRefresh);
element("model-filter").value = modelView.filter;
element("model-filter").addEventListener("input", (event) => {
  modelView.filter = event.currentTarget.value;
  modelView.kept.clear();
  saveModelPreferences();
  renderModels();
});
element("history-refresh").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  if (button.disabled) return;
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  try {
    if (historyView.pending) await historyView.pending.promise;
    await Promise.all([loadHistory(false), loadTimeline(true)]);
  } finally {
    button.disabled = false;
    button.removeAttribute("aria-busy");
  }
});
element("history-more").addEventListener("click", () => loadHistory(true));
element("trace-provider").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-provider]");
  if (!button) return;
  clearTimeout(traceFilterTimer);
  traceFilterTimer = null;
  traceProvider = button.dataset.provider;
  renderTraceChrome();
  loadTraces(false);
});
element("trace-tier").addEventListener("change", () => loadTraces(false));
element("trace-model").addEventListener("input", scheduleTraceSearch);
element("trace-model").addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    clearTimeout(traceFilterTimer);
    traceFilterTimer = null;
    loadTraces(false);
  }
});
element("trace-model").addEventListener("search", scheduleTraceSearch);
element("more").addEventListener("click", () => loadTraces(true));
element("live-toggle").addEventListener("click", () => {
  traceLive = !traceLive;
  renderTraceChrome();
  if (traceLive) loadTraces(false, true);
  else {
    clearTimeout(traceFilterTimer);
    traceFilterTimer = null;
    ++traceGeneration;
    setTraceLoading(false);
  }
});
element("close-detail").addEventListener("click", closeDetail);
element("scrim").addEventListener("click", closeDetail);
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || document.querySelector("dialog[open]")) return;
  if (!element("issues-pop").hidden) { event.preventDefault(); closeIssues(true); }
  else if (element("detail").classList.contains("open")) { event.preventDefault(); closeDetail(); }
  else if (selectedAccount) { event.preventDefault(); closeInspector(); }
});
document.addEventListener("click", (event) => {
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const link = event.target.closest('.top a[href^="#"]');
  if (!link) return;
  event.preventDefault();
  const hash = link.getAttribute("href");
  if (hash !== location.hash) history.pushState(null, "", hash);
  selectPage(hash.slice(1));
});
window.addEventListener("hashchange", () => selectPage(location.hash.slice(1)));
function resumeRefresh() {
  if (document.hidden) return;
  return refresh(refreshReads.get(false)?.generation === refreshGeneration);
}
document.addEventListener("visibilitychange", resumeRefresh);
window.addEventListener("focus", resumeRefresh);
window.addEventListener("online", resumeRefresh);
window.addEventListener("offline", () => {
  ++refreshGeneration;
  connectionLost = true;
  if (snapshot) renderPage(); else renderHeader();
});
new ResizeObserver(scheduleWires).observe(element("canvas"));
// The hub and devices stay beside the accounts as the page scrolls, so their wires follow;
// virtualized trace and sign-in tables also update their rendered DOM slice on scroll.
window.addEventListener("scroll", () => {
  if (page === "pool") scheduleWires(true);
  else if (page === "traces" || page === "signins") scheduleVirtualTable();
}, {passive: true});
window.addEventListener("resize", () => {
  traceVirtual.measuredHeight = false;
  historyVirtual.measuredHeight = false;
  if (page === "traces" || page === "signins") scheduleVirtualTable();
}, {passive: true});
document.addEventListener("pointerdown", (event) => {
  if (inspectorMoreOpen && !event.target.closest?.("#inspector .more")) {
    inspectorMoreOpen = false;
    const menu = document.querySelector("#inspector .more-menu");
    if (menu) menu.hidden = true;
    element("inspector-more")?.setAttribute("aria-expanded", "false");
  }
});
// Sign-ins account filter: a menu holding the account options and the token-updates switch.
function setHistoryMenu(open) {
  element("history-chips").hidden = !open;
  element("history-filter-btn").setAttribute("aria-expanded", String(open));
}
element("history-filter-btn").addEventListener("click", () => setHistoryMenu(element("history-chips").hidden));
element("history-chips").addEventListener("click", (event) => {
  if (event.target.closest?.("button[data-account]")) { setHistoryMenu(false); element("history-filter-btn").focus(); }
});
document.addEventListener("pointerdown", (event) => {
  if (!event.target.closest?.("#history-filter")) setHistoryMenu(false);
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !element("history-chips").hidden) { setHistoryMenu(false); element("history-filter-btn").focus(); }
});
let timelineFrame;
new ResizeObserver(() => {
  cancelAnimationFrame(timelineFrame);
  timelineFrame = requestAnimationFrame(() => { if (page === "signins") renderTimeline(); });
}).observe(element("timeline"));

element("add-account").addEventListener("click", () => {
  element("add-label").value = "";
  element("add-label").setCustomValidity("");
  element("add").showModal();
  element("add-label").focus();
});
element("close-add").addEventListener("click", () => element("add").close());
element("cancel-add").addEventListener("click", () => element("add").close());
element("add-label").addEventListener("input", () => element("add-label").setCustomValidity(""));
element("add-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const label = element("add-label").value.trim();
  if (!label) {
    element("add-label").setCustomValidity("Enter a name for this account.");
    element("add-label").reportValidity();
    element("add-label").focus();
    return;
  }
  const provider = element("add-form").querySelector("input[name=add-provider]:checked")?.value ?? "codex";
  element("add").close();
  openSignIn({provider, label});
});

history.scrollRestoration = "manual";
selectPage(location.hash.slice(1));
setInterval(() => { if (!document.hidden) renderFreshness(); }, 1000);
refresh();
setInterval(() => { if (!document.hidden) refresh(); }, 15000);

// ---------------------------------------------------------------------------
// Sign-in flow. test_browser_reauth.cjs runs everything below this line in isolation.
// ---------------------------------------------------------------------------

function queueSignIn(operation) {
  const pending = signInQueue.catch(() => {}).then(operation);
  signInQueue = pending.catch(() => {});
  return pending;
}

async function openSignIn(account) {
  const dialog = element("signin");
  if (dialog.open && (signInSession || dialog.dataset.stage === "preparing")) return;
  const generation = ++signInGeneration;
  signInAccount = account;
  signInSession = null;
  clearInterval(signInPoll);
  element("signin-title").textContent = account.id ? `Sign in to ${account.label} again` : `Add ${account.label}`;
  element("signin-lede").textContent = account.id
    ? "Sign in once and the hub takes this account back into its pool."
    : "Sign in with the new account. The hub stores it and shares it with every device.";
  element("signin-glyph").setAttribute("href", `#i-${account.provider === "claude" ? "claude" : "codex"}`);
  element("signin-native").hidden = true;
  element("signin-browser").hidden = true;
  element("signin-manual").hidden = true;
  element("signin-retry").hidden = true;
  element("signin-close").textContent = "Cancel sign-in";
  element("signin-close").disabled = false;
  element("signin-submit").disabled = false;
  element("signin-submit").removeAttribute("aria-busy");
  element("signin-submit").textContent = "Complete sign-in";
  element("signin-callback").disabled = false;
  element("signin-callback").setCustomValidity("");
  element("signin-retry").disabled = true;
  element("signin-retry").setAttribute("aria-busy", "true");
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
      const duration = session.expires_in ?? session.expires_at - Date.now() / 1000;
      signInSession = {...session, duration, deadline: Date.now() / 1000 + duration};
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
      signInPoll = setInterval(() => { updateSignInExpiry(); pollSignIn(); }, 1000);
      element("signin-native").focus({preventScroll:true});
    });
  } catch (error) {
    if (generation !== signInGeneration) return;
    signInStage("error", error.message);
    element("signin-retry").hidden = false;
    element("signin-close").textContent = "Close";
  } finally {
    if (generation === signInGeneration) {
      element("signin-retry").disabled = false;
      element("signin-retry").removeAttribute("aria-busy");
      if (!element("signin-retry").hidden) element("signin-retry").focus({preventScroll:true});
    }
  }
}

function signInStage(stage, message) {
  element("signin").dataset.stage = stage;
  if (signInSession) signInSession.message = message;
  if (element("signin-state").textContent !== message) element("signin-state").textContent = message;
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
  element("signin-expiry").textContent = seconds ? `Sign-in window: ${Math.floor(seconds / 60)}\u00a0min ${seconds % 60}\u00a0s left`
    : signInSession.callbackReceived ? "Still verifying your account…" : "Sign-in window ended. Checking status…";
  const remaining = Math.min(1, seconds / Math.max(1, signInSession.duration));
  element("signin-ring").setAttribute("stroke-dashoffset", String(50.27 * (1 - remaining)));
}

function startBrowserSignIn(reason) {
  if (!signInSession || signInSession.submitting || signInSession.callbackReceived) return;
  signInSession.browserStarted = true;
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
  if (!session || session.polling || session.submitting) return;
  session.polling = true;
  updateSignInExpiry();
  try {
    const state = await request(`/api/reauth/${session.id}`);
    if (signInSession !== session || session.submitting) return;
    if (state.expires_in !== undefined) session.deadline = Date.now() / 1000 + state.expires_in;
    session.callbackReceived = session.callbackReceived || state.callback_received;
    if (session.pollError) {
      element("signin-state").textContent = session.message;
      session.pollError = false;
    }
    if (state.status === "wait") {
      if (session.callbackReceived) {
        element("signin-native").hidden = true;
        element("signin-browser").hidden = true;
        element("signin-manual").hidden = true;
        element("signin-close").textContent = "Close";
        signInStage("verifying", "Sign-in received. Verifying the saved account on the proxy host…");
      } else if (state.native_attached && !session.browserStarted) {
        session.nativeOpenedAt = null;
        // PoolPilot already has this sign-in, so its button would only repeat what the message says.
        element("signin-native").hidden = true;
        signInStage("waiting", "The PoolPilot Mac app is open. Finish signing in in your browser; this window updates by itself.");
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
    if (state.status === "ok") catchUp(); else refresh();
  } catch (error) {
    if (signInSession !== session || session.submitting) return;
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
      session.pollError = true;
      element("signin-state").textContent = `Could not check sign-in status. ${error.message} Retrying automatically…`;
    }
  } finally { session.polling = false; }
}

element("signin-native").addEventListener("click", (event) => {
  if (!signInSession || signInSession.submitting || signInSession.callbackReceived) {
    event.preventDefault();
    return;
  }
  signInSession.browserStarted = false;
  signInSession.nativeOpenedAt = Date.now();
  element("signin-manual").hidden = true;
  element("signin-browser").hidden = false;
  signInStage("waiting", "Opening the PoolPilot Mac app… Finish signing in in your browser.");
});
element("signin-browser").addEventListener("click", () => startBrowserSignIn());
element("signin-link").addEventListener("click", () => {
  if (!signInSession) return;
  signInStage("waiting", "Provider sign-in opened in a new tab. After signing in, copy its full localhost address and paste it below.");
});
element("signin-retry").addEventListener("click", () => openSignIn(signInAccount));
element("signin-callback").addEventListener("input", () => element("signin-callback").setCustomValidity(""));
element("signin-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const session = signInSession;
  if (!session || session.submitting || session.callbackReceived) return;
  const input = element("signin-callback");
  const redirect = input.value.trim();
  input.setCustomValidity(redirect ? "" : "Paste the full localhost address from the provider sign-in tab.");
  if (!input.reportValidity()) { input.focus(); return; }
  session.submitting = true;
  const button = element("signin-submit");
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  button.textContent = "Sending sign-in…";
  input.disabled = true;
  element("signin-close").disabled = true;
  signInStage("verifying", "Sending your sign-in to the hub…");
  try {
    await request(`/api/reauth/${session.id}/callback`, {redirect_url: redirect});
    if (signInSession !== session) return;
    session.callbackReceived = true;
    input.value = "";
    element("signin-native").hidden = true;
    element("signin-browser").hidden = true;
    element("signin-manual").hidden = true;
    element("signin-close").textContent = "Close";
    signInStage("verifying", "Sign-in received. Checking your account on the hub…");
  } catch (error) {
    if (signInSession !== session) return;
    signInStage("waiting", `Could not send this callback. ${error.message} Check the full localhost address and try again.`);
  } finally {
    session.submitting = false;
    if (signInSession === session) {
      button.disabled = Boolean(session.callbackReceived);
      button.removeAttribute("aria-busy");
      button.textContent = "Complete sign-in";
      input.disabled = false;
      element("signin-close").disabled = false;
      if (!session.callbackReceived) input.focus({preventScroll:true});
    }
  }
  if (signInSession === session && session.callbackReceived) await pollSignIn();
});
element("signin").addEventListener("cancel", (event) => {
  if (signInSession?.submitting) event.preventDefault();
});
element("signin-close").addEventListener("click", () => {
  if (!signInSession?.submitting) element("signin").close();
});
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
    catch (error) { notice(error); }
  }
  refresh();
});
