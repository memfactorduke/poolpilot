const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync(process.argv[2] || "web/app.js", "utf8")
  .split("// Models page: one table per provider, with only that provider's accounts as columns.")[1]
  .split("// Sign-ins page")[0];
assert.ok(source);

const calls = [];
const refreshes = [];
const requests = [];
let renders = 0;
const anchors = [];
const context = vm.createContext({
  accounts: () => [],
  accountState: () => "ready",
  providerInfo: provider => ({name: provider}),
  providerRank: () => 1,
  sortAccounts: accounts => accounts,
  plural: (count, word) => `${count} ${word}`,
  toDate: () => null,
  when: () => "now",
  icon: () => ({}),
  svg: () => ({}),
  h: () => ({}),
  document: {},
  globalThis: {localStorage: null},
  modelView: {show: "all", filter: "", scroll: new Map(), fallback: null, kept: new Set()},
  snapshot: {model_revision: "r1", models: {codex: [{slug: "model-a", display_name: "Model A", enabled: false}]}, speed_policy: {}},
  pendingModels: new Map(),
  modelQueue: Promise.resolve(),
  refreshGeneration: 0,
  page: "models",
  request: (path, body) => {
    calls.push({path, body});
    return new Promise((resolve, reject) => requests.push({resolve, reject}));
  },
  refresh: () => {
    refreshes.push(true);
    if (refreshes.length === 1) context.snapshot.model_revision = "r2";
    return Promise.resolve();
  },
  notice: () => {},
});
vm.runInContext(source, context);
context.anchors = anchors;
vm.runInContext("renderModels = (anchorId) => { renders += 1; anchors.push(anchorId); }", context);
context.renders = renders;

const toggle = {
  id: "model-codex-model-a",
  attrs: {"aria-checked": "false"},
  getAttribute(name) { return this.attrs[name] ?? null; },
  setAttribute(name, value) { this.attrs[name] = value; },
};

(async () => {
  context.toggleModel("codex", "model-a", {display_name: "Model A"}, toggle);
  assert.equal(vm.runInContext("pendingModels.get('codex/model-a')", context), true);
  assert.equal(vm.runInContext("renders", context), 1, "the model view renders optimistically");
  assert.equal(anchors[0], "model-codex-model-a", "the render keeps the switched row where it is on screen");
  assert.ok(vm.runInContext("modelView.kept.has('codex/model-a')", context), "a filtered view keeps the switched row listed");
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.length, 1);
  assert.equal(calls[0].body.revision, "r1");

  requests.shift().reject(Object.assign(new Error("stale revision"), {status: 409}));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(refreshes.length, 1, "a stale revision reloads the current revision");
  assert.equal(calls.length, 2);
  assert.equal(calls[1].body.revision, "r2");

  requests.shift().resolve({revision: "r3"});
  await vm.runInContext("modelQueue", context);
  assert.equal(calls[1].body.enabled, true);
  assert.equal(vm.runInContext("snapshot.model_revision", context), "r3");
  assert.equal(vm.runInContext("pendingModels.size", context), 0);
  assert.ok(refreshes.length >= 2, "the settled operation refreshes status");
  assert.deepEqual(anchors, ["model-codex-model-a", "model-codex-model-a"], "the settled render keeps the same row in place");

  context.snapshot.speed_policy = {editable: true, ultrafast_fallback: true};
  const fallback = context.setFallback(false);
  assert.equal(vm.runInContext("modelView.fallback.enabled", context), false);
  assert.equal(context.snapshot.speed_policy.ultrafast_fallback, false);
  await context.setFallback(true);
  assert.equal(calls.length, 3, "a pending fallback blocks a second write");
  requests.shift().reject(new Error("policy unavailable"));
  await fallback;
  assert.equal(vm.runInContext("modelView.fallback", context), null);
  assert.equal(context.snapshot.speed_policy.ultrafast_fallback, true);
  console.log("Browser models passed optimistic rendering, keeping the switched row in place, and one-shot revision recovery");
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
