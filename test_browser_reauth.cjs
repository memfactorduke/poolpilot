const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[2], "utf8").split("function queueSignIn(operation)")[1];
assert.ok(source);
const elements = new Map();
const element = (id) => {
  if (!elements.has(id)) elements.set(id, {
    handlers: {}, dataset: {}, open: false, value: "", textContent: "",
    addEventListener(event, handler) { this.handlers[event] = handler; },
    removeAttribute(key) { delete this[key]; },
    setAttribute(key, value) { this[key] = value; },
    showModal() { this.open = true; },
    focus() {},
    querySelector() { this.stepNumber ??= {}; return this.stepNumber; },
  });
  return elements.get(id);
};
const calls = [];
const requests = [];
const context = vm.createContext({
  element, URLSearchParams, Date, Promise, location: {origin:"https://hub.invalid"},
  notice: () => {}, refresh: () => {},
  setInterval: () => 1, clearInterval: () => {},
  request: (route) => {
    calls.push(route);
    return new Promise((resolve, reject) => requests.push(value => value instanceof Error ? reject(value) : resolve(value)));
  },
});
vm.runInContext(`let signInSession = null; let signInPoll; let signInGeneration = 0;
  let signInQueue = Promise.resolve(); let signInAccount = null;
  let historyGeneration=0; let historyCursor=0; let historyQuery=""; let historyAccountsKey="";
  let historyPaged=false; function queueSignIn(operation)` + source, context);
const settle = () => new Promise(resolve => setImmediate(resolve));
const session = id => ({id, provider:"codex", label:"Work", expires_at:Date.now()/1000+290,
  url:"https://example.invalid/signin"});
async function close() {
  element("signin").open = false;
  return element("signin").handlers.close();
}
(async () => {
  // Closing during preparation cancels that operation before a same-account retry starts.
  const starting = context.openSignIn({id:"account", label:"Work"});
  await settle();
  assert.equal(element("signin").dataset.stage, "preparing");
  const resolveStart = requests.shift();
  await close();
  const reopening = context.openSignIn({id:"account", label:"Work"});
  resolveStart(session("old"));
  await settle();
  assert.equal(calls.at(-1), "/api/reauth/old/cancel");
  requests.shift()({status:"cancelled"});
  await starting;
  await settle();
  assert.equal(calls.at(-1), "/api/accounts/account/reauth");
  requests.shift()(session("new"));
  await reopening;
  assert.ok(element("signin-native").href.includes("session=new"));

  // Completion polling stays attached to the exact browser/native session.
  const oldPoll = context.pollSignIn();
  const resolveOldPoll = requests.shift();
  const closing = close();
  await settle();
  assert.equal(calls.at(-1), "/api/reauth/new/cancel");
  assert.equal(element("signin-link").href, undefined);
  const reopenAgain = context.openSignIn({id:"account", label:"Work"});
  requests.shift()({status:"cancelled"});
  await closing;
  await settle();
  requests.shift()(session("latest"));
  await reopenAgain;
  resolveOldPoll({status:"ok"});
  await oldPoll;
  assert.equal(vm.runInContext("signInSession.id", context), "latest");
  const poll = context.pollSignIn();
  requests.shift()({status:"wait",native_attached:true});
  await poll;
  assert.equal(element("signin").dataset.stage, "waiting");
  const finish = context.pollSignIn();
  requests.shift()({status:"ok",label:"Work"});
  await finish;
  assert.equal(element("signin").dataset.stage, "complete");
  assert.equal(vm.runInContext("signInSession", context), null);
  const restart = context.openSignIn({id:"account",label:"Work"});
  await settle();
  requests.shift()(session("lost-after-restart"));
  await restart;
  const missing = context.pollSignIn();
  requests.shift()(Object.assign(new Error("Session not found"), {status:404}));
  await missing;
  assert.equal(vm.runInContext("signInSession", context), null);
  assert.equal(element("signin").dataset.stage, "error");
  assert.equal(element("signin-retry").hidden, false);
  console.log("Browser sign-in passed cancellation, retries, stale polls, native progress, completion, and lost-session recovery");
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
