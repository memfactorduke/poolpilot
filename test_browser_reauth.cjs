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
    focus() { this.focused = true; },
    setCustomValidity(message) { this.validationMessage = message; },
    reportValidity() { return !this.validationMessage && Boolean(this.value.trim()); },
    querySelector() { this.stepNumber ??= {}; return this.stepNumber; },
  });
  return elements.get(id);
};
const calls = [];
const requests = [];
const notices = [];
const submitEvent = () => ({preventDefault() { this.prevented = true; }});
const context = vm.createContext({
  element, URLSearchParams, Date, Promise, location: {origin:"https://hub.invalid"},
  notice: (message) => notices.push(message), refresh: () => {}, catchUp: () => {},
  setInterval: (callback) => { context.tick = callback; return 1; }, clearInterval: () => {},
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
const watchdog = setTimeout(() => { console.error("Sign-in tests did not complete"); process.exit(1); }, 5000);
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

  // A busy helper port or a helper that never opens reveals the browser path in the same session.
  const helper = context.openSignIn({id:"account",label:"Work"});
  await settle();
  requests.shift()(session("helper"));
  await helper;
  element("signin-manual").hidden = true;
  element("signin-native").handlers.click();
  const busy = context.pollSignIn();
  requests.shift()({status:"wait", native_error:"port_busy", expires_in:120});
  await busy;
  assert.equal(element("signin-manual").hidden, false);
  assert.match(element("signin-state").textContent, /port is in use/);
  element("signin-manual").hidden = true;
  element("signin-native").handlers.click();
  vm.runInContext("signInSession.nativeOpenedAt = Date.now() - 7000", context);
  const silent = context.pollSignIn();
  requests.shift()({status:"wait", expires_in:110});
  await silent;
  assert.equal(element("signin-manual").hidden, false);
  assert.match(element("signin-state").textContent, /did not open/);

  // A duplicate add and a wrong-account reauth explain what happened.
  const duplicate = context.pollSignIn();
  requests.shift()({status:"ok", duplicate:true, label:"Work"});
  await duplicate;
  assert.match(element("signin-state").textContent, /already in the pool as Work/);
  const wrong = context.openSignIn({id:"account",label:"Work"});
  await settle();
  requests.shift()(session("wrong"));
  await wrong;
  const rejected = context.pollSignIn();
  requests.shift()({status:"error", reason:"wrong_account"});
  await rejected;
  assert.match(element("signin-state").textContent, /different account or workspace/);
  const callbackFlow = context.openSignIn({id:"account", provider:"codex", label:"Work"});
  await settle();
  const duplicateOpenCount = calls.length;
  const duplicateOpen = context.openSignIn({id:"account", provider:"codex", label:"Work"});
  requests.shift()(session("callback"));
  await callbackFlow;
  await settle();
  assert.equal(calls.length, duplicateOpenCount);
  await duplicateOpen;
  context.startBrowserSignIn();
  const initialCount = calls.length;
  await element("signin-form").handlers.submit(submitEvent());
  assert.equal(calls.length, initialCount);
  assert.match(element("signin-callback").validationMessage, /full localhost address/);
  element("signin-callback").value = "http://localhost:1455/auth/callback?code=test&state=test";
  element("signin-callback").handlers.input();
  const pendingPoll = context.pollSignIn();
  const resolvePendingPoll = requests.shift();
  const submitting = element("signin-form").handlers.submit(submitEvent());
  assert.equal(element("signin-submit")["aria-busy"], "true");
  assert.equal(element("signin-close").disabled, true);
  assert.equal(element("signin").dataset.stage, "verifying");
  const cancelEvent = submitEvent();
  element("signin").handlers.cancel(cancelEvent);
  assert.equal(cancelEvent.prevented, true);
  const submittedCount = calls.length;
  await element("signin-form").handlers.submit(submitEvent());
  assert.equal(calls.length, submittedCount);
  resolvePendingPoll({status:"ok",label:"Work"});
  await pendingPoll;
  assert.equal(vm.runInContext("signInSession.id", context), "callback");
  assert.equal(element("signin-close").disabled, true);
  requests.shift()(new Error("Callback did not match"));
  await submitting;
  assert.equal(element("signin-submit").disabled, false);
  assert.equal(element("signin-close").disabled, false);
  assert.match(element("signin-state").textContent, /Callback did not match/);
  assert.equal(element("signin-callback").value.includes("code=test"), true);

  const slowPoll = context.pollSignIn();
  const resolveSlowPoll = requests.shift();
  vm.runInContext("signInSession.deadline = Date.now()/1000 + 61", context);
  context.tick();
  assert.match(element("signin-expiry").textContent.replace(/\u00a0/g, " "), /1 min 1 s left/);
  assert.ok(Number(element("signin-ring")["stroke-dashoffset"]) > 0);
  const accepted = element("signin-form").handlers.submit(submitEvent());
  requests.shift()({status:"wait",callback_received:true});
  await accepted;
  assert.equal(element("signin-close").disabled, false);
  assert.equal(element("signin-manual").hidden, true);
  resolveSlowPoll({status:"wait",callback_received:false});
  await slowPoll;
  assert.equal(vm.runInContext("signInSession.callbackReceived", context), true);
  assert.equal(element("signin").dataset.stage, "verifying");
  const cancelCount = calls.filter(route => route.endsWith("/cancel")).length;
  await close();
  assert.equal(calls.filter(route => route.endsWith("/cancel")).length, cancelCount);
  assert.match(notices.at(-1), /finishing/);

  const recovery = context.openSignIn({id:"account",provider:"codex",label:"Work"});
  await settle();
  requests.shift()(session("recovery"));
  await recovery;
  context.startBrowserSignIn();
  const failingPoll = context.pollSignIn();
  requests.shift()(new Error("Network unavailable"));
  await failingPoll;
  assert.match(element("signin-state").textContent, /Retrying automatically/);
  const healthyPoll = context.pollSignIn();
  requests.shift()({status:"wait",native_attached:true});
  await healthyPoll;
  assert.match(element("signin-state").textContent, /paste it here/);
  assert.equal(element("signin-manual").hidden, false);
  assert.doesNotMatch(element("signin-state").textContent, /Retrying automatically/);

  console.log("Browser sign-in passed callback validation, submission locking, close protection, countdown ticks during slow polls, poll recovery, duplicate starts, cancellation, retries, stale polls, native progress, completion, lost-session recovery, helper fallback, and outcome reasons");
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
}).finally(() => clearTimeout(watchdog));
