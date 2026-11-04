const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[2], "utf8").split("function openSignIn(account)")[1];
assert.ok(source);
const elements = new Map();
const element = (id) => {
  if (!elements.has(id)) elements.set(id, {
    handlers: {},
    addEventListener(event, handler) { this.handlers[event] = handler; },
    removeAttribute(key) { delete this[key]; },
  });
  return elements.get(id);
};
const calls = [];
const requests = [];
const context = vm.createContext({
  element, URLSearchParams, notice: () => {}, refresh: () => {},
  setInterval: () => 1, clearInterval: () => {},
  request: (route) => {
    calls.push(route);
    return new Promise((resolve) => requests.push(resolve));
  },
});
vm.runInContext("let signInSession = null; let signInPoll; function openSignIn(account)" + source, context);
(async () => {
  const starting = context.startBrowserSignIn({id: "old"});
  assert.equal(element("close-signin").disabled, true);
  let blocked = false;
  element("signin").handlers.cancel({preventDefault() { blocked = true; }});
  assert.equal(blocked, true);
  requests.shift()({id: "old", url: "https://example.invalid/"});
  await starting;
  assert.equal(element("close-signin").disabled, false);

  const oldPoll = context.pollSignIn();
  const resolveOldPoll = requests.shift();
  const closing = element("signin").handlers.close();
  assert.equal(calls.at(-1), "/api/reauth/old/cancel");
  assert.equal(element("signin-link").href, undefined);
  requests.shift()({status: "cancelled"});
  await closing;

  const reopen = context.startBrowserSignIn({id: "new"});
  requests.shift()({id: "new", url: "https://example.invalid/"});
  await reopen;
  resolveOldPoll({status: "ok"});
  await oldPoll;
  assert.equal(vm.runInContext("signInSession.id", context), "new");
  assert.equal(element("signin-manual").hidden, false);
  console.log("Browser JS passed pending-start dismissal guard, cancel cleanup, and stale poll isolation");
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
