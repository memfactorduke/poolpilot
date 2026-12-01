const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const {test} = require("node:test");

const source = fs.readFileSync(process.argv[2] || "web/app.js", "utf8");
const shared = source.slice(0, source.indexOf("\nselectPage(location.hash.slice(1));"));

function dashboard() {
  const elements = new Map();
  const timers = new Map();
  let timerId = 0;
  const document = {hidden: false, handlers: {}, title: "PoolPilot"};
  class Element {
    constructor() { this.children = []; this.handlers = {}; this.dataset = {}; this.attributes = {}; this.style = {}; this.hidden = false; }
    get textContent() { return this.text || this.children.map(child => child.textContent ?? child).join(""); }
    set textContent(text) { this.text = text; this.children = []; }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.text = ""; this.children = children; }
    remove() { for (const item of elements.values()) item.children = item.children.filter(child => child !== this); }
    setAttribute(key, value) { this.attributes[key] = value; if (key === "id") elements.set(value, this); }
    getAttribute(key) { return this.attributes[key] ?? null; }
    removeAttribute(key) { delete this.attributes[key]; }
    addEventListener(event, handler) { this.handlers[event] = handler; }
    querySelector() { return null; }
    querySelectorAll() { return []; }
    contains(item) { return this === item || this.children.some(child => child instanceof Element && child.contains(item)); }
    focus() { document.activeElement = this; }
    classList = {add() {}, remove() {}, contains() { return false; }};
  }
  document.getElementById = id => {
    if (!elements.has(id)) { const item = new Element(); item.id = id; elements.set(id, item); }
    return elements.get(id);
  };
  document.createElement = document.createElementNS = () => new Element();
  document.querySelector = () => null;
  document.querySelectorAll = () => [];
  document.addEventListener = (event, handler) => { document.handlers[event] = handler; };
  document.body = new Element();
  document.activeElement = document.body;
  const window = {handlers: {}, scrollY: 0, addEventListener(event, handler) { this.handlers[event] = handler; }, scrollTo(_x, y) { this.scrollY = y; }};
  const context = vm.createContext({
    document, window, Node: Element, URL, URLSearchParams, AbortSignal, Response, Date, console,
    location: {hash: "", origin: "https://hub.invalid"}, history: {replaceState() {}, pushState() {}}, navigator: {},
    setTimeout(callback, delay) { timers.set(++timerId, {callback, delay}); return timerId; },
    clearTimeout(id) { timers.delete(id); }, setInterval() {}, clearInterval() {},
    ResizeObserver: class { observe() {} }, requestAnimationFrame() {}, cancelAnimationFrame() {},
    fetch: async () => new Response("{}"),
  });
  vm.runInContext(shared, context);
  context.run = code => vm.runInContext(code, context);
  context.elements = elements;
  context.timers = timers;
  context.run('renderPage = () => {}; renderHeader = () => {}; element("issues-pop").hidden = true;');
  return context;
}

test("request explains proxy pages, empty bodies, network errors, and timeouts", async () => {
  const app = dashboard();
  app.fetch = async () => new Response("<h1>Bad gateway</h1>", {status: 502});
  await assert.rejects(app.request("/api/status"), error => error.status === 502 && /hub|gateway/i.test(error.message) && !/JSON|Unexpected token/.test(error.message));
  app.fetch = async () => new Response("", {status: 403});
  await assert.rejects(app.request("/api/status"), error => error.status === 403 && /Tailscale|authorized/i.test(error.message));
  app.fetch = async () => new Response("");
  await assert.rejects(app.request("/api/status"), /empty|response/i);
  app.fetch = async () => { throw Object.assign(new Error("The operation was aborted"), {name: "TimeoutError"}); };
  await assert.rejects(app.request("/api/refresh", {}), /timed out/i);
  app.fetch = async () => { throw new TypeError("Failed to fetch"); };
  await assert.rejects(app.request("/api/status"), /connection|Tailscale/i);
  app.fetch = async () => new Response('{"error":"Models changed on another device."}', {status: 409});
  await assert.rejects(app.request("/api/models", {}), error => error.status === 409 && error.message === "Models changed on another device.");
});

test("slow status reads are shared and a mutation invalidates their result", async () => {
  const app = dashboard();
  const pending = [];
  app.request = () => new Promise(resolve => pending.push(resolve));
  const first = app.refresh(true);
  const second = app.refresh(true);
  assert.equal(pending.length, 1, "only one status request leaves the browser");
  app.run("++refreshGeneration");
  const current = app.refresh(true);
  assert.equal(pending.length, 2);
  pending[1]({accounts: [], marker: "current"});
  await current;
  pending[0]({accounts: [], marker: "old"});
  await Promise.all([first, second]);
  assert.equal(app.run("snapshot.marker"), "current");
});

test("a status read that lands mid-pause still shows the pause", async () => {
  const app = dashboard();
  app.request = async () => ({accounts: [{id: "a", provider: "codex", enabled: true}]});
  app.run('pendingPause.set("a", true)');
  await app.refresh(true);
  assert.equal(app.run('accountState(findAccount("a"))'), "paused");
});

test("status renders before slow secondary data and full refreshes share work", async () => {
  const app = dashboard();
  const pending = [];
  app.request = route => route === "/api/status" ? Promise.resolve({accounts: [], trace_storage_ok: true}) : new Promise(resolve => pending.push({route, resolve}));
  const first = app.refresh();
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(app.run("snapshot"));
  assert.equal(pending.length, 2);
  const second = app.refresh();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(pending.length, 2, "slow stats and traffic cannot pile up");
  pending.forEach(item => item.resolve({clients: []}));
  await Promise.all([first, second]);
});

test("settlement cannot claim success when its pass never finishes", async () => {
  const app = dashboard();
  let now = Date.now();
  app.Date = class extends Date { static now() { return now; } };
  app.setTimeout = (callback, ms) => { now += ms; callback(); };
  app.refresh = async () => true;
  app.run("snapshot = {passes_done: 1}");
  assert.equal(await app.settle(2), false);
  app.run("snapshot.passes_done = 2");
  assert.equal(await app.settle(2), true);
});

test("toast messages coexist and errors remain dismissible", () => {
  const app = dashboard();
  app.notice("Saved.", "success");
  app.notice("Could not save.", "error");
  const box = app.elements.get("notice");
  assert.match(box.textContent, /Saved\./);
  assert.match(box.textContent, /Could not save\./);
  assert.ok(box.children.every(item => item.children.some(child => child.handlers?.click)), "each toast has a dismiss button");
  for (const timer of [...app.timers.values()]) timer.callback();
  assert.match(box.textContent, /Could not save\./, "errors do not disappear on a timer");
  const error = box.children.find(item => item.textContent.includes("Could not save."));
  error.children.find(child => child.handlers?.click).handlers.click();
  assert.doesNotMatch(box.textContent, /Could not save\./);
});

test("toast expiry stays paused while its dismiss button has keyboard focus", () => {
  const app = dashboard();
  app.notice("Saved.", "success");
  const item = app.elements.get("notice").children[0];
  item.children[1].focus();
  item.handlers.focusin();
  item.handlers.pointerleave();
  assert.equal(app.timers.size, 0);
  app.document.activeElement = app.document.body;
  item.handlers.focusout();
  assert.equal(app.timers.size, 1);
});

test("invalid numeric dates do not leak Invalid Date into the UI", () => {
  const app = dashboard();
  assert.equal(app.toDate(NaN), null);
  assert.equal(app.toDate(Infinity), null);
  assert.equal(app.toDate("9999999999999999999999"), null);
  assert.equal(app.toDate(0).valueOf(), 0);
});

test("visibility, focus, and reconnection refresh immediately but hidden tabs stay quiet", async () => {
  const app = dashboard();
  const calls = [];
  app.request = async route => { calls.push(route); return {accounts: [], clients: []}; };
  app.document.hidden = true;
  await app.document.handlers.visibilitychange();
  await app.window.handlers.focus();
  await app.window.handlers.online();
  assert.equal(calls.length, 0);
  app.document.hidden = false;
  for (const handler of [app.document.handlers.visibilitychange, app.window.handlers.focus, app.window.handlers.online]) {
    calls.length = 0;
    await handler();
    assert.equal(calls.filter(route => route === "/api/status").length, 1);
    assert.equal(app.run("connectionLost"), false);
  }
  app.window.handlers.offline();
  assert.equal(app.run("connectionLost"), true);
});

test("a read started before going offline cannot clear the connection warning", async () => {
  const app = dashboard();
  let resolve;
  app.request = () => new Promise(done => { resolve = done; });
  const read = app.refresh(true);
  app.window.handlers.offline();
  resolve({accounts: []});
  await read;
  assert.equal(app.run("connectionLost"), true);
});

test("traffic window changes share reads for the same window", async () => {
  const app = dashboard();
  const pending = [];
  app.request = route => new Promise(resolve => pending.push({route, resolve}));
  const first = app.loadTraffic();
  app.run('routingWindow = "24h"');
  const second = app.loadTraffic();
  assert.deepEqual(pending.map(item => item.route), ["/api/routing?window=1h", "/api/routing?window=24h"]);
  pending[1].resolve({total: 24});
  pending[0].resolve({total: 1});
  await Promise.all([first, second]);
  assert.equal(app.run('traffic["1h"].total'), 1);
  assert.equal(app.run('traffic["24h"].total'), 24);
});

test("manual refresh is shared across both page buttons and releases them on failure", async () => {
  const app = dashboard();
  const pending = [];
  app.request = () => new Promise((resolve, reject) => pending.push({resolve, reject}));
  const pool = app.document.getElementById("refresh-pool");
  const models = app.document.getElementById("refresh");
  const first = app.queueRefresh({currentTarget: pool});
  await app.queueRefresh({currentTarget: models});
  assert.equal(pending.length, 1);
  pending[0].reject(new Error("Hub is unavailable."));
  await first;
  assert.equal(pool.getAttribute("aria-busy"), null);
  assert.equal(models.getAttribute("aria-busy"), null);
  assert.match(app.document.getElementById("notice").textContent, /Hub is unavailable/);
});

test("page switches restore scroll and focus the heading without replaying the intro", () => {
  const app = dashboard();
  app.selectPage("pool");
  app.window.scrollY = 350;
  app.selectPage("models");
  assert.equal(app.document.activeElement.id, "models-title");
  assert.equal(app.window.scrollY, 0);
  app.selectPage("pool");
  assert.equal(app.document.activeElement.id, "pool-title");
  assert.equal(app.window.scrollY, 350);
  assert.equal(app.timers.size, 0, "navigation does not replay global bar animations");
});

test("leaving a trace deep link before it loads cannot open a drawer on another page", async () => {
  const app = dashboard();
  const pending = [];
  let opened = 0;
  app.loadTraces = () => {};
  app.showDetail = () => { opened++; };
  app.request = () => new Promise(resolve => pending.push(resolve));
  app.selectPage("traces/slow-trace");
  app.selectPage("models");
  pending[0]({trace_id: "slow-trace"});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(opened, 0);
});
