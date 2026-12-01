const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = fs.readFileSync(process.argv[2], "utf8");
const source = app.slice(app.indexOf("const authAccounts ="), app.indexOf("// Traces page"));
class Item {
  constructor(tag, props = {}, children = []) {
    this.tag = tag;
    this.children = [];
    this.dataset = props.dataset ?? {};
    this.attrs = {};
    Object.assign(this, props);
    this.append(...children);
  }
  append(...children) {
    for (const child of children.flat(Infinity).filter(x => x != null && x !== false)) {
      if (child instanceof Item) child.parent = this;
      this.children.push(child);
    }
  }
  remove() { this.parent.children = this.parent.children.filter(child => child !== this); }
  replaceChildren(...children) { this.children = []; this.append(...children); }
  setAttribute(key, value) { this.attrs[key] = value; }
  removeAttribute(key) { delete this.attrs[key]; }
  querySelectorAll(selector) {
    const match = item => ({"button[data-account]":item.tag === "button" && item.dataset.account !== undefined,
      ".toggle":item.class?.includes("toggle"), use:item.tag === "use", "[data-empty]":item.dataset.empty,
      "tr[data-event]":item.tag === "tr" && item.dataset.event !== undefined})[selector];
    return this.children.filter(x => x instanceof Item).flatMap(item => [...(match(item) ? [item] : []), ...item.querySelectorAll(selector)]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
}
const elements = new Map();
const element = id => {
  if (!elements.has(id)) elements.set(id, new Item("div"));
  return elements.get(id);
};
const requests = [];
const notices = [];
let list = [{id:"work",label:"Work",provider:"codex",requires_sign_in:true}];
const context = vm.createContext({
  element, URLSearchParams, Date, Promise, Set, Map, JSON,
  accounts:() => list, sortAccounts:x => x, providerRank:() => 0, SIGN_IN_PROVIDERS:["codex","claude"],
  findAccount:id => list.find(account => account.id === id), glyph:() => null,
  h:(tag, props, ...children) => new Item(tag, props, children), icon:() => new Item("svg", {}, [new Item("use")]),
  toDate:x => x, when:String, span:seconds => `${Math.round(seconds / 3600)} h`, plural:(n, word) => `${n} ${word}${n === 1 ? "" : "s"}`,
  notice:message => notices.push(message),
  request:route => new Promise((resolve, reject) => requests.push({route, resolve, reject})),
});
vm.runInContext(`let historyGeneration=0,historyCursor=0,historyQuery="",historyPaged=false,historyTokens=false;
let timelineEvents=null,timelineLoadedAt=0,page="pool";` + source, context);
const state = expression => vm.runInContext(expression, context);
const batch = (kind = "completed", count = 50, before = 200) => Array.from({length:count}, (_, index) => ({
  id:before-index,account_id:"work",provider:"codex",label:"Work",source:"web",action:kind === "token_refreshed" ? "observation" : "reauth",
  event:kind,occurred_at:1000-index,observed_at:1000-index,
}));
const watchdog = setTimeout(() => { console.error("Sign-ins tests did not complete"); process.exit(1); }, 5000);
(async () => {
  context.renderHistoryChips();
  const chips = [...element("history-chips").children];
  state('historyQuery="work";historyTokens=true');
  context.renderHistoryChips();
  assert.ok(element("history-chips").children[0] === chips[0], "Account filter buttons stay in place when filters change");
  assert.equal(chips[1].attrs["aria-pressed"], "true");
  assert.equal(chips.at(-1).attrs["aria-pressed"], "true");
  state('historyQuery="";historyTokens=false');
  const first = context.loadHistory(false);
  assert.equal(element("history-more").attrs["aria-busy"], "true");
  assert.equal(context.loadHistory(false), first);
  requests.shift().resolve(batch());
  await first;
  assert.equal(element("history-rows").children.length, 50);
  const firstRow = element("history-rows").children[0];
  const refresh = context.loadHistory(false);
  requests.shift().resolve(batch());
  await refresh;
  assert.equal(element("history-rows").children[0], firstRow);

  const hiddenUpdate = context.loadHistory(false);
  requests.shift().resolve([...batch("token_refreshed", 1, 201), ...batch()]);
  await hiddenUpdate;
  assert.equal(element("history-rows").children[0], firstRow);

  const earlier = context.loadHistory(true);
  assert.equal(context.loadHistory(true), earlier);
  const earlierRequest = requests.shift();
  assert.match(earlierRequest.route, /before=151/);
  earlierRequest.resolve(batch("completed", 50, 151));
  await earlier;
  assert.equal(element("history-rows").children.length, 99);
  assert.equal(state("historyPaged"), true);
  const failed = context.loadHistory(true);
  requests.shift().reject(new Error("Offline"));
  await failed;
  assert.equal(state("historyPaged"), true);
  assert.equal(element("history-more").disabled, false);
  assert.equal(element("history-rows").children.length, 99);

  state('historyQuery="work"');
  const stale = context.loadHistory(false);
  const staleRequest = requests.shift();
  state('historyQuery="";historyTokens=true');
  const current = context.loadHistory(false);
  requests.shift().resolve(batch("completed", 1));
  await current;
  staleRequest.reject(new Error("Stale failure"));
  await stale;
  assert.doesNotMatch(notices.at(-1), /Stale/);
  assert.equal(element("history-rows").children.length, 1);

  state('historyTokens=false');
  const tokensOnly = context.loadHistory(false);
  requests.shift().resolve(batch("token_refreshed"));
  await tokensOnly;
  assert.equal(element("history-rows").children[0].dataset.empty, "true");
  const visible = context.loadHistory(true);
  requests.shift().resolve(batch("completed", 2, 150));
  await visible;
  assert.equal(element("history-rows").querySelectorAll("tr[data-event]").length, 2);
  assert.equal(element("history-status").textContent, "2 events shown.");

  state('historyQuery="work"');
  const failedFilter = context.loadHistory(false);
  requests.shift().reject(new Error("Offline"));
  await failedFilter;
  const retryFilter = context.loadHistory(true);
  const retryRequest = requests.shift();
  assert.match(retryRequest.route, /before=0/);
  retryRequest.resolve([]);
  await retryFilter;
  assert.equal(element("history-rows").children.length, 1);
  assert.equal(element("history-rows").children[0].dataset.empty, "true");

  const timeline = context.loadTimeline(true);
  assert.equal(context.loadTimeline(true), timeline);
  requests.shift().resolve([]);
  await timeline;
  assert.equal(element("timeline").attrs["aria-busy"], undefined);
  const signOut = {event:"sign_in_required", provider:"codex", occurred_at:100000, detail:{
    code:"refresh_token_invalidated", http_status:401, message:"Your session has ended. Please log in again.",
    last_good_request_at:99998, signed_in_at:100000 - 6 * 3600, last_refresh_at:100000 - 3600, previous_sign_out_at:null}};
  assert.deepEqual([...context.signOutLines(signOut)], [
    "OpenAI: “Your session has ended. Please log in again.” (refresh_token_invalidated)",
    "Last good request 2 s before · 6 h after sign-in · 1 h after token renewal"]);
  assert.deepEqual([...context.signOutLines({...signOut, detail:null})], []);
  assert.deepEqual([...context.signOutLines({...signOut, event:"completed"})], []);
  console.log("Sign-ins passed sign-out causes, stable filters and rows, request coalescing, pagination, stale filters, filtered empty pages, failed-filter recovery, and timeline loading");
})().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => clearTimeout(watchdog));
