const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync(process.argv[2] || "web/app.js", "utf8");
const start = source.indexOf("function traceRow");
const end = source.indexOf("function traceSections");
assert.ok(start >= 0 && end > start);

class FakeElement {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.dataset = {};
    this.value = "";
    this.hidden = false;
    this.disabled = false;
    this.className = "";
    this.attributes = {};
    this.handlers = {};
    this.scrollTop = 17;
    this.classList = {toggle: () => {}, add: () => {}, remove: () => {}};
  }

  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  closest(selector) {
    if (selector === ".tbl-wrap") return table;
    if (selector === "tr[data-trace]" && this.dataset.trace) return this;
    return null;
  }
  querySelector(selector) {
    return this.children.find((child) => selector.includes(child.dataset?.trace)) ?? null;
  }
  querySelectorAll(selector) {
    return selector === "tr.sel" ? this.children.filter((child) => child.className === "sel") : this.children;
  }
  addEventListener(event, handler) { this.handlers[event] = handler; }
  setAttribute(key, value) { this.attributes[key] = String(value); }
  removeAttribute(key) { delete this.attributes[key]; }
  focus() { document.activeElement = this; }
  remove() { this.removed = true; }
}

const elements = new Map();
const table = new FakeElement("div");
for (const [id, value] of [
  ["trace-rows", new FakeElement("tbody")],
  ["more", new FakeElement("button")],
  ["trace-tier", new FakeElement("select")],
  ["trace-model", new FakeElement("input")],
  ["trace-list-card", new FakeElement("div")],
  ["trace-status", new FakeElement("p")],
]) elements.set(id, value);

const document = {activeElement: new FakeElement("body")};
const requests = [];
const context = vm.createContext({
  element: (id) => elements.get(id), document, URLSearchParams, Date, Promise, setTimeout, clearTimeout,
  snapshot: {trace_storage_ok: true}, traceProvider: "", traceQuery: null, traceCursor: "", tracePages: 0,
  traceGeneration: 0, traceFilterTimer: null, selectedTrace: null, page: "traces",
  h: (tag, props, ...children) => {
    const item = new FakeElement(tag);
    item.className = props?.class || "";
    item.dataset = props?.dataset || {};
    item.textContent = props?.text || "";
    item.children = children.flat(Infinity).filter(Boolean);
    return item;
  },
  icon: () => new FakeElement("svg"), traceTime: () => "", findAccount: () => null, accountState: () => "off",
  statusClass: () => "", upstreamTier: (row) => row.response_tier || row.effective_tier || "",
  request: (path) => new Promise((resolve, reject) => requests.push({path, resolve, reject})),
  notice: () => {},
});
vm.runInContext(source.slice(start, end), context);

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const rows = elements.get("trace-rows");
const model = elements.get("trace-model");

(async () => {
  model.value = "gpt";
  context.scheduleTraceSearch();
  model.value = "gpt-4";
  context.scheduleTraceSearch();
  await wait(300);
  assert.equal(requests.length, 1, "model input is debounced");
  assert.match(requests[0].path, /model=gpt-4/);
  requests.shift().resolve([]);
  await wait(0);
  assert.equal(rows.children[0].children[0].textContent, "No matching traces.");

  const first = context.loadTraces(false);
  requests.shift().resolve([{trace_id: "old", path: "/old"}]);
  await first;
  const stale = context.loadTraces(false);
  const staleRequest = requests.shift();
  const current = context.loadTraces(false);
  const currentRequest = requests.shift();
  currentRequest.resolve([{trace_id: "new", path: "/new"}]);
  await current;
  staleRequest.resolve([{trace_id: "stale", path: "/stale"}]);
  await stale;
  assert.equal(rows.children.at(-1).dataset.trace, "new", "stale responses do not replace current rows");
  console.log("Browser traces passed debounce, empty-state, and stale-response checks");
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
