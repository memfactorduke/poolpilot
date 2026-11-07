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

test("invalid numeric dates do not leak Invalid Date into the UI", () => {
  const app = dashboard();
  assert.equal(app.toDate(NaN), null);
  assert.equal(app.toDate(Infinity), null);
  assert.equal(app.toDate("9999999999999999999999"), null);
  assert.equal(app.toDate(0).valueOf(), 0);
});
